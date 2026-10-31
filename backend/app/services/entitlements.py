"""Entitlement registry (GRPH-1248, PRD GRPH-P62 S2).

What the org holds that can run model work, and who can run it. A registry, not a vault:
a subscription carries no secret field at all, and `secret_ref` (api_key | cloud only) is a
pointer into the owner's own secret manager. Credentials never move; work does.

REST and MCP both call these functions (one service layer).
"""
from __future__ import annotations

import uuid

from sqlalchemy import select
from sqlalchemy.orm import Session

from app import errors
from app.models import Entitlement, utcnow
from app.services.fleet import canonical_vendor

KINDS = ("subscription", "api_key", "cloud", "local")
#: Kinds that may carry a `secret_ref`. A subscription's login is exactly what vendor terms
#: forbid us to collect, so the field is refused there rather than ignored.
SECRET_KINDS = ("api_key", "cloud")
CADENCES = ("none", "daily", "weekly", "monthly")
#: Said wherever the registry is shown, so a reader never mistakes a claim for a check.
RUNNER_DECLARATION_NOTE = (
    "Which entitlements a runner can run is declared by the runner at registration. "
    "It is trusted, not verified; a false claim costs a failed spawn."
)
_EDITABLE = ("vendor", "kind", "owner_user_id", "runner", "plan", "reset_cadence",
             "secret_ref", "token_budget")


def to_dict(e: Entitlement) -> dict:
    return {
        "id": e.id, "vendor": e.vendor, "kind": e.kind, "owner_user_id": e.owner_user_id,
        "runner": e.runner, "plan": e.plan, "reset_cadence": e.reset_cadence,
        "secret_ref": e.secret_ref, "token_budget": e.token_budget,
        "created_at": e.created_at.isoformat() if e.created_at else None,
        "updated_at": e.updated_at.isoformat() if e.updated_at else None,
    }


def _validate(fields: dict) -> None:
    if not str(fields.get("vendor") or "").strip():
        raise errors.Validation("vendor is required")
    if fields.get("kind") not in KINDS:
        raise errors.Validation(f"kind must be one of {', '.join(KINDS)}")
    if fields.get("reset_cadence") not in CADENCES:
        raise errors.Validation(f"reset_cadence must be one of {', '.join(CADENCES)}")
    if fields.get("secret_ref") and fields["kind"] not in SECRET_KINDS:
        raise errors.Validation(
            f"secret_ref is only for {' | '.join(SECRET_KINDS)}; a {fields['kind']} entitlement "
            "never carries a secret")
    budget = fields.get("token_budget")
    if budget is not None and (isinstance(budget, bool) or not isinstance(budget, int)
                               or budget < 0):
        raise errors.Validation("token_budget must be a non-negative integer or null")


def list_entitlements(db: Session, project_id: str) -> list[Entitlement]:
    return list(db.scalars(select(Entitlement).where(Entitlement.project_id == project_id)
                           .order_by(Entitlement.created_at, Entitlement.id)))


def get(db: Session, project_id: str, entitlement_id: str) -> Entitlement:
    row = db.get(Entitlement, entitlement_id)
    if row is None or row.project_id != project_id:
        raise errors.NotFound("no such entitlement")
    return row


def create(db: Session, project_id: str, **fields) -> Entitlement:
    data = {"vendor": "", "kind": None, "owner_user_id": None, "runner": "", "plan": "",
            "reset_cadence": "none", "secret_ref": None, "token_budget": None}
    data.update({k: v for k, v in fields.items() if k in _EDITABLE})
    _validate(data)
    data["vendor"] = canonical_vendor(data["vendor"].strip())
    row = Entitlement(id=uuid.uuid4().hex, project_id=project_id, **data)
    db.add(row)
    db.commit()
    return row


def update(db: Session, project_id: str, entitlement_id: str, **fields) -> Entitlement:
    """Patch the fields given; the merged record is validated, so changing `kind` to
    `subscription` while a `secret_ref` is set is refused rather than left behind."""
    row = get(db, project_id, entitlement_id)
    merged = {k: getattr(row, k) for k in _EDITABLE}
    merged.update({k: v for k, v in fields.items() if k in _EDITABLE})
    _validate(merged)
    merged["vendor"] = canonical_vendor(merged["vendor"].strip())
    for k, v in merged.items():
        setattr(row, k, v)
    db.commit()
    return row


def delete(db: Session, project_id: str, entitlement_id: str) -> None:
    db.delete(get(db, project_id, entitlement_id))
    db.commit()


def declared_ids(capabilities: dict | None) -> list[str]:
    """The entitlement ids a runner declared in `capabilities.entitlements`."""
    raw = (capabilities or {}).get("entitlements")
    if not isinstance(raw, list):
        return []
    return [x for x in raw if isinstance(x, str) and x]


def normalise_declaration(db: Session, project_id: str, capabilities: dict | None) -> dict:
    """`capabilities` with `entitlements` reduced to ids that exist in this project.

    Trusted, not verified: we check the id names a registered entitlement, not that the
    runner really holds it. Unknown ids are dropped, and listed in
    `entitlements_unknown`, so a typo is visible instead of silently inert.
    """
    caps = dict(capabilities or {})
    if "entitlements" not in caps:
        return caps
    wanted = declared_ids(caps)
    known = {e.id for e in list_entitlements(db, project_id)}
    caps["entitlements"] = [i for i in dict.fromkeys(wanted) if i in known]
    unknown = [i for i in dict.fromkeys(wanted) if i not in known]
    if unknown:
        caps["entitlements_unknown"] = unknown
    else:
        caps.pop("entitlements_unknown", None)
    return caps
