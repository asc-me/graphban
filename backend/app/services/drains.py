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
  refused as UNCONFIRMED rather than allowed — "nobody said" is not "same repo";
- a PRD or line in a project the caller cannot WRITE, as not found: the drain's one supervisor
  key mints the seats for every scope in the record.

Only a planner may add or remove a scope; that gate is `fleet.TOOL_ROLES`, at call time. A key
limited to one PRD adds and removes that PRD only (`authz.PRD_KEY_PRD_ARGS`).
"""
from __future__ import annotations

import uuid
from datetime import datetime, timedelta, timezone
from typing import Iterable

from sqlalchemy import or_, select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session, selectinload

from app import tagging
from app.config import settings as app_settings
from app.models import AttemptTelemetry, Item, Line, Prd, Project
from app.models.drain import Drain, DrainScope
from app.services import keys as keys_svc
from app.services.delegation import LANES, TIERS


class DrainRefused(ValueError):
    """A drain write the record will not take. The message names the reason."""


class DrainNotFound(LookupError):
    """No drain by that id or name in this project."""


#: Per-scope settings `add_to_drain` accepts. Anything else is refused by name, never dropped:
#: a setting the operator typed that silently stops applying reads as one that does.
SCOPE_SETTINGS = ("priority", "tiers", "allow", "max_seats", "spend_cap")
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


def _scope_keys(db: Session, drains: Iterable[Drain]) -> dict[str, str]:
    """`{stored id: user-visible key}` for every PRD and line these drains name.

    Two statements whatever the number of scopes, and neither loads a PRD body: this rides on
    every `fleet_status` poll, and `Prd.key` per scope would be a full PRD row (markdown body
    included) plus its project for each one. A scope whose PRD or line is gone is absent from
    the map and renders as its stored id, the way `_key_of` degrades.
    """
    scopes = [s for d in drains for s in d.scopes]
    out: dict[str, str] = {}
    for model, kind, ids in ((Prd, "prd", {s.prd_id for s in scopes if s.prd_id}),
                             (Line, "line", {s.line_id for s in scopes if s.line_id})):
        if not ids:
            continue
        rows = db.execute(select(model.id, model.number, Project.tag)
                          .join(Project, Project.id == model.project_id)
                          .where(model.id.in_(ids)))
        out.update({id_: tagging.render(tag, kind, number) for id_, number, tag in rows})
    return out


def scope_payload(scope: DrainScope, keys: dict[str, str]) -> dict:
    stored = scope.prd_id or scope.line_id or ""
    return {
        "scope": keys.get(stored, stored),
        "kind": "prd" if scope.prd_id else "line",
        "priority": scope.priority,
        "tiers": dict(scope.tiers or {}),
        "allow": list(scope.allows or []),
        "max_seats": scope.max_seats,
        "spend_cap": scope.spend_cap,
        "added_by": scope.added_by,
        "added_at": scope.added_at.isoformat() if scope.added_at else None,
    }


# ---- spend (GRPH-2400, P122 "Spend") ---------------------------------------------------------
#
# One shared cap per drain, an optional hard ceiling per scope, and the deployment and org limits
# above both: the LOWEST of deployment, org and drain is the shared cap, compared against the
# drain's whole spend; a scope's ceiling is compared against that scope's own spend and only
# ever stops it earlier. Tokens over a rolling 24 hours, read from the attempt records of items
# in each scope (`reported_at` in the window): a running seat has no record yet, so its spend
# counts once it exits — which is why a drain can end slightly over its cap, and says by how
# much. An attempt that reported no tokens is counted as `unreported`, never as zero.
#
# Served on the drain record itself, so the supervisor reads the limits in the same call that
# reads its scopes (`fleet_status`), once per cycle.

SPEND_WINDOW = timedelta(hours=24)


def _spend_limits(db: Session, project_id: str) -> dict:
    """The deployment's and the org's limits — the same for every drain in the project."""
    from app.services import entitlements as entitlements_svc

    project = db.get(Project, project_id)
    org = entitlements_svc.org_spend_limit(db, project.org_id if project is not None else None)
    deployment = app_settings.fleet_spend_cap
    return {"deployment": deployment if isinstance(deployment, int) and deployment >= 0
            else None,
            "org": org["limit"], "org_basis": org["basis"]}


def _scope_spend(db: Session, drains: Iterable[Drain],
                 now: datetime | None = None) -> dict[str, dict]:
    """`{stored scope id: {tokens, reported, unreported}}` over the window. One statement
    whatever the number of scopes: this rides on every `fleet_status` poll."""
    scopes = [s for d in drains for s in d.scopes]
    prds = {s.prd_id for s in scopes if s.prd_id}
    lines = {s.line_id for s in scopes if s.line_id}
    out: dict[str, dict] = {}
    if not prds and not lines:
        return out
    since = (now or datetime.now(timezone.utc)) - SPEND_WINDOW
    in_scope = []
    if prds:
        in_scope.append(Item.prd_id.in_(prds))
    if lines:
        in_scope.append(Item.line_id.in_(lines))
    rows = db.execute(
        select(Item.prd_id, Item.line_id, AttemptTelemetry.tokens_in,
               AttemptTelemetry.tokens_out)
        .join(Item, Item.id == AttemptTelemetry.item_id)
        .where(AttemptTelemetry.reported_at.is_not(None),
               AttemptTelemetry.reported_at >= since, or_(*in_scope)))
    for prd_id, line_id, tokens_in, tokens_out in rows:
        for stored in {x for x in (prd_id if prd_id in prds else None,
                                   line_id if line_id in lines else None) if x}:
            row = out.setdefault(stored, {"tokens": 0, "reported": 0, "unreported": 0})
            if tokens_in is None and tokens_out is None:
                row["unreported"] += 1
            else:
                row["reported"] += 1
                row["tokens"] += int(tokens_in or 0) + int(tokens_out or 0)
    return out


def spend_payload(drain: Drain, keys: dict[str, str], limits: dict,
                  by_scope: dict[str, dict]) -> dict:
    """What the drain spent, per scope, against which cap — the block the supervisor gates
    its minting on (`gbfleet.spend.drain_verdict`) and an operator reads."""
    zero = {"tokens": 0, "reported": 0, "unreported": 0}
    named = {"deployment": limits.get("deployment"), "org": limits.get("org"),
             "drain": drain.spend_cap}
    stated = [(v, k) for k, v in named.items() if v is not None]
    cap, cap_from = min(stated) if stated else (None, None)
    rows = []
    for scope in drain.scopes:
        stored = scope.prd_id or scope.line_id or ""
        got = by_scope.get(stored, zero)
        ceiling = scope.spend_cap
        rows.append({"scope": keys.get(stored, stored), **got, "ceiling": ceiling,
                     "reached": ceiling is not None and got["tokens"] >= ceiling})
    spent = sum(r["tokens"] for r in rows)
    reached = cap is not None and spent >= cap
    return {
        "window_hours": int(SPEND_WINDOW.total_seconds() // 3600),
        "unit": "tokens",
        "spent": spent,
        "reported": sum(r["reported"] for r in rows),
        "unreported": sum(r["unreported"] for r in rows),
        "limits": {**named, "org_basis": limits.get("org_basis", "")},
        "cap": cap,
        "cap_from": cap_from,
        "reached": reached,
        "over_by": max(0, spent - cap) if cap is not None else 0,
        "by_scope": rows,
    }


def payload(db: Session, drain: Drain, keys: dict[str, str] | None = None, *,
            limits: dict | None = None, spend: dict[str, dict] | None = None) -> dict:
    """The record as every surface returns it. `repo: null` is "the project never said",
    and is stated as `repo_known: false` so it cannot read as "no repo restriction"."""
    if keys is None:
        keys = _scope_keys(db, [drain])
    if limits is None:
        limits = _spend_limits(db, drain.project_id)
    if spend is None:
        spend = _scope_spend(db, [drain])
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
        "scopes": [scope_payload(s, keys) for s in drain.scopes],
        "spend": spend_payload(drain, keys, limits, spend),
        "merger": merger_payload(drain),
    }


def list_drains(db: Session, project_id: str | None) -> list[dict]:
    if not project_id:
        return []
    # A bounded number of statements whatever the count of drains or scopes — the drains, all
    # their scopes, and the keys of the PRDs and lines those name — because this rides on every
    # `fleet_status` poll (test_drains pins that it does not grow with the scopes).
    rows = db.scalars(select(Drain).where(Drain.project_id == project_id)
                      .options(selectinload(Drain.scopes))
                      .order_by(Drain.created_at)).all()
    keys = _scope_keys(db, rows)
    if not rows:
        return []
    limits = _spend_limits(db, project_id)
    spend = _scope_spend(db, rows)
    return [payload(db, d, keys, limits=limits, spend=spend) for d in rows]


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
        "spend_cap": _positive_int("spend_cap", settings.get("spend_cap"), allow_zero=True),
    }


# ---- writes ----------------------------------------------------------------------------------

def _pin_repo(db: Session, drain: Drain) -> None:
    """Pin the repo on a drain made before its project said which repository it is.

    A pinned repo never moves. An UNPINNED one is "nobody said" (`repo_known: false`), and
    without this it stayed that way for good: the project sets `repo_url` a day later and the
    drain still refuses every scope from a sibling project, with no write that could fix it.
    Pinning late cannot contradict a scope already in the drain — while `repo` is NULL only
    the drain's own project's scopes are accepted, and those are this repo by definition.
    """
    if drain.repo is None:
        project = db.get(Project, drain.project_id)
        if project is not None and project.repo_url:
            drain.repo = project.repo_url


def ensure(db: Session, project_id: str, name: str, *, created_by: str | None = None) -> Drain:
    """The drain named `name` in this project, created on first use.

    Created with the project's `repo_url` pinned and no caps of its own; an existing drain
    with no repo yet takes the project's if it has since been set (`_pin_repo`). Not
    committed: the caller's write (the scope it is adding) commits both, so a refused scope
    leaves no empty drain behind.
    """
    name = (name or "").strip()
    if not name:
        raise DrainRefused("a drain needs a name (or id)")
    row = find(db, project_id, name)
    if row is not None:
        _pin_repo(db, row)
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
    try:
        drain = ensure(db, project_id, ref, created_by=created_by)
    except IntegrityError:
        # Two first writes to one new name: the other's drain exists now, so update that one.
        db.rollback()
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


def _scope_row(db: Session, kind: str, target_id: str) -> DrainScope | None:
    """The drain scope holding this PRD or line, in ANY drain — there is at most one."""
    column = DrainScope.prd_id if kind == "prd" else DrainScope.line_id
    return db.scalar(select(DrainScope).where(column == target_id))


def add_to_drain(db: Session, *, project_id: str, drain_ref: str, scope_ref: str,
                 settings: dict | None = None, added_by: str | None = None,
                 allowed_project_ids: Iterable[str] | None = None) -> dict:
    """Put a PRD or line in a drain (creating the drain on first use), with its settings.

    Re-adding a scope already in THIS drain replaces its settings: the call is idempotent on
    its natural key. `allowed_project_ids`, when given, is the set of projects the caller may
    WRITE: a scope outside it is refused as not found, never described. Write and not read,
    because a scope in the drain is one its supervisor key mints seats for — a scope the key
    can only read would sit in the record and be a 403 on every mint.

    Two planners adding at once can both pass the checks below and meet at the schema: the
    same PRD into two drains (UNIQUE on the scope), or the same new drain name twice (UNIQUE
    on project + name). The loser's write is rolled back and the call runs once more, now
    seeing the winner's row — so it joins the drain that exists, or is refused naming the
    drain that holds the scope, the same answer it would have got a moment later. Never a
    bare integrity error: that is a 500 that names nothing.
    """
    kwargs = dict(project_id=project_id, drain_ref=drain_ref, scope_ref=scope_ref,
                  settings=settings, added_by=added_by, allowed_project_ids=allowed_project_ids)
    try:
        return _add_to_drain(db, **kwargs)
    except IntegrityError:
        db.rollback()
        return _add_to_drain(db, **kwargs)


def _add_to_drain(db: Session, *, project_id: str, drain_ref: str, scope_ref: str,
                  settings: dict | None, added_by: str | None,
                  allowed_project_ids: Iterable[str] | None) -> dict:
    kind, target = _resolve_scope(db, scope_ref)
    if allowed_project_ids is not None and target.project_id not in set(allowed_project_ids):
        raise DrainNotFound(f"unknown scope {scope_ref!r}: not a PRD or line key")
    parsed = _scope_settings(settings)
    key = target.key
    existing = _scope_row(db, kind, target.id)
    drain = find(db, project_id, drain_ref)
    if existing is not None and (drain is None or existing.drain_id != drain.id):
        held = db.get(Drain, existing.drain_id)
        raise DrainRefused(
            f"{key} is already in drain {held.name!r} ({held.id}); a {kind} can be in one "
            f"drain only — remove_from_drain there first")
    if kind == "prd":
        _require_buildable_prd(db, target)
    # The repo the drain is, or is about to be, pinned to: its own, else its project's (a new
    # drain, or one made before the project said — `_pin_repo`). Nothing is written until
    # every check has passed, so a refused scope leaves no drain and no pin behind.
    project = db.get(Project, project_id)
    project_repo = (project.repo_url or None) if project is not None else None
    repo = (drain.repo if drain is not None else None) or project_repo
    name = drain.name if drain is not None else drain_ref.strip()
    _require_same_repo(db, project_id=project_id, name=name, repo=repo, target=target, ref=key)
    drain = ensure(db, project_id, drain_ref, created_by=added_by)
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
    existing.spend_cap = parsed["spend_cap"]
    db.commit()
    db.refresh(drain)
    return payload(db, drain)


def remove_from_drain(db: Session, *, project_id: str, drain_ref: str, scope_ref: str) -> dict:
    """Take a scope out of a drain. The drain stays, even with no scopes: an empty drain
    idles, it does not end (PRD "Completion and notices")."""
    drain = get(db, project_id, drain_ref)
    # One answer for "no such PRD or line" and "not in this drain", in the caller's own words:
    # a different sentence for a key that resolves would say which keys exist in projects the
    # caller cannot read. Nothing bounds the scope by project here on purpose — a scope whose
    # project the key has since lost stays removable from the caller's own drain.
    absent = DrainNotFound(f"{(scope_ref or '').strip()!r} is not in drain {drain.name!r}")
    try:
        kind, target = _resolve_scope(db, scope_ref)
    except DrainNotFound:
        raise absent from None
    column = DrainScope.prd_id if kind == "prd" else DrainScope.line_id
    row = db.scalar(select(DrainScope).where(DrainScope.drain_id == drain.id,
                                             column == target.id))
    if row is None:
        raise absent
    drain.scopes.remove(row)
    db.commit()
    db.refresh(drain)
    return payload(db, drain)


# ---- the merger lease (GRPH-2398, PRD "Merge and review") ------------------------------------
#
# A drain has one merger, even when several hosts serve it. Each host's Merger asks for the
# lease before it lands a PR; the answer comes from ONE conditional UPDATE, so two hosts asking
# at once cannot both be told they hold it, and neither lands a PR the other is landing. The
# holder renews by asking again; a host that dies stops asking, the lease lapses, and the next
# attached host to ask takes merging over. No host keeps a list of who else is attached.

def merger_lease_seconds() -> int:
    """How long a grant lasts without renewal: the agent presence timeout (150s), the window
    the PRD gives a dead host's cluster leases, so a dead merger is replaced on the same clock."""
    from app.services.fleet import presence_ttl_seconds

    return presence_ttl_seconds()


def _aware(stamp: datetime | None) -> datetime | None:
    # SQLite hands back a naive datetime for a timezone=True column; it was written in UTC.
    if stamp is not None and stamp.tzinfo is None:
        return stamp.replace(tzinfo=timezone.utc)
    return stamp


def merger_payload(drain: Drain, *, now: datetime | None = None) -> dict:
    """Who merges this drain now. `agent_id: null` is nobody — any attached host may take it;
    a lapsed lease is reported with `live: false`, never as still held."""
    now = now or datetime.now(timezone.utc)
    expires = _aware(drain.merger_expires_at)
    live = bool(drain.merger_agent_id) and expires is not None and expires > now
    return {"agent_id": drain.merger_agent_id or None,
            "expires_at": expires.isoformat() if expires else None,
            "live": live}


def _lease_drain_for_scope(db: Session, scope_ref: str,
                           allowed: set[str]) -> tuple[Drain | None, str]:
    """`(drain, key)` for a Merger that names its scope: the drain holding that PRD or line
    in ANY project, or None when it is in no drain at all.

    A drain accepts a PRD from another project on the same repo, so a `--prd` Merger on that
    PRD asks as its own project and its drain lives in a sibling one. That drain is still the
    one whose merger is elected: filtering it by the caller's project told every such host
    "no drain, merge as before" and nothing was elected between them (the GRPH-2398 bounce).

    Standing is the scope's project or the drain's being one the caller may write. A scope
    with neither reads exactly as a key that names nothing, so the answer never says which
    keys exist in projects the caller cannot write — and never says "merge as before" about
    a scope that may well be in a drain.
    """
    ref = (scope_ref or "").strip()
    if not ref:
        raise DrainRefused("name the drain, or the scope the merger runs on")
    unknown = DrainNotFound(f"unknown scope {ref!r}: not a PRD or line key")
    try:
        kind, target = _resolve_scope(db, ref)
    except DrainNotFound:
        raise unknown from None
    row = _scope_row(db, kind, target.id)
    drain = db.get(Drain, row.drain_id) if row is not None else None
    if target.project_id not in allowed and (drain is None or drain.project_id not in allowed):
        raise unknown
    return drain, target.key


def merger_lease(db: Session, *, project_id: str, agent_id: str, drain_ref: str = "",
                 scope_ref: str = "", release: bool = False,
                 now: datetime | None = None,
                 allowed_project_ids: Iterable[str] | None = None) -> dict:
    """Take, renew or give back a drain's merger lease for `agent_id`.

    The drain is named directly (`drain_ref`, a drain of `project_id`), or found through a
    scope it holds (`scope_ref` — a `--prd`/`--line` Merger knows its scope, not its drain).
    A scope's drain is elected on whichever project holds it. Only a scope in NO drain
    answers `in_drain: false, drain: null, held: true`: there is no drain-wide merger to
    elect, so the Merger merges as it did before drains existed. A scope that is no PRD or
    line the caller may write (`allowed_project_ids`, default `project_id` alone) raises
    DrainNotFound, which a Merger reads as a lease it does not hold.

    `held` is whether `agent_id` holds the lease after this call; `holder` names who does
    when it is somebody else, so the host that is refused can say who merges instead.
    `released` is true only when this call gave the lease back, never for a release asked by
    a host that did not hold it. A drain in a project the caller may not write is elected on
    but not described: `drain`, `drain_id` and `holder` are null, and `reason` says why.
    """
    now = now or datetime.now(timezone.utc)
    allowed = {project_id, *(allowed_project_ids or ())}
    if drain_ref.strip():
        drain = get(db, project_id, drain_ref)
    else:
        drain, key = _lease_drain_for_scope(db, scope_ref, allowed)
        if drain is None:
            return {"drain": None, "drain_id": None, "in_drain": False, "held": True,
                    "holder": None, "expires_at": None, "released": False,
                    "reason": f"{key} is in no drain"}
    if release:
        stmt = (update(Drain).where(Drain.id == drain.id, Drain.merger_agent_id == agent_id)
                .values(merger_agent_id=None, merger_expires_at=None))
    else:
        # The one write that elects: it lands only when nobody holds the lease, the caller
        # already does (a renewal), or the holder's lease lapsed. Rowcount 0 = refused.
        stmt = (update(Drain)
                .where(Drain.id == drain.id,
                       or_(Drain.merger_agent_id.is_(None),
                           Drain.merger_agent_id == agent_id,
                           Drain.merger_expires_at.is_(None),
                           Drain.merger_expires_at <= now))
                .values(merger_agent_id=agent_id,
                        merger_expires_at=now + timedelta(seconds=merger_lease_seconds())))
    landed = db.execute(stmt.execution_options(synchronize_session=False)).rowcount == 1
    db.commit()
    db.refresh(drain)
    state = merger_payload(drain, now=now)
    held = state["live"] and drain.merger_agent_id == agent_id
    # Whether THIS call gave the lease back. A release from a host that did not hold it wrote
    # nothing, and answers false: the lease is still its holder's.
    out = {"in_drain": True, "held": held,
           "expires_at": state["expires_at"] if state["live"] else None,
           "released": bool(release) and landed}
    if drain.project_id not in allowed:
        # Elected, not described: the drain is a sibling project's, which this caller may not
        # read. It learns what it must — whether it merges — and nothing about that project.
        return {**out, "drain": None, "drain_id": None, "holder": None,
                "reason": "this scope is in a drain of another project; that drain's one "
                          "merger is elected across every project it serves"}
    return {**out, "drain": drain.name, "drain_id": drain.id,
            "holder": None if held else state["agent_id"] if state["live"] else None}
