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
# area: fleet
from __future__ import annotations

import re
import secrets
import uuid
from datetime import datetime, timedelta, timezone
from typing import Iterable

import httpx
from sqlalchemy import and_, delete, or_, select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session, selectinload

from app import tagging
from app.config import settings as app_settings
from app.models import Agent, AttemptTelemetry, Item, Line, Prd, Project
from app.models.drain import Drain, DrainCycle, DrainHost, DrainLease, DrainScope, DrainToken
from app.security import secrets as secret_store
from app.services import keys as keys_svc
from app.services.delegation import LANES, TIERS


class DrainRefused(ValueError):
    """A drain write the record will not take. The message names the reason."""


class HolderRefused(DrainRefused):
    """A token refusal from a box where a GitHub holder exists (GRPH-2874, P136 "Drains and
    CI"). `holder` names it: `box` (this box holds the App), `the org`, or `deployment …`.
    The drain host reads it as "do not fall back to the person's `gh` login"; a plain
    `DrainRefused` "no GitHub App is connected" is the only refusal that says no holder exists.
    """

    def __init__(self, message: str, *, holder: str) -> None:
        super().__init__(message)
        self.holder = holder


#: The one token refusal that says this box has no GitHub holder at all for the drain.
NO_GITHUB_HOLDER = "no GitHub App is connected to this box — connect one in Settings → GitHub"


class DrainNotFound(LookupError):
    """No drain by that id or name in this project."""


#: Per-scope settings `add_to_drain` accepts. Anything else is refused by name, never dropped:
#: a setting the operator typed that silently stops applying reads as one that does.
SCOPE_SETTINGS = ("priority", "tiers", "allow", "max_seats", "spend_cap")
#: Drain-level settings the REST write accepts.
DRAIN_SETTINGS = ("max_workers", "spend_cap", "merge", "tiers", "allows", "lease_seconds")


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
    return project_spend_limits(db, project_id)


def project_spend_limits(db: Session, project_id: str) -> dict:
    """The deployment's and the org's ceilings for one project (GRPH-2746).

    `{deployment, org, org_basis}`. Null is "looked, and none is stated", never "not read":
    a caller that could not load this is the unread answer, and must not treat a missing
    call as no ceiling. Reads no items — spend in the window is a different route. Drains
    and watchers both bind to this, so a watcher cannot see a deployment ceiling a drain
    does not, or the other way around.
    """
    from app.services import entitlements as entitlements_svc

    project = db.get(Project, project_id)
    org = entitlements_svc.org_spend_limit(db, project.org_id if project is not None else None)
    deployment = app_settings.fleet_spend_cap
    return {"deployment": deployment if isinstance(deployment, int) and not isinstance(deployment, bool)
            and deployment >= 0 else None,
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
            limits: dict | None = None, spend: dict[str, dict] | None = None,
            unjoined: list | None = None, now: datetime | None = None) -> dict:
    """The record as every surface returns it. `repo: null` is "the project never said",
    and is stated as `repo_known: false` so it cannot read as "no repo restriction"."""
    if keys is None:
        keys = _scope_keys(db, [drain])
    if limits is None:
        limits = _spend_limits(db, drain.project_id)
    if spend is None:
        spend = _scope_spend(db, [drain])
    now = now or datetime.now(timezone.utc)
    hosts = hosts_payload(drain, now=now)
    # GRPH-2600. Computed with the hosts so a caller that only asked for one drain
    # (a write's reply) still names a run that is draining a scope without a host row.
    if unjoined is None:
        unjoined = _unjoined_by_drain(db, [drain], keys, now=now).get(drain.id, [])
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
        "merger": merger_payload(drain, now=now),
        # GRPH-2411 ("Outposts"): the window a host's cluster lease lasts without renewal,
        # the hosts attached to the drain and the clusters they hold.
        "lease_seconds": lease_seconds_for(drain),
        "lease_seconds_set": drain.lease_seconds,
        "hosts": hosts,
        # GRPH-2600. False is "the live hosts were read and none declares gh". It is a
        # field of the record: hosts joining or leaving do not move it onto a host row.
        "capable_merger": _capable_merger(hosts),
        # Always a list. [] is "looked, and no unjoined run was seen in the lease
        # window" — a server that predates the field omits it, which is the other answer.
        "unjoined": unjoined,
        "leases": leases_payload(drain, now=now),
        # GRPH-2612. Always present. Null on the row is "not measured", which is not
        # "nothing waited" — that reading is a measured summary whose lists are empty.
        "reservation_waits": merge_reservation_waits(drain.reservation_waits),
        # GRPH-2633. Always present. Null on the row is "no host has reported a GitHub
        # rate limit", not "no limit was hit" — that reading is a measured budget whose
        # identity list is empty.
        "github_rate_limits": github_rate_limits_payload(drain.github_rate_limits, now=now),
    }


def list_drains(db: Session, project_id: str | None) -> list[dict]:
    if not project_id:
        return []
    # A bounded number of statements whatever the count of drains or scopes — the drains, all
    # their scopes, and the keys of the PRDs and lines those name — because this rides on every
    # `fleet_status` poll (test_drains pins that it does not grow with the scopes).
    rows = db.scalars(select(Drain).where(Drain.project_id == project_id)
                      .options(selectinload(Drain.scopes), selectinload(Drain.leases),
                               selectinload(Drain.hosts))
                      .order_by(Drain.created_at)).all()
    keys = _scope_keys(db, rows)
    if not rows:
        return []
    limits = _spend_limits(db, project_id)
    spend = _scope_spend(db, rows)
    now = datetime.now(timezone.utc)
    # One agent read for every drain on the poll, not one per scope and not one per drain.
    unjoined = _unjoined_by_drain(db, rows, keys, now=now)
    return [payload(db, d, keys, limits=limits, spend=spend,
                    unjoined=unjoined.get(d.id, []), now=now) for d in rows]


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


def claims_item(db: Session, drain: Drain, item) -> bool:
    """Does `drain` take `item`? Only when the item builds in the drain's repo (GRPH-2690).

    A project with several repositories runs one drain per repository. An item names its
    repository, or builds in the project's first (`items.item_repo`); an unpinned drain
    takes every item, as it did before the item carried a repository.
    """
    from app.services import items as items_svc

    return items_svc.builds_in(db, item, drain.repo)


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
    if "lease_seconds" in settings:
        # GRPH-2411: a drain may override the 150s presence window its cluster leases lapse on.
        drain.lease_seconds = _positive_int("lease_seconds", settings["lease_seconds"])
    db.commit()
    db.refresh(drain)
    return payload(db, drain)


def _resolve_scope(db: Session, ref: str, project_ids=None) -> tuple[str, Prd | Line]:
    """The PRD or line `ref` names.

    `project_ids`, when given, disambiguates a stored id or a number inside the
    caller's projects first (GRPH-2718: `db.get(Prd, "PRD-2")` is None once two
    projects hold that id). A display key is then resolved globally, so a drain
    can still hold a sibling project's PRD on the same repo (GRPH-2398). A stored
    id that is unique across the box still names that sibling; an ambiguous one
    is not a guess. A number with no project is not a stored id.
    """
    ref = (ref or "").strip()
    if not ref:
        raise DrainRefused("scope is required: a PRD key or a line key")
    ids = [p for p in (project_ids or []) if p]
    if ids:
        prd = keys_svc.prd_for_ref(db, ref, ids)
        if prd is not None:
            return "prd", prd
    parsed = tagging.parse(ref)
    if parsed and parsed[1] == "prd":
        row = keys_svc.find(db, ref, "prd")
        if row is not None:
            return "prd", row
    elif not ref.isdigit():
        sid = keys_svc.resolve_prd_in(db, ref, None)
        if sid:
            row = db.get(Prd, sid)
            if row is not None:
                return "prd", row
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
    # The caller's projects first, so a console id shared with another project
    # still names this drain's own PRD. A sibling display key misses that and
    # is resolved globally inside `_resolve_scope`.
    scope_projects = (
        list(allowed_project_ids) if allowed_project_ids is not None else [project_id])
    kind, target = _resolve_scope(db, scope_ref, scope_projects)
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

#: Why a merger-lease grant was not written (GRPH-2598). The word `gh` is the
#: capability the host's declaration lacked; the fleet logs this sentence as-is.
MERGER_LACKS_GH = "merger lease refused: this host's declaration lacks gh"

#: Why a cluster was not leased (GRPH-2599). NULL capabilities are not this:
#: an omitted list, or a row not yet stamped, still grants.
LACKS_PUSH = "cluster lease refused: this host's declaration lacks push"

#: Said on the declaration itself when the posted list has no `push`.
SEATING_LACKS_PUSH = "this host's declaration lacks push; seating nothing"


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
        kind, target = _resolve_scope(db, ref, allowed)
    except DrainNotFound:
        raise unknown from None
    row = _scope_row(db, kind, target.id)
    drain = db.get(Drain, row.drain_id) if row is not None else None
    if target.project_id not in allowed and (drain is None or drain.project_id not in allowed):
        raise unknown
    return drain, target.key


def _host_capability_list(db: Session, drain: Drain, agent_id: str) -> list | None:
    """This agent's latest stored capability list, or None when it declared none.

    No row and a NULL column are None. None is not "lacks push": an older
    client and the first cycle before a stamp still lease (GRPH-2599).
    """
    rows = list(db.scalars(select(DrainHost).where(
        DrainHost.drain_id == drain.id, DrainHost.agent_id == agent_id)).all())
    if not rows:
        return None
    row = max(rows, key=lambda r: _aware(r.seen_at) or datetime.min.replace(tzinfo=timezone.utc))
    caps = row.capabilities
    if isinstance(caps, list):
        return list(caps)
    return None


def _host_declares_gh(db: Session, drain: Drain, agent_id: str) -> bool:
    """True only when this agent's latest declaration on `drain` lists `gh`.

    No row, a NULL list (a row from before the column, or a post that omitted the
    field) and a list without `gh` are the same answer: this host has not declared
    the capability. Unread is not "has gh" (GRPH-2598).
    """
    rows = list(db.scalars(select(DrainHost).where(
        DrainHost.drain_id == drain.id, DrainHost.agent_id == agent_id)).all())
    if not rows:
        return False
    row = max(rows, key=lambda r: _aware(r.seen_at) or datetime.min.replace(tzinfo=timezone.utc))
    caps = row.capabilities
    return isinstance(caps, list) and "gh" in caps


def _refused_lacks_gh(drain: Drain, agent_id: str, allowed: set[str],
                      now: datetime) -> dict:
    """The grant was not written. A live holder is still named when this caller may
    read the drain; the reason names `gh` either way."""
    state = merger_payload(drain, now=now)
    holder = (state["agent_id"] if state["live"] and drain.merger_agent_id != agent_id
              else None)
    out = {"in_drain": True, "held": False,
           "expires_at": state["expires_at"] if state["live"] else None,
           "released": False, "reason": MERGER_LACKS_GH}
    if drain.project_id not in allowed:
        return {**out, "drain": None, "drain_id": None, "holder": None}
    return {**out, "drain": drain.name, "drain_id": drain.id, "holder": holder}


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

    A grant or a renewal is written only when this agent's latest declaration on the
    drain lists `gh` (GRPH-2598). No row, or a declaration that lacks it, answers
    `held: false` with a reason naming `gh`, and writes nothing. An explicit release
    does not need `gh`: giving the lease back is not merging.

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
    # GRPH-2598. The grant is the call. A declaration that lacks `gh` — including
    # no declaration at all — is not granted and not renewed. Release stays open:
    # a host that lost `gh` can still give the lease back.
    if not release and not _host_declares_gh(db, drain, agent_id):
        return _refused_lacks_gh(drain, agent_id, allowed, now)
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


# ---- outposts: hosts and their cluster leases (GRPH-2411, PRD "Outposts") --------------------
#
# Several hosts serve one drain. Each declares its capacity, adapters and seats on every cycle
# (`declare_host`, which also renews the leases it still builds) and leases a cluster before it
# seats it (`cluster_lease`). The server grants each cluster to one host: one row per item, and
# `drain_leases.item_id` is UNIQUE, so two hosts asking for overlapping clusters at once cannot
# both be granted. A host that stops renewing lapses after the drain's window (the presence
# timeout unless the drain overrides it). Another host may then take a lapsed item that had a
# branch only after checking the branch did not move after the lease lapsed; if it moved with
# work that has not landed, the items that own that branch are held for a person (`hold_lapsed`)
# instead of being built twice — a move whose PR is merged with an identical tree already landed
# (GRPH-2677).


def lease_seconds_for(drain: Drain) -> int:
    """The drain's own window, else the agent presence timeout (150s by default)."""
    if drain.lease_seconds:
        return int(drain.lease_seconds)
    return merger_lease_seconds()


def _live(stamp: datetime | None, now: datetime) -> bool:
    stamp = _aware(stamp)
    return stamp is not None and stamp > now


def _record_needs(drain: Drain) -> list[str]:
    """Capability names a host of this record is called out for lacking.

    The drain's `allows` (what every seat of the record may use), and `gh` when
    the record merges — the merger lease is granted only to a declaration that
    lists `gh`. Stored order, then `gh` if it was not already one of them.
    """
    needed = [n for n in (drain.allows or []) if isinstance(n, str) and n.strip()]
    if drain.merge and "gh" not in needed:
        needed.append("gh")
    return needed


def _capable_merger(hosts: list[dict]) -> bool:
    """True when some LIVE host's declaration lists `gh`.

    False is the look that found none: no hosts, a dead host that still lists
    `gh`, and a live host whose capabilities were never measured are the same
    answer. NULL capabilities are not "has gh" (GRPH-2598).
    """
    return any(h.get("live") and h.get("capabilities_known") and "gh" in (h.get("capabilities") or [])
               for h in hosts)


#: What a `--drain` registration puts in `capabilities.scope` (`watcher.DRAIN_RECORD`).
#: A run that declares it has joined the record. A `{prd}` or `{line}` scope has not.
_JOINED_SCOPE = "drain"


def _scope_on_drain(scope: dict, drain: Drain, keys: dict[str, str]) -> str | None:
    """The public scope key this registration is draining, when it is one of `drain`'s.

    `line: "*"` is the maintenance-line declaration (`run_scope` with no key). It
    matches a drain that holds any line, and is reported as `"*"` — that is what
    the run said, not a guess at which line.
    """
    prd = scope.get("prd")
    line = scope.get("line")
    prds: list[tuple[str, str]] = []
    lines: list[tuple[str, str]] = []
    for row in drain.scopes:
        stored = row.prd_id or row.line_id or ""
        public = keys.get(stored, stored)
        if row.prd_id:
            prds.append((stored, public))
        elif row.line_id:
            lines.append((stored, public))
    if isinstance(prd, str) and prd.strip():
        want = prd.strip()
        for stored, public in prds:
            if want in (stored, public):
                return public
        return None
    if not isinstance(line, str):
        return None
    want = line.strip()
    if want == "*":
        return "*" if lines else None
    if not want:
        return None
    for stored, public in lines:
        if want in (stored, public):
            return public
    return None


REVIEW_KEYS_CAPABILITY = "review_keys"


def _declares_review_keys(caps: dict) -> bool:
    """True only when the run said it can mint review keys. Version is never consulted."""
    raw = caps.get(REVIEW_KEYS_CAPABILITY)
    if raw is True:
        return True
    if isinstance(raw, str) and raw.strip().lower() in {"1", "true", "yes"}:
        return True
    listed = caps.get("capabilities")
    if isinstance(listed, list) and REVIEW_KEYS_CAPABILITY in listed:
        return True
    return False


def _looks_like_drain(*, caps: dict, label: str) -> bool:
    """A drain or `gbfleet until` run. A worker that happens to stamp a version is not one."""
    if caps.get("drain") or caps.get("scope"):
        return True
    return "gbfleet until" in (label or "").lower()


def stale_review_key_drains(agents: Iterable[dict]) -> list[dict]:
    """Live drains that cannot mint a review key, named with the version they reported.

    Reads the roster rows `fleet_status` already built, so this look does not load the
    project's agent table a second time. The server decides from the `review_keys`
    capability, never from the version number. A drain that reports no version is named
    `unknown`. `[]` means it looked and found none.
    """
    out = []
    for agent in agents:
        if agent.get("state") == "offline":
            continue
        caps = agent.get("capabilities") if isinstance(agent.get("capabilities"), dict) else {}
        label = agent.get("label") or ""
        if not _looks_like_drain(caps=caps, label=label):
            continue
        if _declares_review_keys(caps):
            continue
        agent_id = agent.get("id") or agent.get("agent_id") or ""
        out.append({
            "agent_id": agent_id,
            "name": label or agent_id,
            "version": _gbfleet_version(caps),
        })
    out.sort(key=lambda r: (r["name"], r["agent_id"]))
    return out


def _gbfleet_version(caps: dict) -> str:
    """The version the run declared, or `unknown` when it declared none.

    An older binary omits the field. That is not the same as a run that is
    absent: the row is here, and the version reads `unknown`.
    """
    for key in ("gbfleet", "version"):
        raw = caps.get(key)
        if isinstance(raw, str) and raw.strip():
            return raw.strip()
    return "unknown"


def _unjoined_by_drain(db: Session, drains: Iterable[Drain], keys: dict[str, str], *,
                       now: datetime | None = None) -> dict[str, list]:
    """Runs seen inside each drain's lease window that drain one of its scopes
    and have no host row on it (GRPH-2600).

    After a `--prd` / `--line` start joins the record that already holds its
    scope, the only run still draining that scope with no host row is one that
    never called `drain-host` — an older gbfleet. A registration whose scope
    names the drain record (`{"drain": ...}`) has joined and is not listed,
    even before its host row is written. One query for the project, whatever
    the number of drains or scopes.
    """
    drains = list(drains)
    out: dict[str, list] = {d.id: [] for d in drains}
    if not drains:
        return out
    now = now or datetime.now(timezone.utc)
    windows = {d.id: timedelta(seconds=lease_seconds_for(d)) for d in drains}
    cutoff = now - max(windows.values())
    agents = db.scalars(select(Agent).where(
        Agent.project_id == drains[0].project_id,
        Agent.last_seen_at >= cutoff)).all()
    for agent in agents:
        seen = _aware(agent.last_seen_at)
        if seen is None:
            continue
        caps = agent.capabilities if isinstance(agent.capabilities, dict) else {}
        scope = caps.get("scope")
        if not isinstance(scope, dict) or _JOINED_SCOPE in scope:
            continue
        host = caps.get("host")
        host = host.strip() if isinstance(host, str) else ""
        version = _gbfleet_version(caps)
        for drain in drains:
            if seen + windows[drain.id] <= now:
                continue
            if any(row.agent_id == agent.id for row in drain.hosts):
                continue
            matched = _scope_on_drain(scope, drain, keys)
            if matched is None:
                continue
            out[drain.id].append({
                "host": host,
                "agent_id": agent.id,
                "version": version,
                "scope": matched,
                "seen_at": seen.isoformat(),
            })
    for rows in out.values():
        rows.sort(key=lambda r: (r["host"], r["agent_id"], r["scope"]))
    return out


def hosts_payload(drain: Drain, *, now: datetime | None = None) -> list[dict]:
    """Each host's latest declaration. `live: false` is a host whose declaration is older than
    the lease window: it has stopped serving, and its leases lapse on the same clock.

    `serves: "all"` is a host that named no scopes: it seats the whole record
    (GRPH-2594). An empty scope list is that, not "serves nothing".
    `capabilities` stays `[]` when the column is NULL so a reader of the list
    still sees a list; `capabilities_known: false` is what says the list was
    not measured. `missing` is null in that case — unread is not "missing
    every capability the record needs".
    """
    now = now or datetime.now(timezone.utc)
    window = timedelta(seconds=lease_seconds_for(drain))
    merger = merger_payload(drain, now=now)
    held: dict[str, int] = {}
    leased: dict[str, list[str]] = {}
    for lease in drain.leases:
        if _live(lease.expires_at, now):
            held[lease.agent_id] = held.get(lease.agent_id, 0) + 1
            leased.setdefault(lease.agent_id, []).append(lease.item_key)
    needed = _record_needs(drain)
    out = []
    for row in drain.hosts:
        seen = _aware(row.seen_at)
        scopes = list(row.scopes or [])
        known = row.capabilities is not None
        declared = list(row.capabilities or [])
        out.append({
            "host": row.host,
            "host_id": row.host_id,
            "agent_id": row.agent_id,
            "capacity": row.capacity,
            "adapters": list(row.adapters or []),
            # NULL is not a list this host declared. Report the list as none,
            # and say so beside it: `capabilities_known` is the third answer.
            "capabilities": declared,
            "capabilities_known": known,
            "missing": None if not known else [n for n in needed if n not in declared],
            "seats": int(row.seats or 0),
            "scopes": scopes,
            # Empty or NULL seats the whole record. "all" is that fact, stated.
            "serves": "all" if not scopes else scopes,
            "leases": sorted(leased.get(row.agent_id, [])),
            "leased_items": held.get(row.agent_id, 0),
            "holds_merger": bool(merger["live"] and merger["agent_id"] == row.agent_id),
            "seen_at": seen.isoformat() if seen else None,
            "live": seen is not None and seen + window > now,
        })
    return out


def _lease_holder(lease: DrainLease, now: datetime) -> dict:
    """One owner and branch tip for both a lease refusal and the cycle's roster.

    A host looking at an outstanding delegation must be able to distinguish a
    lease on the same head from a branch which has moved since it was recorded.
    """
    expires = _aware(lease.expires_at)
    return {
        "item": lease.item_key,
        "agent_id": lease.agent_id,
        "host": lease.host,
        "branch": lease.branch,
        "head": lease.head,
        "expires_at": expires.isoformat() if expires else None,
        "live": _live(expires, now),
    }


def leases_payload(drain: Drain, *, now: datetime | None = None) -> list[dict]:
    """Every leased item: who holds it and whether the lease is still live. A lapsed row is
    reported `live: false` until another host takes it or a person clears it."""
    now = now or datetime.now(timezone.utc)
    return [_lease_holder(lease, now) for lease in drain.leases]


def _lease_drain(db: Session, project_id: str, drain_ref: str) -> Drain:
    if not (drain_ref or "").strip():
        raise DrainRefused("name the drain this host serves")
    return get(db, project_id, drain_ref)


def _lease_items(db: Session, refs: Iterable[str], allowed: set[str]) -> list[tuple[str, str]]:
    """`[(item id, key)]`, de-duplicated and in id order (so two hosts asking for overlapping
    clusters write their rows in the same order). An item that is not one this caller may
    write is refused by name, the same as one that does not exist."""
    out: dict[str, str] = {}
    for ref in refs or ():
        ref = str(ref or "").strip()
        if not ref:
            continue
        item_id = keys_svc.resolve_item(db, ref) or ref
        item = db.get(Item, item_id)
        if item is None or item.project_id not in allowed:
            raise DrainNotFound(f"no item {ref!r} this key may write")
        out[item.id] = item.key
    if not out:
        raise DrainRefused("name the items of the cluster to lease")
    return sorted(out.items())


class _LeaseRaced(Exception):
    """A conditional lease write found the row renewed or taken since it was read."""


def _scope_list(scopes: Iterable[str] | None) -> list[str]:
    """Public scope keys, stripped, de-duplicated, in the order given. Empty is no limit."""
    out: list[str] = []
    for raw in scopes or ():
        text = str(raw or "").strip()
        if text and text not in out:
            out.append(text)
    return out


def _host_row(db: Session, drain: Drain, host: str, agent_id: str) -> DrainHost | None:
    """This host's declaration.

    Hostname is not unique (GRPH-2596): two machines may report the same name, and
    each row is the one whose host id it declared. Match this agent on that hostname,
    then this agent's only row. A hostname shared by someone else is not this host's
    limit: looking the row up by name alone applies the other machine's scopes.
    """
    name = (host or "").strip()
    if name and agent_id:
        row = db.scalars(select(DrainHost).where(
            DrainHost.drain_id == drain.id, DrainHost.host == name,
            DrainHost.agent_id == agent_id).limit(1)).first()
        if row is not None:
            return row
    if agent_id:
        rows = db.scalars(select(DrainHost).where(
            DrainHost.drain_id == drain.id, DrainHost.agent_id == agent_id).limit(2)).all()
        if len(rows) == 1:
            return rows[0]
    if name and not agent_id:
        rows = db.scalars(select(DrainHost).where(
            DrainHost.drain_id == drain.id, DrainHost.host == name).limit(2)).all()
        if len(rows) == 1:
            return rows[0]
    return None


def _item_scope_keys(db: Session, items: list[Item]) -> dict[str, str]:
    """Item id -> the public scope key it belongs to. A line wins over a PRD.

    The same rendering `scope_payload` uses. A stored id the project no longer has
    renders as itself, so a comparison against a declared key still has an answer.
    """
    line_ids = {item.line_id for item in items if item.line_id}
    prd_ids = {item.prd_id for item in items if item.prd_id and not item.line_id}
    rendered: dict[str, str] = {}
    for model, kind, ids in ((Line, "line", line_ids), (Prd, "prd", prd_ids)):
        if not ids:
            continue
        rows = db.execute(select(model.id, model.number, Project.tag)
                          .join(Project, Project.id == model.project_id)
                          .where(model.id.in_(ids)))
        rendered.update({id_: tagging.render(tag, kind, number) for id_, number, tag in rows})
    out: dict[str, str] = {}
    for item in items:
        stored = item.line_id or item.prd_id or ""
        out[item.id] = rendered.get(stored, stored) if stored else ""
    return out


def _seat_limit(db: Session, drain: Drain, *, host: str, agent_id: str,
                scopes: Iterable[str] | None) -> set[str] | None:
    """The scopes this host may seat, or None when it may seat the whole record.

    A declared list and a list on this ask intersect when both are non-empty. Either
    alone is the limit. Both empty (no declaration, or a declaration that names none,
    and an ask that names none) is no limit. An empty intersection is a limit of nothing.
    """
    row = _host_row(db, drain, host, agent_id)
    declared = _scope_list(row.scopes if row is not None else None)
    requested = _scope_list(scopes)
    if declared and requested:
        return set(declared) & set(requested)
    if declared or requested:
        return set(declared or requested)
    return None


def _refuse_outside_scopes(db: Session, drain: Drain, *, host: str, agent_id: str,
                           wanted: list[tuple[str, str]],
                           scopes: Iterable[str] | None) -> None:
    """Refuse the ask, writing nothing, when an item sits outside this host's seating limit."""
    limit = _seat_limit(db, drain, host=host, agent_id=agent_id, scopes=scopes)
    if limit is None:
        return
    rows = list(db.scalars(select(Item).where(
        Item.id.in_([item_id for item_id, _ in wanted]))).all())
    public = _item_scope_keys(db, rows)
    outside = [f"{key} ({public.get(item_id) or 'no scope'})"
               for item_id, key in wanted if public.get(item_id, "") not in limit]
    if not outside:
        return
    allowed = ", ".join(sorted(limit)) or "nothing"
    raise DrainRefused(
        f"this host seats only {allowed}; {', '.join(outside)} is outside those scopes")


def _supervisor_branch(entry: dict) -> str:
    """The branch in a supervisor receipt precedes any quoted reason or commit."""
    detail = str(entry.get("detail") or "")
    if detail.startswith("gbfleet:"):
        quoted = detail.split("`", 2)
        if len(quoted) == 3:
            return quoted[1]
    return str(entry.get("branch") or "")


def _known_commits(item: Item, branch: str) -> list[str]:
    """The heads gbfleet recorded on the item that owns a lapsed lease's branch (GRPH-2990).

    Every note that names a head counts, not only `gbfleet: committed` (GRPH-3059): a build
    outcome, a trunk merge and a rebase name one too, and an item's first commit may be on
    the build outcome alone. The base a branch was cut from is not a head. The supervisor
    writes them about the item's own branch. The caller takes a cluster over from such a
    tip instead of holding it for a person."""
    from app.services import items as items_svc

    # Older head notes omit the branch. Only consider those on the identified owner.
    evidence = [entry for entry in item.evidence or [] if isinstance(entry, dict)
                and _supervisor_branch(entry) in ("", branch)]
    return list(dict.fromkeys([
        *items_svc.committed_commits(evidence),
        *items_svc.recorded_heads(evidence),
        *(sha for _, name, sha in items_svc.branch_heads(evidence) if name == branch),
    ]))


def _item_owns_branch(item: Item, branch: str) -> bool:
    """Whether `branch` is this item's own work, not a sibling's lease stamp (GRPH-3452).

    An older `keep` wrote the seated child's branch onto every lease row of the cluster, so
    a row naming the branch is not ownership. The item's own `branch` is, and so is a
    supervisor note that names this branch on this item — a commit, a cut, or a merge of main.
    """
    if (item.branch or "").strip() == branch:
        return True
    return any(_supervisor_branch(entry) == branch for entry in item.evidence or []
               if isinstance(entry, dict))


def _branch_owners(db: Session, drain_id: str, branch: str) -> dict[str, Item]:
    """The items of a drain whose own work `branch` is (GRPH-3452).

    Never read from who holds which lease row. The owner's row is taken over by another
    agent, or released, while a sibling's lapsed row still carries the dead seat's stamp;
    the stamp must then still resolve to the owner. The candidates are every item leased
    on the drain, whoever holds it now, and every open item of the drain's scopes whose own
    `branch` is this one. A done item is left out of the second group: a line reuses
    branch names, and a finished item's old name is not this branch.
    """
    leased = select(DrainLease.item_id).where(DrainLease.drain_id == drain_id)
    prds = select(DrainScope.prd_id).where(DrainScope.drain_id == drain_id,
                                           DrainScope.prd_id.is_not(None))
    lines = select(DrainScope.line_id).where(DrainScope.drain_id == drain_id,
                                             DrainScope.line_id.is_not(None))
    items = db.scalars(select(Item).where(or_(
        Item.id.in_(leased),
        and_(Item.branch == branch, Item.status != "done",
             or_(Item.prd_id.in_(prds), Item.line_id.in_(lines))))))
    return {item.id: item for item in items if _item_owns_branch(item, branch)}


def _retire_sibling_stamps(db: Session, *, drain_id: str, holder: str, branch: str,
                           owners: Iterable[str], now: datetime) -> None:
    """Clear the dead seat's branch from the lapsed rows of items that do not own it.

    Run when a lapsed row of the seat is taken over or held (GRPH-3452). After that the
    owner's row no longer says whose seat it was, and a sibling's leftover stamp would read
    as the sibling's own branch on the next ask. A row with no branch is taken without
    asking, which is what an item that was only in the cluster is owed.
    """
    db.execute(update(DrainLease).where(
        DrainLease.drain_id == drain_id, DrainLease.agent_id == holder,
        DrainLease.branch == branch, DrainLease.expires_at <= now,
        DrainLease.item_id.not_in(list(owners))).values(branch=None, head=None)
        .execution_options(synchronize_session=False))


def cluster_lease(db: Session, *, project_id: str, agent_id: str, drain_ref: str,
                  items: Iterable[str], host: str = "", takeover: bool = False,
                  release: bool = False, now: datetime | None = None,
                  allowed_project_ids: Iterable[str] | None = None,
                  scopes: Iterable[str] | None = None) -> dict:
    """Lease a whole cluster to this host, or refuse it whole.

    Every item is granted, renewed (the caller already holds it) or taken (its lease lapsed and
    nothing stands in the way), or NOTHING is written. `granted: false` says why: `held_by`
    names items another host holds live; `lapsed` names items whose holder stopped renewing
    while it had a branch. Those are taken only with `takeover=True`, which the caller sends
    after checking that branch did not move past `head` since the lease lapsed — a lapsed item
    with no branch had no seat building it, and is taken without asking. So is a lapsed item
    whose row names a branch that is another item's work (GRPH-3452): an older `keep` stamped
    the seated child's branch on the whole cluster, and that seat was not building this
    item. `known_commits` are the commits recorded on the items that own the branch. The conditional
    writes and the UNIQUE item column decide a race: a second host asking at the same moment
    finds the row taken and is refused, never told it holds it too.

    `release=True` gives back whatever of these items this agent holds and nothing else.
    """
    now = now or datetime.now(timezone.utc)
    allowed = {project_id, *(allowed_project_ids or ())}
    drain = _lease_drain(db, project_id, drain_ref)
    wanted = _lease_items(db, items, allowed)
    ids = [item_id for item_id, _ in wanted]
    if release:
        gone = db.execute(
            delete(DrainLease)
            .where(DrainLease.item_id.in_(ids), DrainLease.agent_id == agent_id)
            .execution_options(synchronize_session=False)).rowcount
        db.commit()
        return {"drain": drain.name, "drain_id": drain.id, "granted": False,
                "released": int(gone or 0), "items": [k for _, k in wanted]}
    # GRPH-2594. Before any write. A joined host names the one scope it seats; an item
    # of another scope of this record is refused whole, and nothing is leased.
    _refuse_outside_scopes(db, drain, host=host, agent_id=agent_id, wanted=wanted,
                           scopes=scopes)
    # GRPH-2599. The call. An explicit list without `push` seats nothing. NULL
    # (no row, or the field omitted) is not that list and still grants.
    stored = _host_capability_list(db, drain, agent_id)
    if stored is not None and "push" not in stored:
        return {"drain": drain.name, "drain_id": drain.id, "granted": False,
                "held_by": [], "lapsed": [], "items": [k for _, k in wanted],
                "expires_at": None, "reason": LACKS_PUSH}
    expires = now + timedelta(seconds=lease_seconds_for(drain))
    rows = {r.item_id: r for r in db.scalars(
        select(DrainLease).where(DrainLease.item_id.in_(ids))).all()}
    held_by: list[dict] = []
    lapsed: list[dict] = []
    owners_of: dict[tuple[str, str], dict[str, Item]] = {}
    # The lapsed seats (drain, holder, branch) whose owner is known and that this ask takes
    # a row of: on a grant, the stamp goes from the seat's other rows that do not own it.
    retire: set[tuple[str, str, str]] = set()
    for item_id, key in wanted:
        row = rows.get(item_id)
        if row is None:
            continue
        if row.agent_id == agent_id:
            continue
        if _live(row.expires_at, now):
            held_by.append(_lease_holder(row, now))
            continue
        if not row.branch:
            continue
        seat = (row.drain_id, row.branch)
        if seat not in owners_of:
            owners_of[seat] = _branch_owners(db, row.drain_id, row.branch)
        owners = owners_of[seat]
        if owners:
            retire.add((row.drain_id, row.agent_id, row.branch))
        # The branch is another item's work: this row is a sibling's stamp, not a seat.
        if takeover or (owners and item_id not in owners):
            continue
        lapsed.append({"item": key, "host": row.host, "agent_id": row.agent_id,
                       "branch": row.branch, "head": row.head,
                       "lapsed_at": _aware(row.expires_at).isoformat(),
                       "known_commits": list(dict.fromkeys(
                           sha for owner in owners.values()
                           for sha in _known_commits(owner, row.branch)))})
    refused = {"drain": drain.name, "drain_id": drain.id, "granted": False,
               "held_by": held_by, "lapsed": lapsed, "items": [k for _, k in wanted],
               "expires_at": None}
    if held_by or lapsed:
        return refused
    try:
        for item_id, key in wanted:
            row = rows.get(item_id)
            if row is None:
                db.add(DrainLease(id=f"dls_{uuid.uuid4().hex[:12]}", drain_id=drain.id,
                                  item_id=item_id, item_key=key, agent_id=agent_id,
                                  host=host or "", granted_at=now, expires_at=expires))
                db.flush()
                continue
            # The one write per item that grants: it lands only when the caller already holds
            # it or the holder's lease lapsed. Rowcount 0 = somebody renewed or took it since
            # the read above, and the whole cluster is refused.
            mine = row.agent_id == agent_id
            landed = db.execute(
                update(DrainLease)
                .where(DrainLease.id == row.id,
                       or_(DrainLease.agent_id == agent_id, DrainLease.expires_at <= now))
                .values(agent_id=agent_id, host=host or row.host, expires_at=expires,
                        **({} if mine else {"branch": None, "head": None, "granted_at": now,
                                            "drain_id": drain.id}))
                .execution_options(synchronize_session=False)).rowcount
            if landed != 1:
                raise _LeaseRaced(item_id)
        for drain_id, holder, branch in sorted(retire):
            _retire_sibling_stamps(db, drain_id=drain_id, holder=holder, branch=branch,
                                   owners=owners_of[(drain_id, branch)], now=now)
    except (IntegrityError, _LeaseRaced):
        db.rollback()
        holders = db.scalars(select(DrainLease).where(DrainLease.item_id.in_(ids))).all()
        refused["held_by"] = [_lease_holder(r, now) for r in holders
                              if r.agent_id != agent_id]
        return refused
    db.commit()
    return {"drain": drain.name, "drain_id": drain.id, "granted": True, "held_by": [],
            "lapsed": [], "items": [k for _, k in wanted], "expires_at": expires.isoformat()}


#: The statuses `hold_lapsed` blocks. An item already in review or done is not rebuilt anyway.
HOLDABLE_STATUSES = ("backlog", "next", "in_progress")


def hold_lapsed(db: Session, *, project_id: str, agent_id: str, drain_ref: str,
                items: Iterable[str], reason: str, branch: str = "",
                now: datetime | None = None,
                allowed_project_ids: Iterable[str] | None = None) -> dict:
    """Hold a lapsed cluster for a person: a dead host's branch moved after its lease lapsed.

    Its open items become `blocked` with `reason` as the blocker, so no host — this one or any
    other — builds them until a person has looked at that branch; the lapsed lease rows go, so
    the person clearing the blocker frees the cluster with nothing left behind. Refused, with
    nothing written, while any of the items is leased live: that host is still building.

    `branch` names the moved branch (GRPH-2677). An older `keep` stamped the seated child's
    branch onto the whole cluster, so even a single requested row can name a sibling's
    branch (GRPH-3452). Only the requested items that own the branch are held; who owns it
    is read across the drain, not from who holds which row now. When nothing in the drain
    owns it, a row naming it is held unless its item has a branch of its own. `unowned`
    says the named rows belong to siblings, so the caller can finish its checks. No row
    naming it means nothing is held. Empty keeps the whole-cluster hold an older caller
    sends.
    """
    from app.services import items as items_svc

    now = now or datetime.now(timezone.utc)
    allowed = {project_id, *(allowed_project_ids or ())}
    drain = _lease_drain(db, project_id, drain_ref)
    wanted = _lease_items(db, items, allowed)
    ids = [item_id for item_id, _ in wanted]
    text = (reason or "").strip()
    if not text:
        raise DrainRefused("say why the cluster is held for a person")
    rows = list(db.scalars(select(DrainLease).where(DrainLease.item_id.in_(ids))).all())
    owners_of: dict[str, dict[str, Item]] = {}
    retire: set[tuple[str, str]] = set()
    if branch:
        named = [r for r in rows if r.branch == branch]
        owned = set()
        for row in named:
            if row.drain_id not in owners_of:
                owners_of[row.drain_id] = _branch_owners(db, row.drain_id, branch)
            owners = owners_of[row.drain_id]
            if row.item_id in owners:
                owned.add(row.item_id)
                retire.add((row.drain_id, row.agent_id))
            elif not owners and not (db.get(Item, row.item_id).branch or "").strip():
                owned.add(row.item_id)
        wanted = [(item_id, key) for item_id, key in wanted if item_id in owned]
        ids = [item_id for item_id, _ in wanted]
        rows = [r for r in rows if r.item_id in owned]
        if not wanted:
            reply = {"drain": drain.name, "held": False, "blocked": [], "held_by": []}
            if named:
                reply["unowned"] = True
            return reply
    live = [r for r in rows if _live(r.expires_at, now)]
    if live:
        return {"drain": drain.name, "held": False, "blocked": [],
                "held_by": [{"item": r.item_key, "host": r.host, "agent_id": r.agent_id}
                            for r in live]}
    # Once the owner's row goes, a sibling's leftover stamp would read as its own branch.
    for drain_id, holder in sorted(retire):
        _retire_sibling_stamps(db, drain_id=drain_id, holder=holder, branch=branch,
                               owners=owners_of[drain_id], now=now)
    db.execute(delete(DrainLease).where(DrainLease.item_id.in_(ids))
               .execution_options(synchronize_session=False))
    db.commit()
    blocked = []
    for item_id, key in wanted:
        item = db.get(Item, item_id)
        if item is None or item.status not in HOLDABLE_STATUSES:
            continue
        items_svc.update_item(db, item_id, submitted_by=agent_id, status="blocked",
                              blocker=f"held for a person: {text}")
        blocked.append(key)
    return {"drain": drain.name, "held": True, "blocked": blocked, "held_by": []}


_WAIT_ITEMS = 100
_WAIT_PATHS = 40


def merge_reservation_waits(stored) -> dict:
    """One summary from every host that has measured. An absent column is not measured.

    One host's `measured: true` makes the merge measured. Totals and path counts add
    across those hosts. A host that has not measured does not contribute a zero.
    """
    if not isinstance(stored, dict):
        return {"measured": False, "total_seconds": None, "items": [], "paths": []}
    by_host = stored.get("by_host")
    if not isinstance(by_host, dict) or not by_host:
        return {"measured": False, "total_seconds": None, "items": [], "paths": []}
    total = 0.0
    items: list[dict] = []
    path_acc: dict[str, dict] = {}
    any_measured = False
    for summary in by_host.values():
        if not isinstance(summary, dict) or summary.get("measured") is not True:
            continue
        any_measured = True
        seconds = summary.get("total_seconds")
        if isinstance(seconds, (int, float)) and not isinstance(seconds, bool):
            total += float(seconds)
        for row in summary.get("items") or []:
            if isinstance(row, dict) and row.get("item"):
                items.append(dict(row))
        for row in summary.get("paths") or []:
            if not isinstance(row, dict):
                continue
            path = row.get("path")
            if not isinstance(path, str) or not path:
                continue
            bucket = path_acc.setdefault(path, {"waits": 0, "seconds": 0.0})
            waits = row.get("waits")
            took = row.get("seconds")
            if isinstance(waits, int) and not isinstance(waits, bool):
                bucket["waits"] += waits
            if isinstance(took, (int, float)) and not isinstance(took, bool):
                bucket["seconds"] += float(took)
    if not any_measured:
        return {"measured": False, "total_seconds": None, "items": [], "paths": []}
    paths = [{"path": path, "waits": bucket["waits"], "seconds": round(bucket["seconds"], 3)}
             for path, bucket in path_acc.items()]
    paths.sort(key=lambda row: (-row["waits"], -row["seconds"], row["path"]))
    return {
        "measured": True,
        "total_seconds": round(total, 3),
        "items": items[:_WAIT_ITEMS],
        "paths": paths[:_WAIT_PATHS],
    }


def _sanitize_reservation_waits(raw) -> tuple[dict | None, str | None]:
    """The slice to store, or `(None, note)` when this post must not touch the stored summary.

    A bad shape does not fail the host declaration and does not wipe a summary already
    stored. A measurement that cannot be read is not a measurement of zero.
    """
    if not isinstance(raw, dict) or not isinstance(raw.get("measured"), bool):
        return None, ("reservation waits were not a measured summary, so this post left "
                      "the stored waits as they were")
    items: list[dict] = []
    for row in raw.get("items") or []:
        if len(items) >= _WAIT_ITEMS:
            break
        if not isinstance(row, dict):
            continue
        item = str(row.get("item") or "").strip()
        seconds = row.get("seconds")
        if not item or isinstance(seconds, bool) or not isinstance(seconds, (int, float)):
            continue
        items.append({
            "item": item[:64],
            "seconds": round(float(seconds), 3),
            "holder": str(row.get("holder") or "")[:200],
            "reserved": str(row.get("reserved") or "")[:500],
            "seated": bool(row.get("seated")),
        })
    paths: list[dict] = []
    for row in raw.get("paths") or []:
        if len(paths) >= _WAIT_PATHS:
            break
        if not isinstance(row, dict):
            continue
        path = str(row.get("path") or "").strip()
        waits = row.get("waits")
        seconds = row.get("seconds")
        if not path or isinstance(waits, bool) or not isinstance(waits, int):
            continue
        if isinstance(seconds, bool) or not isinstance(seconds, (int, float)):
            continue
        paths.append({"path": path[:500], "waits": waits, "seconds": round(float(seconds), 3)})
    if raw["measured"] is False:
        total = None
    else:
        stated = raw.get("total_seconds")
        if isinstance(stated, (int, float)) and not isinstance(stated, bool):
            total = round(float(stated), 3)
        else:
            total = round(sum(row["seconds"] for row in items), 3)
    return {
        "measured": raw["measured"],
        "total_seconds": total,
        "items": items,
        "paths": paths,
    }, None


# ---- the GitHub budget (GRPH-2633, P134 "Seeing the GitHub budget") -------------------------
#
# A GitHub rate limit belongs to an identity (the person's token today, an App installation
# later), not to a host: every host using that identity shares the one allowance. Each host
# posts the last rate-limit event it saw per identity under `by_host`, so one declaration does
# not erase another's, and the record aggregates the last event per identity across hosts.
# Null on the column is "no host has reported", not "no limit was hit".

#: The most identities one host's post may name, and the most hosts aggregated per identity.
_RATE_IDENTITIES = 32
_RATE_HOSTS = 64
_RATE_LIMITS = frozenset({"graphql", "rest"})
_RATE_KINDS = frozenset({"person", "app"})


def _rate_reset(value) -> str | None:
    """A reset instant as an ISO string, or None. An unreadable value is None, not a guess."""
    if not isinstance(value, str) or not value.strip():
        return None
    text = value.strip()
    try:
        parsed = datetime.fromisoformat(text.replace("Z", "+00:00"))
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed.isoformat()


def _sanitize_github_rate_limits(raw) -> tuple[dict | None, str | None]:
    """The slice to store, or `(None, note)` when this post must not touch the stored budget.

    A bad shape does not fail the host declaration and does not wipe a budget already
    stored. A rate limit that cannot be read is not a clean allowance.
    """
    if not isinstance(raw, dict) or not isinstance(raw.get("measured"), bool):
        return None, ("github rate limits were not a measured summary, so this post left "
                      "the stored budget as it was")
    identities: dict[str, dict] = {}
    raw_ids = raw.get("identities")
    if isinstance(raw_ids, dict):
        for identity, row in raw_ids.items():
            if len(identities) >= _RATE_IDENTITIES:
                break
            name = str(identity or "").strip()
            if not name or not isinstance(row, dict):
                continue
            limit = str(row.get("limit") or "").strip().lower()
            if limit not in _RATE_LIMITS:
                continue  # an event that cannot name its limit is not one we can show
            seen_at = _rate_reset(row.get("seen_at"))
            if seen_at is None:
                continue  # no clock to order the last event per identity
            kind = str(row.get("kind") or "").strip().lower()
            remaining = row.get("remaining")
            identities[name[:200]] = {
                "kind": kind if kind in _RATE_KINDS else "person",
                "limit": limit,
                "reset_at": _rate_reset(row.get("reset_at")),
                "remaining": (remaining if isinstance(remaining, int)
                              and not isinstance(remaining, bool) and remaining >= 0
                              else None),
                "seen_at": seen_at,
            }
    return {"measured": raw["measured"], "identities": identities}, None


def _rate_active(reset_at: str | None, now: datetime) -> bool:
    """True while the hold stands. A reset that cannot be read stays held: treating it as
    free now is the quiet reading (the same rule the model-limit holds use)."""
    if reset_at is None:
        return True
    try:
        parsed = datetime.fromisoformat(reset_at)
    except ValueError:
        return True
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return now < parsed


def github_rate_limits_payload(stored, *, now: datetime | None = None) -> dict:
    """The last rate-limit event per identity across every host that reported one.

    An absent column is `measured: False` — not "no limit was hit". One host's
    `measured: True` makes the budget measured; the newest `seen_at` per identity is
    the event shown, and `hosts` names every host that reported that identity.
    """
    now = now or datetime.now(timezone.utc)
    if not isinstance(stored, dict):
        return {"measured": False, "identities": []}
    by_host = stored.get("by_host")
    if not isinstance(by_host, dict) or not by_host:
        return {"measured": False, "identities": []}
    latest: dict[str, dict] = {}
    hosts: dict[str, list[str]] = {}
    any_measured = False
    for host, summary in by_host.items():
        if not isinstance(summary, dict) or summary.get("measured") is not True:
            continue
        any_measured = True
        ids = summary.get("identities")
        if not isinstance(ids, dict):
            continue
        for identity, row in ids.items():
            if not isinstance(row, dict):
                continue
            seen = str(row.get("seen_at") or "")
            cur = latest.get(identity)
            if cur is None or seen > str(cur.get("seen_at") or ""):
                latest[identity] = row
            names = hosts.setdefault(identity, [])
            if host not in names:
                names.append(str(host))
    if not any_measured:
        return {"measured": False, "identities": []}
    out = []
    for identity in sorted(latest):
        row = latest[identity]
        reset_at = row.get("reset_at")
        out.append({
            "identity": identity,
            "kind": row.get("kind") or "person",
            "limit": row.get("limit") or "graphql",
            "reset_at": reset_at,
            "remaining": row.get("remaining"),
            "seen_at": row.get("seen_at"),
            "active": _rate_active(reset_at, now),
            "hosts": sorted(hosts.get(identity, []))[:_RATE_HOSTS],
        })
    return {"measured": True, "identities": out}


#: 16 hex chars is 64 bits, the floor a declared host id must clear (GRPH-2596). Longer
#: hex is the same kind of id. Anything else is refused rather than stored: a short token
#: would make the collision check look strict while two hosts could still share it.
_HOST_ID = re.compile(r"^[0-9a-f]{16,128}$")


def _host_id_token(host_id: str | None) -> str:
    """The declared id, or '' when the caller sent none (an older client, not a collision)."""
    token = (host_id or "").strip().lower()
    if not token:
        return ""
    if _HOST_ID.fullmatch(token) is None:
        raise DrainRefused(
            "host id must be at least 64 bits of hex from the host's random source")
    return token


def _host_proof_token(host_proof: str | None) -> str:
    """The restart secret, or '' when the caller sent none. A present value that is not
    hex is a broken client, not a missing secret."""
    token = (host_proof or "").strip().lower()
    if not token:
        return ""
    if _HOST_ID.fullmatch(token) is None:
        raise DrainRefused("host proof must be at least 64 bits of hex")
    return token


def _proof_matches(have: str | None, sent: str) -> bool:
    if not sent or not have or len(have) != len(sent):
        return False
    return secrets.compare_digest(have, sent)


def _issue_proof() -> str:
    """128 bits. Rotated on every accepted declaration, so a copied file goes stale."""
    return secrets.token_hex(16)


def _row_live(row: DrainHost, drain: Drain, now: datetime) -> bool:
    """The same clock `hosts_payload` uses: a declaration inside the lease window is live."""
    seen = _aware(row.seen_at)
    return seen is not None and seen + timedelta(seconds=lease_seconds_for(drain)) > now


def _prior_reclaimable(row: DrainHost, drain: Drain, now: datetime) -> bool:
    """The displaced agent can still be live: its seen_at at displacement plus the lease window.

    A missing `prior_seen_at` is not a reclaim. Keeping it would hand the old proof back
    with no clock, which reads as a right that never ages out."""
    seen = _aware(row.prior_seen_at)
    return (row.prior_agent_id is not None and seen is not None
            and seen + timedelta(seconds=lease_seconds_for(drain)) > now)


def _clear_prior(row: DrainHost) -> None:
    row.prior_agent_id = None
    row.prior_proof = None
    row.prior_seen_at = None


def _host_id_row(db: Session, drain_id: str, token: str) -> DrainHost | None:
    return db.scalar(select(DrainHost).where(DrainHost.drain_id == drain_id,
                                             DrainHost.host_id == token))


def _note_lacks_push(reply: dict, capabilities) -> dict:
    """Say so on the declaration when the posted list has no `push` (GRPH-2599).

    Omitted capabilities are not a list and say nothing. A reason already set
    (a refused host id) stays: that refusal is why the declaration did not land.
    """
    if capabilities is None or reply.get("reason"):
        return reply
    posted = {str(a).strip() for a in capabilities if str(a or "").strip()}
    if "push" not in posted:
        reply["reason"] = SEATING_LACKS_PUSH
    return reply


def _declaration(drain: Drain, name: str, token: str, *, accepted: bool,
                 reason: str | None = None, renewed: list[str] | None = None,
                 released: list[str] | None = None, lost: list[str] | None = None,
                 expires: datetime | None = None, host_proof: str | None = None,
                 merger_released: bool = False, conceal: bool = False) -> dict:
    out = {"drain": None if conceal else drain.name,
           "drain_id": None if conceal else drain.id, "host": name,
           "host_id": token or None, "accepted": accepted,
           "lease_seconds": lease_seconds_for(drain),
           "renewed": sorted(renewed or []), "released": sorted(released or []),
           "lost": sorted(lost or []), "merger_released": merger_released,
           "expires_at": expires.isoformat() if expires else None}
    # Only an accepted declaration learns the next secret. A refusal that carried it
    # would hand a colliding host the means to take the id. The secret is this caller's,
    # so concealing the sibling drain's name does not conceal it.
    if accepted and host_proof:
        out["host_proof"] = host_proof
    if reason:
        out["reason"] = reason
    return out


def declare_host(db: Session, *, project_id: str, agent_id: str, drain_ref: str = "",
                 host: str, capacity: int | None = None, adapters: Iterable[str] = (),
                 seats: int = 0, keep: Iterable[dict] = (), host_id: str | None = None,
                 host_proof: str | None = None, reservation_waits=None,
                 github_rate_limits=None,
                 now: datetime | None = None, scopes: Iterable[str] | None = None,
                 scope_ref: str = "", capabilities: Iterable[str] | None = None,
                 renew_leases: bool = True, update_offer: bool = True,
                 allowed_project_ids: Iterable[str] | None = None) -> dict:
    """One host's cycle on its drain: what it offers, and the leases it still builds.

    Writes the host's row (capacity, adapters, seats, now). Renews every lease of this agent
    named in `keep` (`{"item", "branch", "head"}` — the seat's branch and its last commit, which
    a host taking the lease after a lapse compares against) and gives back every other lease
    this agent holds on the drain: a cluster whose seat is gone is free again on this cycle,
    not after a timeout. A kept item that is no longer this agent's (it lapsed and another host
    took it) is answered in `lost`, so the host can say its seat now races nobody's lease.

    `capabilities`, when sent, replaces the stored list (usable adapters plus `gh` and/or
    `push`, measured this cycle). Omitted, the stored list is left as it was — an old
    client that does not send the field must not wipe a capability or drop the merger
    lease. An explicit list without `gh` drops the merger lease when this agent holds
    it (GRPH-2598). No item is touched.

    `renew_leases=False` writes the host row and maybe releases the merger lease, and
    does not renew or give back cluster leases. The capability stamp that runs before a
    merge sends it so: an empty `keep` with the default would free every cluster this
    agent holds. `update_offer=False` leaves capacity, adapters and seats as stored, for
    that same stamp.

    The drain is named (`drain_ref`) or found through a scope (`scope_ref`), the same
    standing check as the merger lease, so a host whose key cannot name a sibling
    project's drain can still declare on it.

    `host_id` (GRPH-2596) is the id the host saved. A live row already holding that id for a
    different agent is refused and nothing is written: the first declarer keeps the id and
    its leases. The same agent declaring it again is accepted, and so is a row whose
    declaration has lapsed. Two callers inserting one new id are settled by the unique
    column: the insert that loses is the same refusal, not an error. A call that sends no
    id is an older client and is still one row per hostname.

    `host_proof` is the secret the last accepted declaration of this id returned. A restart
    registers a new agent while the old row is still live; presenting the current secret
    keeps the id and rotates it. A clone that copied the files presents the same secret, so
    the displaced agent is remembered, with the `seen_at` it had then, and takes the id back
    for as long as that agent could still be live (that time plus the lease window). The
    new holder's own renewals do not drop the right: a clone declares again whenever its
    leases change, and the live original must still be able to reclaim. Once the window
    passes, the right is gone and a dead restart's agent cannot take the id. A secret the
    holder has already rotated past, presented by anyone else, is refused outright.
    """
    if capabilities is not None and isinstance(capabilities, str):
        raise DrainRefused("capabilities is a list of names, not one string")
    now = now or datetime.now(timezone.utc)
    allowed = {project_id, *(allowed_project_ids or ())}
    if (drain_ref or "").strip():
        drain = get(db, project_id, drain_ref)
    elif (scope_ref or "").strip():
        drain, key = _lease_drain_for_scope(db, scope_ref, allowed)
        if drain is None:
            raise DrainNotFound(f"{key} is in no drain")
    else:
        raise DrainRefused("name the drain, or the scope this host serves")
    name = (host or "").strip()[:128]
    if not name:
        raise DrainRefused("declare the host this drain runs on")
    names: list[str] = []
    if update_offer:
        if capacity is not None and (isinstance(capacity, bool) or not isinstance(capacity, int)
                                     or capacity < 0):
            raise DrainRefused("capacity must be a whole number of seats, or null")
        if isinstance(seats, bool) or not isinstance(seats, int) or seats < 0:
            raise DrainRefused("seats must be a whole number")
        names = sorted({str(a).strip() for a in adapters or () if str(a or "").strip()})
    token = _host_id_token(host_id)
    proof = _host_proof_token(host_proof) if token else ""
    conceal = drain.project_id not in allowed
    if token:
        row = _host_id_row(db, drain.id, token)
        # Set when this call is the restart, or the displaced agent taking the id back.
        # Those paths rotate the secret themselves. A same-agent renewal also rotates,
        # and keeps a displaced agent's reclaim until that agent's window has passed.
        succeeded = False
        if row is not None and row.agent_id != agent_id and _row_live(row, drain, now):
            if _proof_matches(row.host_proof, proof):
                # Same machine, new agent — or a clone holding the current secret. The
                # old agent can reclaim with the secret it holds until its own window
                # ends. Remember its seen_at before this call overwrites the row's.
                row.prior_agent_id = row.agent_id
                row.prior_proof = row.host_proof
                row.prior_seen_at = _aware(row.seen_at)
                row.host_proof = _issue_proof()
                succeeded = True
            elif (row.prior_agent_id == agent_id
                  and _proof_matches(row.prior_proof, proof)
                  and _prior_reclaimable(row, drain, now)):
                # The agent a copied secret displaced is still inside its window. It
                # keeps the id; the copy is not given a reclaim of its own.
                _clear_prior(row)
                row.host_proof = _issue_proof()
                succeeded = True
            else:
                # Refused before any write. The holder keeps its row and its leases, and
                # this caller has nothing under the id to release — it declares before
                # it leases. An expired prior matches this refusal too: the window, not
                # a later renewal, is what ends the right.
                return _declaration(
                    drain, name, token, accepted=False, conceal=conceal,
                    reason=f"host id {token} is already declared by a live host")
        if row is None:
            # An older row for this hostname that never carried an id. Stamp the id onto
            # it when it is this agent, or when it has stopped declaring. A different
            # live host on that hostname keeps its row; this id gets a new one.
            legacy = db.scalar(select(DrainHost).where(
                DrainHost.drain_id == drain.id, DrainHost.host == name,
                DrainHost.host_id.is_(None)))
            if legacy is not None and (legacy.agent_id == agent_id
                                       or not _row_live(legacy, drain, now)):
                row = legacy
        if row is None:
            row = DrainHost(id=f"dhs_{uuid.uuid4().hex[:12]}", drain_id=drain.id, host=name,
                            host_id=token, agent_id=agent_id, host_proof=_issue_proof())
            db.add(row)
        elif not succeeded:
            # Same agent renewing, or a lapsed row taken by whoever asks. The current
            # secret rotates either way, so a file copied before this declaration does
            # not match it. A renewal does not drop the displaced agent's reclaim: that
            # lasts until prior_seen_at plus the lease window. A different agent taking
            # a lapsed row starts clean.
            if row.agent_id != agent_id or not _prior_reclaimable(row, drain, now):
                _clear_prior(row)
            row.host_proof = _issue_proof()
        row.host = name
        row.host_id = token
        row.agent_id = agent_id
    else:
        # An older client sends no id. Its row is the one for this hostname that
        # also has none. A hostname shared by hosts that did declare ids is not
        # this row: picking one of them would overwrite somebody else's agent.
        # limit(1) so two NULL rows (NULL does not collide with NULL) are not a
        # MultipleResultsFound that reads as a crash.
        row = db.scalars(select(DrainHost).where(
            DrainHost.drain_id == drain.id, DrainHost.host == name,
            DrainHost.host_id.is_(None)).limit(1)).first()
        if row is None:
            row = DrainHost(id=f"dhs_{uuid.uuid4().hex[:12]}", drain_id=drain.id, host=name,
                            agent_id=agent_id)
            db.add(row)
        row.agent_id = agent_id
    if update_offer:
        row.capacity = capacity
        row.adapters = names
        row.seats = seats
    # GRPH-2594. Replaced every cycle. Empty (omitted or []) is no seating limit, and
    # clears a limit this host declared on an earlier cycle. A capability stamp repeats
    # the scopes this host already seats, so this write does not drop them.
    row.scopes = _scope_list(scopes)
    row.seen_at = now
    # GRPH-2612. Omitted means "this post did not measure", which must not clear a
    # summary already stored. A bad shape is the same: the lease still renews.
    waits_note = None
    if reservation_waits is not None:
        stored, waits_note = _sanitize_reservation_waits(reservation_waits)
        if stored is not None:
            current = dict(drain.reservation_waits or {})
            by_host = dict(current.get("by_host") or {})
            by_host[name] = stored
            # A new dict, so SQLAlchemy writes the JSON column instead of missing the mutation.
            drain.reservation_waits = {"by_host": by_host}
    # GRPH-2633. Omitted means "this post did not measure the GitHub budget", which must
    # not clear a budget already stored. A bad shape is the same: the lease still renews.
    rate_note = None
    if github_rate_limits is not None:
        stored_rate, rate_note = _sanitize_github_rate_limits(github_rate_limits)
        if stored_rate is not None:
            current = dict(drain.github_rate_limits or {})
            by_host = dict(current.get("by_host") or {})
            by_host[name] = stored_rate
            drain.github_rate_limits = {"by_host": by_host}
    merger_released = False
    if capabilities is not None:
        caps = sorted({str(a).strip() for a in capabilities if str(a or "").strip()})
        row.capabilities = caps
        # The next declaration without `gh` drops the lease. Items stay where they are.
        if "gh" not in caps:
            landed = db.execute(
                update(Drain).where(Drain.id == drain.id, Drain.merger_agent_id == agent_id)
                .values(merger_agent_id=None, merger_expires_at=None)
                .execution_options(synchronize_session=False)).rowcount
            merger_released = landed == 1
    # Captured before flush: a unique-constraint rollback expires `drain`, and the
    # refusal must still be able to name the drain without reading it back.
    label, drain_id, window_seconds = drain.name, drain.id, lease_seconds_for(drain)
    issued_proof = row.host_proof if token else None
    try:
        db.flush()
    except IntegrityError:
        db.rollback()
        if not token:
            raise
        # The read above missed a row the other declaration inserted first.
        return {"drain": None if conceal else label,
                "drain_id": None if conceal else drain_id, "host": name,
                "host_id": token, "accepted": False, "lease_seconds": window_seconds,
                "renewed": [], "released": [], "lost": [], "merger_released": False,
                "expires_at": None,
                "reason": f"host id {token} is already declared by a live host"}
    expires = now + timedelta(seconds=window_seconds)
    if not renew_leases:
        db.commit()
        reply = _declaration(drain, name, token, accepted=True, renewed=[], released=[],
                             lost=[], expires=expires, host_proof=issued_proof,
                             merger_released=merger_released, conceal=conceal)
        # The stamp posts renew_leases false and can still carry a waits payload.
        # A bad shape was skipped above; say so on this return too.
        if waits_note:
            reply["reservation_waits_unrecorded"] = waits_note
        if rate_note:
            reply["github_rate_limits_unrecorded"] = rate_note
        return _note_lacks_push(reply, capabilities)
    by_key: dict[str, dict] = {}
    for entry in keep or ():
        if isinstance(entry, dict) and str(entry.get("item") or "").strip():
            by_key[str(entry["item"]).strip()] = entry
    ids = {keys_svc.resolve_item(db, k) or k: k for k in by_key}
    renewed: list[str] = []
    lost: list[str] = []
    mine = {r.item_id: r for r in db.scalars(
        select(DrainLease).where(DrainLease.agent_id == agent_id,
                                 DrainLease.drain_id == drain.id)).all()}
    for item_id, key in ids.items():
        lease = mine.pop(item_id, None)
        if lease is None:
            lost.append(key)
            continue
        entry = by_key[key]
        values: dict = {"expires_at": expires, "host": name}
        if entry.get("branch"):
            values["branch"] = str(entry["branch"])[:255]
        if entry.get("head"):
            values["head"] = str(entry["head"])[:64]
        # Conditional on still holding it: a host that took this lease after it lapsed keeps
        # it, and this renewal neither extends nor rewrites that host's lease.
        landed = db.execute(
            update(DrainLease).where(DrainLease.id == lease.id, DrainLease.agent_id == agent_id)
            .values(**values).execution_options(synchronize_session=False)).rowcount
        (renewed if landed == 1 else lost).append(lease.item_key)
    released = sorted(lease.item_key for lease in mine.values())
    if mine:
        db.execute(delete(DrainLease)
                   .where(DrainLease.id.in_([lease.id for lease in mine.values()]),
                          DrainLease.agent_id == agent_id)
                   .execution_options(synchronize_session=False))
    db.commit()
    reply = _declaration(drain, name, token, accepted=True, renewed=renewed,
                         released=released, lost=lost, expires=expires,
                         host_proof=issued_proof, merger_released=merger_released,
                         conceal=conceal)
    if waits_note:
        reply["reservation_waits_unrecorded"] = waits_note
    if rate_note:
        reply["github_rate_limits_unrecorded"] = rate_note
    return _note_lacks_push(reply, capabilities)


# ---- finished cycles (GRPH-2627) -------------------------------------------------------------
#
# A host's declaration says it is serving. A finished cycle says a pass ended, which versions
# it ran, and whether that pass stalled. `promote` reads these rows. A row with no channel is
# not a Beta host, and a row that does not say whether it stalled is refused rather than stored
# as clean.

_CYCLE_CHANNELS = frozenset({"", "beta", "stable"})


def _version_text(value: str | None, *, field: str) -> str:
    text = str(value or "").strip()
    if len(text) > 64:
        raise DrainRefused(f"{field} is longer than 64 characters")
    return text


def _cycle_payload(row: DrainCycle, drain: Drain) -> dict:
    finished = _aware(row.finished_at)
    return {
        "id": row.id,
        "drain": drain.name,
        "drain_id": drain.id,
        "host": row.host,
        "host_id": row.host_id,
        "fleet_version": row.fleet_version or "",
        "box_version": row.box_version or "",
        "cli_version": row.cli_version or "",
        "stalled": row.stalled,
        "channel": row.channel or "",
        "finished_at": finished.isoformat() if finished else None,
    }


def record_cycle(db: Session, *, project_id: str, drain_ref: str, host: str,
                 stalled: bool, channel: str = "", fleet_version: str = "",
                 box_version: str = "", cli_version: str = "",
                 host_id: str | None = None, now: datetime | None = None) -> dict:
    """Record one finished cycle on a host of this project's drain.

    `stalled` has to be a bool. A caller that omits it is refused: storing that as not
    stalled would be a clean cycle nobody observed. `channel` is `beta`, `stable`, or
    empty. Empty is kept and means the box has not been set; `promote` does not count it
    as one of our Beta hosts.
    """
    now = now or datetime.now(timezone.utc)
    if not isinstance(stalled, bool):
        raise DrainRefused("stalled must be true or false — a missing stall is not a clean cycle")
    side = (channel or "").strip().lower()
    if side not in _CYCLE_CHANNELS:
        raise DrainRefused("channel must be beta, stable, or empty when the box has not been set")
    drain = _lease_drain(db, project_id, drain_ref)
    name = (host or "").strip()[:128]
    if not name:
        raise DrainRefused("name the host this cycle ran on")
    token = _host_id_token(host_id)
    row = DrainCycle(
        id=f"cyc_{uuid.uuid4().hex[:12]}", drain_id=drain.id, host=name,
        host_id=token or None, fleet_version=_version_text(fleet_version, field="fleet_version"),
        box_version=_version_text(box_version, field="box_version"),
        cli_version=_version_text(cli_version, field="cli_version"),
        stalled=stalled, channel=side, finished_at=now)
    db.add(row)
    db.commit()
    return _cycle_payload(row, drain)


def list_cycles(db: Session, project_id: str, prd_id: str | None = None) -> dict:
    """Every finished cycle on this project's drains. `governed` is true because this looked.

    An empty `cycles` list is "nothing has been recorded", not a clean pass. The caller
    (`promote`) says which check that fails.

    `prd_id` (the caller is a key limited to that PRD) reads only the drain holding it, and
    `scoped_to_prd` then says so: the list is that drain's, not the whole project's.
    """
    query = select(Drain).where(Drain.project_id == project_id)
    if prd_id:
        query = query.where(Drain.id.in_(
            select(DrainScope.drain_id).where(DrainScope.prd_id == prd_id)))
    drains = db.scalars(query.options(selectinload(Drain.cycles))).all()
    rows = [_cycle_payload(cycle, drain) for drain in drains for cycle in drain.cycles]
    rows.sort(key=lambda row: row["finished_at"] or "")
    out = {"governed": True, "cycles": rows, "project_id": project_id}
    if prd_id:
        out["scoped_to_prd"] = prd_id
    return out


# ---- GitHub installation tokens (GRPH-2632, P134 "Tokens for drain hosts") -------------------
#
# A drain host asks the box for a token for the repository its drain is pinned to, on the
# credential it already declares with. The box mints it from the connected App (GRPH-2631),
# scoped to that one repository and the App's permissions, valid at most one hour, and records
# which host asked and when. The token goes to the asking host only: it is stored encrypted
# until it expires so that revoking the credential can revoke every outstanding token on
# GitHub at once (owner decision 2026-12-17). No read surface returns it.

#: GitHub's own ceiling for an installation token. The box records no longer life even if
#: GitHub's answer names one.
TOKEN_TTL = timedelta(hours=1)
_TOKEN_TIMEOUT = 10.0


def _token_repository(db: Session, drain: Drain) -> tuple[str, str, str]:
    """`(host, owner, name)` of the repository this drain covers, or a refusal naming why not.

    The drain's pinned repo, or its project's when the drain was made before the project said
    (`_pin_repo`'s two sources). A drain covers one repo, so the token is scoped to it without
    the host naming one — a host cannot ask for a repository its drain does not cover.
    """
    repo = drain.repo
    if repo is None:
        project = db.get(Project, drain.project_id)
        repo = project.repo_url if project is not None else None
    match = re.match(r"^([^/]+)/([^/]+)/([^/]+)$", (repo or "").strip())
    if match is None:
        raise DrainRefused(
            "this drain has no repository recorded, so there is nothing to scope a token to")
    return match.group(1), match.group(2), match.group(3)


def _mint_installation_token(jwt_token: str, installation_id: str, repo_name: str,
                             now: datetime) -> tuple[str, datetime]:
    """One repository-scoped installation token from GitHub, and its expiry capped at an hour."""
    from app.services import github_app

    url = f"{github_app.API}/app/installations/{installation_id}/access_tokens"
    headers = {"Authorization": f"Bearer {jwt_token}", "Accept": "application/vnd.github+json"}
    try:
        resp = httpx.post(
            url, headers=headers,
            json={"repositories": [repo_name], "permissions": dict(github_app.PERMISSIONS)},
            timeout=_TOKEN_TIMEOUT)
        if int(getattr(resp, "status_code", 0) or 0) == 422:
            # GRPH-3382: an App connected before `statuses` was asked for lacks it, and GitHub
            # refuses the whole mint for a permission the installation does not have.
            resp = httpx.post(
                url, headers=headers,
                json={"repositories": [repo_name],
                      "permissions": github_app.without_statuses(github_app.PERMISSIONS)},
                timeout=_TOKEN_TIMEOUT)
    except (httpx.TimeoutException, httpx.HTTPError, OSError) as exc:
        raise DrainRefused(
            f"the box could not reach GitHub to mint a token: {type(exc).__name__}") from exc
    status = int(getattr(resp, "status_code", 0) or 0)
    if status not in (200, 201):
        raise DrainRefused(f"GitHub refused the token mint ({status})")
    try:
        body = resp.json()
    except (ValueError, TypeError) as exc:
        raise DrainRefused("GitHub's answer could not be read") from exc
    token = str(body.get("token") or "") if isinstance(body, dict) else ""
    raw_expiry = str(body.get("expires_at") or "") if isinstance(body, dict) else ""
    if not token or not raw_expiry:
        raise DrainRefused("GitHub's answer carried no token or expiry")
    try:
        expires = datetime.fromisoformat(raw_expiry.replace("Z", "+00:00"))
    except ValueError as exc:
        raise DrainRefused("GitHub's answer carried an unreadable expiry") from exc
    if expires.tzinfo is None:
        expires = expires.replace(tzinfo=timezone.utc)
    return token, min(expires, now + TOKEN_TTL)


def grant_github_token(db: Session, *, project_id: str, agent_id: str, api_key_id: str,
                       drain_ref: str = "", scope_ref: str = "", host: str,
                       host_id: str | None = None,
                       allowed_project_ids: Iterable[str] | None = None,
                       now: datetime | None = None) -> dict:
    """One installation token for a drain host, on its drain credential: minted here when
    this box holds the App's key, pulled from the holder when it does not (GRPH-2857).

    Refusals name which gate failed: no App connected and no installation that names a holder,
    a holder that gave no token, a repository the App does not reach (`not_installed` is
    GitHub saying no; a failure to ask is said as that, never as "no"), a drain with no
    repository, or a host that did not declare itself. The grant is recorded with the host,
    the credential and the time; the token itself is returned here only.
    """
    from app.services import github_app

    now = now or datetime.now(timezone.utc)
    allowed = {project_id, *(allowed_project_ids or ())}
    if (drain_ref or "").strip():
        drain = get(db, project_id, drain_ref)
    elif (scope_ref or "").strip():
        drain, key = _lease_drain_for_scope(db, scope_ref, allowed)
        if drain is None:
            raise DrainNotFound(f"{key} is in no drain")
    else:
        raise DrainRefused("name the drain, or the scope this host serves")
    name = (host or "").strip()[:128]
    if not name:
        raise DrainRefused("declare the host this token is for")
    row = github_app.get_row(db)
    if not github_app.connected(row):
        # The key is not on this box. A box that can pull a token still hands the host one,
        # so the drain's `gh` calls act as the installation and not as a person.
        pulled = _pull_github_token(db, drain, now)
        if pulled is None:
            raise DrainRefused(NO_GITHUB_HOLDER)
        return _record_github_grant(
            db, drain=drain, api_key_id=api_key_id, agent_id=agent_id, host=name,
            host_id=host_id, now=now, **pulled)
    # This box holds the App: every refusal from here names it as the holder, so the host
    # does not fall back to a person's `gh` login (GRPH-2874).
    try:
        rhost, owner, rname = _token_repository(db, drain)
        if rhost != "github.com":
            raise DrainRefused(f"{rhost} is not GitHub, so a GitHub App cannot reach it")
        try:
            jwt_token = github_app.app_jwt(row)
        except github_app.GitHubAppError as exc:
            raise DrainRefused(str(exc)) from exc
        answer = github_app.ask_installation(jwt_token, owner, rname)
        if answer["state"] == "not_installed":
            raise DrainRefused(f"the App is not installed on {owner}/{rname}")
        if answer["state"] != "reachable":
            raise DrainRefused(
                f"could not ask GitHub whether the App reaches {owner}/{rname}: "
                f"{answer['detail']}")
        token, expires = _mint_installation_token(
            jwt_token, answer["installation_id"], rname, now)
    except HolderRefused:
        raise
    except DrainRefused as exc:
        raise HolderRefused(str(exc), holder="box") from exc
    return _record_github_grant(
        db, drain=drain, api_key_id=api_key_id, agent_id=agent_id, host=name, host_id=host_id,
        now=now, token=token, expires=expires, repository=f"{owner}/{rname}",
        installation_id=answer["installation_id"], holder="box",
        identity=f"{row.slug}[bot]" if row.slug else f"app:{row.app_id}",
        app={"slug": row.slug, "name": row.name, "owner": row.owner})


def _record_github_grant(db: Session, *, drain: Drain, api_key_id: str, agent_id: str,
                         host: str, host_id: str | None, now: datetime, token: str,
                         expires: datetime, repository: str, installation_id: str,
                         holder: str, identity: str, app: dict) -> dict:
    """Record one grant — the host, the credential, the time — and answer the host."""
    # Expired rows are dead on GitHub's side; the table holds only what revocation can act on.
    # synchronize_session=False: SQLite hands the column back naive, and the in-Python
    # evaluator cannot compare it against an aware `now` (the SQL side compares fine).
    db.execute(delete(DrainToken).where(DrainToken.expires_at <= now)
               .execution_options(synchronize_session=False))
    db.add(DrainToken(
        id=f"dtk_{uuid.uuid4().hex[:12]}", drain_id=drain.id, api_key_id=api_key_id,
        agent_id=agent_id, host=host, host_id=_host_id_token(host_id) or None,
        repository=repository, installation_id=installation_id,
        token=secret_store.encrypt(token), granted_at=now, expires_at=expires))
    db.commit()
    return {
        "token": token,
        "expires_at": expires.isoformat(),
        "repository": repository,
        "kind": "app",
        # GRPH-2875: the drain's start line names the connector and the holder it used.
        "connector": "github",
        "identity": identity,
        "holder": holder,
        "app": app,
    }


#: A pulled token with less life than this is not handed to a host: the host asks again
#: inside its own refresh margin, and a cache that answers the same dying token each time
#: would have it ask on every `gh` call until the token expired.
_PULL_MIN_LIFE = timedelta(minutes=10)


def _pull_github_token(db: Session, drain: Drain, now: datetime) -> dict | None:
    """The token for this drain's repository from the installation's holder, for a box that
    does not hold the App's key itself (GRPH-2857, GRPH-P136 "GitHub").

    None when no `github` installation is granted on the drain's project and repository —
    there is no holder to ask, and the caller's "no App" refusal stands. A holder that gives
    no token is a refusal naming the holder and its reason; nothing else is tried for it.
    The token is the box's cached one while it is live (`installation_sync.forge_token`).
    """
    from app.models import Installation, InstallationGrant
    from app.services import installation_sync
    from app.services.registration import deployment_id

    try:
        rhost, owner, rname = _token_repository(db, drain)
    except DrainRefused:
        return None
    if rhost != "github.com":
        return None
    repo_url = f"{rhost}/{owner}/{rname}"
    rows = db.execute(
        select(Installation, InstallationGrant)
        .join(InstallationGrant, InstallationGrant.installation_id == Installation.id)
        .where(Installation.connector == "github",
               InstallationGrant.project_id == drain.project_id)
        .order_by(Installation.created_at, Installation.id)).all()
    inst = next((i for i, grant in rows
                 if (grant.repo_url or "").strip().lower() == repo_url.lower()), None)
    if inst is None:
        return None
    if inst.holder == "box" and inst.holder_deployment_id == deployment_id(db):
        raise HolderRefused(
            f"the holder for {owner}/{rname} is this box, and it holds no GitHub App key — "
            f"connect the App again in Settings → GitHub", holder="box")
    who = "the org" if inst.holder == "org" else (
        f"deployment {inst.holder_deployment_id or 'unnamed'}")

    def ask():
        got = installation_sync.forge_token(db, installation_id=inst.id, repo=repo_url, now=now)
        when = None
        if got.status == "ok" and got.token and got.expires_at:
            try:
                when = datetime.fromisoformat(got.expires_at.replace("Z", "+00:00"))
            except ValueError:
                when = None
            if when is not None and when.tzinfo is None:
                when = when.replace(tzinfo=timezone.utc)
        return got, when

    minted, expires = ask()
    if expires is not None and minted.cached and expires - now < _PULL_MIN_LIFE:
        installation_sync.forget_token(db, installation_id=inst.id, repo=repo_url)
        minted, expires = ask()
    if minted.status != "ok" or not minted.token:
        why = minted.reason or minted.status
        if minted.detail:
            why = f"{why}: {minted.detail}"
        raise HolderRefused(f"no token from the holder ({who}) for {owner}/{rname}: {why}",
                            holder=who)
    if expires is None or expires <= now:
        raise HolderRefused(
            f"the holder ({who}) answered a token for {owner}/{rname} with no readable expiry",
            holder=who)
    label = (inst.account_label or "").strip()
    return {
        "token": minted.token, "expires": min(expires, now + TOKEN_TTL),
        "repository": f"{owner}/{rname}", "installation_id": inst.id, "holder": inst.holder,
        "identity": f"the GitHub App installation on {label or owner} (held by {who})",
        "app": {"slug": "", "name": "", "owner": label},
    }


def grant_gitlab_token(db: Session, *, project_id: str, agent_id: str, api_key_id: str,
                       drain_ref: str = "", scope_ref: str = "", host: str,
                       host_id: str | None = None,
                       allowed_project_ids: Iterable[str] | None = None,
                       now: datetime | None = None) -> dict:
    """The holder's GitLab token for a drain host's repository (GRPH-2862, P136 "GitLab").

    `gbfleet` opens, updates and merges a merge request with this token. The repository is
    the drain's own (a host cannot name another), on `gitlab.com` or any other GitLab host a
    person named on an installation. The token comes from the installation's holder through
    the box's cache (`installation_sync.forge_token`): minted here with the stored service
    account's token when this box holds it, pulled from the org — a project access token that
    expires within the hour — when the org does. Two calls for one repository inside one
    `expires_at` make one token call.

    Every refusal names the holder and its reason. A missing token is that; an org that
    answers `gitlab_token_unavailable` is that, and the box never hands out a stored
    service-account token in its place. Nothing here falls back to `gh`.
    """
    from app.services import gitlab, installation_sync
    from app.services import projects as projects_svc

    now = now or datetime.now(timezone.utc)
    allowed = {project_id, *(allowed_project_ids or ())}
    if (drain_ref or "").strip():
        drain = get(db, project_id, drain_ref)
    elif (scope_ref or "").strip():
        drain, key = _lease_drain_for_scope(db, scope_ref, allowed)
        if drain is None:
            raise DrainNotFound(f"{key} is in no drain")
    else:
        raise DrainRefused("name the drain, or the scope this host serves")
    if not (host or "").strip():
        raise DrainRefused("declare the host this token is for")
    raw = drain.repo
    if raw is None:
        project = db.get(Project, drain.project_id)
        raw = project.repo_url if project is not None else None
    try:
        repo_url = projects_svc.normalize_repo_url(raw) or ""
    except ValueError:
        repo_url = ""
    if not repo_url:
        raise DrainRefused(
            "this drain has no repository recorded, so there is nothing to scope a token to")
    if not gitlab.is_gitlab_repo(db, repo_url):
        raise DrainRefused(f"{repo_url} is not on a GitLab host this box serves "
                           f"(gitlab.com, or a host named on a GitLab installation)")
    rhost, _, path = repo_url.partition("/")
    inst = gitlab.installation_for(db, drain.project_id, repo_url)
    if inst is None:
        raise DrainRefused(f"no GitLab installation is granted on {repo_url}, so there is no "
                           f"holder to ask for a token; gh is not tried")
    who = gitlab.holder_words(db, inst)

    def ask():
        got = installation_sync.forge_token(db, installation_id=inst.id, repo=repo_url, now=now)
        when = None
        if got.status == "ok" and got.token and got.expires_at:
            try:
                when = datetime.fromisoformat(got.expires_at.replace("Z", "+00:00"))
            except ValueError:
                when = None
            if when is not None and when.tzinfo is None:
                when = when.replace(tzinfo=timezone.utc)
        return got, when

    minted, expires = ask()
    if expires is not None and minted.cached and expires - now < _PULL_MIN_LIFE:
        installation_sync.forget_token(db, installation_id=inst.id, repo=repo_url)
        minted, expires = ask()
    if minted.status != "ok" or not minted.token:
        why = minted.reason or minted.status
        if minted.detail:
            why = f"{why}: {minted.detail}"
        raise DrainRefused(f"no GitLab token from the holder ({who}) for {repo_url}: {why}")
    if expires is None or expires <= now:
        raise DrainRefused(
            f"the holder ({who}) answered a token for {repo_url} with no readable expiry")
    label = (inst.account_label or "").strip()
    return {
        "token": minted.token,
        "expires_at": min(expires, now + TOKEN_TTL).isoformat(),
        "repository": path,
        "base_url": f"https://{rhost}",
        "kind": "gitlab",
        "forge": "gitlab",
        "connector": "gitlab",
        "holder": inst.holder,
        "installation_id": inst.id,
        "identity": f"the GitLab service account on {label or path.split('/')[0]} "
                    f"(held by {who})",
    }


def revoke_github_tokens_for_key(db: Session, key_id: str, *,
                                 now: datetime | None = None) -> dict:
    """Revoke on GitHub every unexpired token minted on this credential (owner decision 7).

    Best effort per token: a GitHub failure must not undo the credential's revocation, and a
    token GitHub would not revoke is left UNREVOKED with the problem named — a failed revoke
    must not read as a dead token. Expired rows are swept: GitHub has already killed them.
    """
    from app.services import github_app

    now = now or datetime.now(timezone.utc)
    rows = db.scalars(select(DrainToken).where(
        DrainToken.api_key_id == key_id, DrainToken.revoked_at.is_(None),
        DrainToken.expires_at > now)).all()
    revoked, problems = 0, []
    for row in rows:
        token = secret_store.decrypt(row.token)
        if not token:
            row.revoke_problem = ("the stored token could not be read — "
                                  "SECRET_ENCRYPTION_KEY may have been rotated")
            problems.append(f"{row.repository}: {row.revoke_problem}")
            continue
        try:
            resp = httpx.delete(
                f"{github_app.API}/installation/token",
                headers={"Authorization": f"token {token}",
                         "Accept": "application/vnd.github+json"},
                timeout=_TOKEN_TIMEOUT)
            status = int(getattr(resp, "status_code", 0) or 0)
            detail = ""
        except (httpx.TimeoutException, httpx.HTTPError, OSError) as exc:
            status, detail = 0, f"the box could not reach GitHub: {type(exc).__name__}"
        if status == 204:
            row.revoked_at = now
            row.revoke_problem = ""
            revoked += 1
            # A pulled token is also the box's cached one for that repository (GRPH-2857).
            # It is dead on GitHub now, so the cache must not hand it to the next caller.
            from app.services import installation_sync
            installation_sync.forget_token(db, installation_id=row.installation_id,
                                           repo=f"github.com/{row.repository}")
        else:
            row.revoke_problem = detail or f"GitHub answered {status}"
            problems.append(f"{row.repository}: {row.revoke_problem}")
    db.execute(delete(DrainToken).where(DrainToken.expires_at <= now)
               .execution_options(synchronize_session=False))
    db.commit()
    return {"revoked": revoked, "failed": len(problems), "problems": problems}
