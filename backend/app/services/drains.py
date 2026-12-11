"""The drain record (GRPH-2394, PRD GRPH-P122 "Drain record").

One drain per repo covers any number of scopes — PRDs and lines. `add_to_drain` is the ledger
write that puts a scope in it: an agent makes it, and the drain's supervisor reads the record
at the start of every cycle, so no service is reinstalled and no new key is minted.

What `add_to_drain` refuses, and says why:

- a PRD that is not approved, or is closed;
- a PRD `prd_coverage` reports with gaps, or `shaped: false` (a body with no `##` sections
  has nothing to build from, and an empty gap list on it is not a clean pass);
- a PRD or line already in ANOTHER drain (the same PRD in two drains is two supervisors
  minting onto one collision cluster) — the schema's UNIQUE is the backstop;
- a PRD or line from another repo. The drain pins one repo, its project's `repo_url`. A scope
  from the drain's own project is the same repo by definition; a scope from another project
  must carry the same normalized `repo_url`, and when either side never set one the call is
  refused as UNCONFIRMED rather than allowed — "nobody said" is not "same repo".

Only a planner may add or remove a scope; that gate is `fleet.TOOL_ROLES`, at call time.
"""
from __future__ import annotations

import uuid
from typing import Iterable

from sqlalchemy import select
from sqlalchemy.orm import Session, selectinload

from app.models import Line, Prd, Project
from app.models.drain import Drain, DrainScope
from app.services import keys as keys_svc
from app.services.delegation import LANES, TIERS


class DrainRefused(ValueError):
    """A drain write the record will not take. The message names the reason."""


class DrainNotFound(LookupError):
    """No drain by that id or name in this project."""


#: Per-scope settings `add_to_drain` accepts. Anything else is refused by name, never dropped:
#: a setting the operator typed that silently stops applying reads as one that does.
SCOPE_SETTINGS = ("priority", "tiers", "allow", "max_seats")
#: Drain-level settings the REST write accepts.
DRAIN_SETTINGS = ("max_workers", "spend_cap", "merge", "tiers", "allows")


# ---- reads -----------------------------------------------------------------------------------

def find(db: Session, project_id: str, ref: str) -> Drain | None:
    """The drain `ref` names in this project — its id or its name — or None."""
    ref = (ref or "").strip()
    if not ref:
        return None
    row = db.get(Drain, ref)
    if row is not None and row.project_id == project_id:
        return row
    return db.scalar(select(Drain).where(Drain.project_id == project_id, Drain.name == ref))


def get(db: Session, project_id: str, ref: str) -> Drain:
    row = find(db, project_id, ref)
    if row is None:
        raise DrainNotFound(f"no drain {ref!r} in this project")
    return row


def _scope_key(db: Session, scope: DrainScope) -> str:
    if scope.prd_id:
        prd = db.get(Prd, scope.prd_id)
        return prd.key if prd is not None else scope.prd_id
    line = db.get(Line, scope.line_id) if scope.line_id else None
    return line.key if line is not None else (scope.line_id or "")


def scope_payload(db: Session, scope: DrainScope) -> dict:
    return {
        "scope": _scope_key(db, scope),
        "kind": "prd" if scope.prd_id else "line",
        "priority": scope.priority,
        "tiers": dict(scope.tiers or {}),
        "allow": list(scope.allows or []),
        "max_seats": scope.max_seats,
        "added_by": scope.added_by,
        "added_at": scope.added_at.isoformat() if scope.added_at else None,
    }


def payload(db: Session, drain: Drain) -> dict:
    """The record as every surface returns it. `repo: null` is "the project never said",
    and is stated as `repo_known: false` so it cannot read as "no repo restriction"."""
    return {
        "id": drain.id,
        "name": drain.name,
        "project_id": drain.project_id,
        "repo": drain.repo,
        "repo_known": drain.repo is not None,
        "max_workers": drain.max_workers,
        "spend_cap": drain.spend_cap,
        "merge": bool(drain.merge),
        "tiers": dict(drain.tiers or {}),
        "allows": list(drain.allows or []),
        "scopes": [scope_payload(db, s) for s in drain.scopes],
    }


def list_drains(db: Session, project_id: str | None) -> list[dict]:
    if not project_id:
        return []
    # One statement for the drains and one for all their scopes, whatever the count: this
    # rides on every `fleet_status` poll (test_query_counts).
    rows = db.scalars(select(Drain).where(Drain.project_id == project_id)
                      .options(selectinload(Drain.scopes))
                      .order_by(Drain.created_at)).all()
    return [payload(db, d) for d in rows]


# ---- settings --------------------------------------------------------------------------------

def _positive_int(field: str, value, *, allow_zero: bool = False) -> int | None:
    if value is None:
        return None
    if isinstance(value, bool) or not isinstance(value, int) or value < (0 if allow_zero else 1):
        floor = "0" if allow_zero else "1"
        raise DrainRefused(f"{field} must be an integer >= {floor}, or null for no cap")
    return value


def _tiers(field: str, value) -> dict:
    if value is None:
        return {}
    if not isinstance(value, dict):
        raise DrainRefused(f"{field} must be an object of lane -> tier")
    for lane, tier in value.items():
        if lane not in LANES:
            raise DrainRefused(f"{field}: unknown lane {lane!r}; lanes are {', '.join(LANES)}")
        if tier not in TIERS:
            raise DrainRefused(f"{field}.{lane}: unknown tier {tier!r}; tiers are "
                               f"{', '.join(TIERS)}")
    return dict(value)


def _allows(field: str, value) -> list:
    if value is None:
        return []
    if isinstance(value, str):
        value = [value]
    if not isinstance(value, list) or not all(isinstance(v, str) and v.strip() for v in value):
        raise DrainRefused(f"{field} must be a list of capability names, e.g. ['psql']")
    return sorted({v.strip() for v in value})


def _scope_settings(settings: dict | None) -> dict:
    settings = settings or {}
    if not isinstance(settings, dict):
        raise DrainRefused("settings must be an object")
    unknown = sorted(set(settings) - set(SCOPE_SETTINGS))
    if unknown:
        raise DrainRefused(f"unknown scope setting(s): {', '.join(unknown)}; a scope takes "
                           f"{', '.join(SCOPE_SETTINGS)}")
    priority = settings.get("priority")
    if priority is not None and (isinstance(priority, bool) or not isinstance(priority, int)):
        raise DrainRefused("priority must be an integer, or null")
    return {
        "priority": priority,
        "tiers": _tiers("tiers", settings.get("tiers")),
        "allows": _allows("allow", settings.get("allow")),
        "max_seats": _positive_int("max_seats", settings.get("max_seats")),
    }


# ---- writes ----------------------------------------------------------------------------------

def ensure(db: Session, project_id: str, name: str, *, created_by: str | None = None) -> Drain:
    """The drain named `name` in this project, created on first use.

    Created with the project's `repo_url` pinned and no caps of its own. Not committed: the
    caller's write (the scope it is adding) commits both, so a refused scope leaves no empty
    drain behind.
    """
    name = (name or "").strip()
    if not name:
        raise DrainRefused("a drain needs a name (or id)")
    row = find(db, project_id, name)
    if row is not None:
        return row
    project = db.get(Project, project_id)
    if project is None:
        raise DrainRefused(f"unknown project: {project_id!r}")
    row = Drain(id=f"drn_{uuid.uuid4().hex[:12]}", project_id=project_id, name=name,
                repo=project.repo_url or None, tiers={}, allows=[], created_by=created_by)
    db.add(row)
    db.flush()
    return row


def update_settings(db: Session, *, project_id: str, ref: str, settings: dict,
                    created_by: str | None = None) -> dict:
    """Create-or-update a drain's own settings. Only the fields passed change."""
    if not isinstance(settings, dict):
        raise DrainRefused("settings must be an object")
    unknown = sorted(set(settings) - set(DRAIN_SETTINGS))
    if unknown:
        raise DrainRefused(f"unknown drain setting(s): {', '.join(unknown)}; a drain takes "
                           f"{', '.join(DRAIN_SETTINGS)}")
    drain = ensure(db, project_id, ref, created_by=created_by)
    if "max_workers" in settings:
        drain.max_workers = _positive_int("max_workers", settings["max_workers"])
    if "spend_cap" in settings:
        drain.spend_cap = _positive_int("spend_cap", settings["spend_cap"], allow_zero=True)
    if "merge" in settings:
        if not isinstance(settings["merge"], bool):
            raise DrainRefused("merge must be true or false")
        drain.merge = settings["merge"]
    if "tiers" in settings:
        drain.tiers = _tiers("tiers", settings["tiers"])
    if "allows" in settings:
        drain.allows = _allows("allows", settings["allows"])
    db.commit()
    db.refresh(drain)
    return payload(db, drain)


def _resolve_scope(db: Session, ref: str) -> tuple[str, Prd | Line]:
    ref = (ref or "").strip()
    if not ref:
        raise DrainRefused("scope is required: a PRD key or a line key")
    prd_id = keys_svc.resolve_prd(db, ref)
    prd = db.get(Prd, prd_id) if prd_id else None
    if prd is not None:
        return "prd", prd
    line_id = keys_svc.resolve_line(db, ref)
    line = db.get(Line, line_id) if line_id else None
    if line is not None:
        return "line", line
    raise DrainNotFound(f"unknown scope {ref!r}: not a PRD or line key")


def _require_same_repo(db: Session, *, project_id: str, name: str, repo: str | None,
                       target: Prd | Line, ref: str) -> None:
    """Checked BEFORE a new drain is created, so a refused scope leaves no empty drain."""
    if target.project_id == project_id:
        return
    other = db.get(Project, target.project_id)
    other_repo = other.repo_url if other is not None else None
    if repo is None or other_repo is None:
        missing = "this drain's project" if repo is None else f"{ref}'s project"
        raise DrainRefused(
            f"{ref} is from another project and {missing} has no repo_url, so it cannot be "
            f"shown to be the same repo as drain {name!r}; a drain covers one repo")
    if other_repo != repo:
        raise DrainRefused(
            f"{ref} is from repo {other_repo}, and drain {name!r} is pinned to repo "
            f"{repo}; a drain covers one repo")


def _require_buildable_prd(db: Session, prd: Prd) -> None:
    from app.services import prds as prds_svc

    if prd.close_record:
        raise DrainRefused(f"{prd.key} is closed; a closed PRD has nothing left to drain")
    if prd.status != "approved":
        raise DrainRefused(f"{prd.key} is {prd.status}, not approved; finish its grill before "
                           f"adding it to a drain")
    cov = prds_svc.coverage(db, prd)
    if not cov.get("shaped"):
        raise DrainRefused(f"{prd.key} has no `##` sections (prd_coverage shaped: false), so "
                           f"there is nothing to build from it")
    gaps = list(cov.get("gaps") or [])
    if gaps:
        raise DrainRefused(f"{prd.key} has coverage gaps — sections with no task: "
                           f"{', '.join(gaps)}; run decompose_prd first")


def add_to_drain(db: Session, *, project_id: str, drain_ref: str, scope_ref: str,
                 settings: dict | None = None, added_by: str | None = None,
                 allowed_project_ids: Iterable[str] | None = None) -> dict:
    """Put a PRD or line in a drain (creating the drain on first use), with its settings.

    Re-adding a scope already in THIS drain replaces its settings: the call is idempotent on
    its natural key. `allowed_project_ids`, when given, is the caller's readable scope: a
    scope outside it is refused as not found, never described.
    """
    kind, target = _resolve_scope(db, scope_ref)
    if allowed_project_ids is not None and target.project_id not in set(allowed_project_ids):
        raise DrainNotFound(f"unknown scope {scope_ref!r}: not a PRD or line key")
    parsed = _scope_settings(settings)
    key = target.key
    column = DrainScope.prd_id if kind == "prd" else DrainScope.line_id
    existing = db.scalar(select(DrainScope).where(column == target.id))
    drain = find(db, project_id, drain_ref)
    if existing is not None and (drain is None or existing.drain_id != drain.id):
        held = db.get(Drain, existing.drain_id)
        raise DrainRefused(
            f"{key} is already in drain {held.name!r} ({held.id}); a {kind} can be in one "
            f"drain only — remove_from_drain there first")
    if kind == "prd":
        _require_buildable_prd(db, target)
    if drain is not None:
        repo, name = drain.repo, drain.name
    else:
        project = db.get(Project, project_id)
        repo, name = (project.repo_url if project is not None else None), drain_ref.strip()
    _require_same_repo(db, project_id=project_id, name=name, repo=repo, target=target, ref=key)
    drain = drain or ensure(db, project_id, drain_ref, created_by=added_by)
    if existing is None:
        existing = DrainScope(id=f"dsc_{uuid.uuid4().hex[:12]}", drain_id=drain.id,
                              added_by=added_by,
                              **({"prd_id": target.id} if kind == "prd"
                                 else {"line_id": target.id}))
        db.add(existing)
    existing.priority = parsed["priority"]
    existing.tiers = parsed["tiers"]
    existing.allows = parsed["allows"]
    existing.max_seats = parsed["max_seats"]
    db.commit()
    db.refresh(drain)
    return payload(db, drain)


def remove_from_drain(db: Session, *, project_id: str, drain_ref: str, scope_ref: str) -> dict:
    """Take a scope out of a drain. The drain stays, even with no scopes: an empty drain
    idles, it does not end (PRD "Completion and notices")."""
    drain = get(db, project_id, drain_ref)
    kind, target = _resolve_scope(db, scope_ref)
    column = DrainScope.prd_id if kind == "prd" else DrainScope.line_id
    row = db.scalar(select(DrainScope).where(DrainScope.drain_id == drain.id,
                                             column == target.id))
    if row is None:
        raise DrainNotFound(f"{target.key} is not in drain {drain.name!r}")
    drain.scopes.remove(row)
    db.commit()
    db.refresh(drain)
    return payload(db, drain)
