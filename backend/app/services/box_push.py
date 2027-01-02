"""The box's org-view push (GBC-P8 S7 / GRPH-1454).

One request per sync, carrying every project on this box. The console
(`POST /api/sync/box-push`) accepts counts and rates only: no titles, no
prose, no id that is not a rule slug. A replay of the same payload reuses
its idempotency key. A refusal is logged and not retried until the payload
changes. A network failure is resent in full on the next sync.

GRPH-1675: each project entry may also carry `counts` (items by status, open claims,
active agents — integers only) and `publishing` (the project's `publish_to_org` flags).
Both are new fields, and a console that predates them refuses unknown fields, so they are
sent only when the console advertises `box_push_counts` on its `/api/config`. A console
that says nothing, or cannot be read, gets the push without them.

GRPH-2262: the same push may carry one `publication` record for this deployment (the
destination it served, whether publishing is on, the last commit, the last result). It is
sent only when the console advertises `box_push_publication`. It never carries the
credential path or the credential bytes. An older console gets the push without it.

GRPH-2910: once a receipt has listed `rule_level`, each rule that is on also carries `level`
(`observe` | `enforce`). `state` alone reads `on` for both. A rule with no level (off,
unmeasured) omits the field; it is never null.

GRPH-P121: the weekly work summary (`push_work_summary`) rides the same sync, right after
the box push, and only once that push's receipt lists `work_summary`. See its docstring.
"""
# area: cloud
from __future__ import annotations

import hashlib
import json
import logging
import re
import threading
from collections.abc import Iterator
from contextlib import contextmanager

import httpx
from sqlalchemy import func, select, text
from sqlalchemy.orm import Session

from datetime import datetime, timedelta, timezone

from app.models import Agent, Item, Observation, Project, RuleDecisionPull, SyncProject
from app.services import rule_measure
from app.services import rule_pack
from app.services import rule_proposals
from app.services import rule_toggles
from app.services import rules as rules_svc

logger = logging.getLogger("graphban.box_push")

_TIMEOUT = 30.0
_RULE_ID = re.compile(r"^[a-z][a-z0-9_.-]{0,63}$")
_REASON_CODE = re.compile(r"^[a-z][a-z_]{0,47}$")
_STATES = ("on", "off", "advisory")
#: The feature a console advertises when it accepts `counts` and `publishing` (GBC-170).
COUNTS_FEATURE = "box_push_counts"
#: The feature a console advertises when it accepts the deployment `publication` record
#: (GRPH-2262). Same probe as the counts: an older console refuses unknown fields.
PUBLICATION_FEATURE = "box_push_publication"
_ITEM_STATUSES = ("backlog", "next", "in_progress", "review", "done", "blocked")
_PROBE_TIMEOUT = 10.0

#: Payload hash the console last refused. Same process, same payload: do not post again.
_refused_key: str | None = None
#: The console and credential of the last linked push (the credential hashed).
_linked_auth: tuple[str, str] | None = None


#: GBC-279: the receipt capability that lets a push carry `build` and `failing`. Until a
#: receipt has named it (and a legacy sync key's never does) neither field is sent.
BUILD_CAPABILITY = "box_build"
_box_build_seen = False
#: GBC-P23 (GRPH-1978): the receipt capability that lets the assignable-people push mark the
#: linked engineer's own entry `self: true`. Same seen-capabilities state as `box_build`.
SELF_CAPABILITY = "assignable_self"
_assignable_self_seen = False
#: GRPH-P121 / GBC-P25 S7: the receipt capability that lets the box send the weekly work
#: summary. Same seen-capabilities state as `box_build`.
WORK_SUMMARY_CAPABILITY = "work_summary"
_work_summary_seen = False
#: GRPH-P121 S-v2: the capability that adds the gate, line, attention and delivery rows. It is
#: additive: a console that lists it gets the summary whether or not it lists `work_summary`.
WORK_SUMMARY_V2_CAPABILITY = "work_summary_v2"
_work_summary_v2_seen = False
#: GBC-652 (GRPH-2910): the receipt capability that lets a pushed rule carry `level`.
RULE_LEVEL_CAPABILITY = "rule_level"
_rule_level_seen = False
#: GRPH-2911: the capability that lets an `applied` outcome for a `create` proposal name the
#: item it created (`item_id`). Same seen-capabilities state as `box_build`.
PROPOSAL_ITEM_CAPABILITY = "proposal_item_id"
_proposal_item_seen = False
#: GRPH-P152 S3 (GRPH-3163): one receipt capability per repository-wide scan category, so each
#: scanner can ship on its own. The stack report carries a category in `health.repository`
#: only once the latest receipt has listed its capability.
SCAN_CATEGORY_CAPABILITIES = {
    "secrets": "scan_secrets",
    "inventory": "scan_inventory",
    "config": "scan_config",
    "branch_protection": "scan_branch_protection",
    # GRPH-3463: the design results of `health.design`, one capability each.
    "design_approval": "design_approval",
    "design_currency": "design_currency",
    "design_match": "design_match",
    "design_labels": "design_labels",
    "design_rules": "design_rules",
    "design_security_review": "design_security_review",
}
#: Projects whose first work summary (up to 52 weeks) the console has taken in full. Every
#: later push in this process sends the 9-week window. A restart backfills again, which the
#: console's last-write-wins makes harmless.
_summary_backfilled: set[str] = set()
#: One work-summary push at a time in this worker process (GRPH-2365). Two sync requests
#: handled by the same worker queue here. Workers do not share it: `_one_summary_push`
#: adds the Postgres lock that holds across them.
_summary_lock = threading.Lock()
#: Postgres advisory-lock key for the work-summary push: one push at a time across every
#: API worker of this box. Fixed and distinct from `leader._BOOT_KEY` and `_LEADER_KEY`.
_SUMMARY_PUSH_KEY = 0x4752_4248_0003
#: Start of the current run of failed project pushes; None while nothing is failing.
_failing_since: datetime | None = None
_SHA = re.compile(r"^[0-9a-fA-F]{7,64}$")
_STAGE = "project_push"
_REASON_MAX = 280
_CONTROL = re.compile(r"[\x00-\x1f\x7f-\x9f]")


def reset_refusal() -> None:
    """Tests start from a box that has not just been refused."""
    global _refused_key, _box_build_seen, _assignable_self_seen, _failing_since
    global _work_summary_seen, _work_summary_v2_seen, _rule_level_seen, _proposal_item_seen
    global _last_sync_push, _linked_auth
    _last_sync_push = _linked_auth = None
    _rule_level_seen = False
    _proposal_item_seen = False
    _refused_key = None
    _box_build_seen = False
    _assignable_self_seen = False
    _work_summary_seen = False
    _work_summary_v2_seen = False
    _summary_backfilled.clear()
    _failing_since = None


def _build() -> dict:
    from app.config import settings
    from app.version import __version__

    out = {"version": __version__}
    sha = settings.resolved_git_sha
    if _SHA.match(sha):
        out["git_sha"] = sha
    return out


def _trim_reason(reason: str | None) -> str:
    text = _CONTROL.sub(" ", reason or "").strip() or "unknown"
    return text[:_REASON_MAX]


def _iso(dt: datetime) -> str:
    return _aware(dt).astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _failing(db: Session) -> dict | None:
    """The contract's `failing`: set while any synced project's latest push was refused or
    unknown, else None. Triage and spec-revision reports never touch these rows.

    `since` is the start of the run. A row's `last_push_at` is overwritten by every attempt,
    so the start is held in `_failing_since`, refreshed on every box push, gated or not, so a
    run that began before `box_build` was seen keeps its start. Accepted limit: that start
    lives in this process. After a restart mid-run, `since` is the earliest failing row's
    latest attempt, which is later than the true start of the run."""
    global _failing_since
    rows = list(db.scalars(select(SyncProject).where(
        SyncProject.last_push_result.in_(("refused", "unknown")))))
    if not rows:
        _failing_since = None
        return None
    rows.sort(key=lambda r: (_aware(r.last_push_at) or datetime.max.replace(tzinfo=timezone.utc),
                             r.local_project_id))
    first = _aware(rows[0].last_push_at) or datetime.now(timezone.utc)
    if _failing_since is None or first < _failing_since:
        _failing_since = first
    return {"since": _iso(_failing_since), "stage": _STAGE,
            "reason": _trim_reason(rows[-1].last_push_reason)}


def _state(on: bool, enforcement: str) -> str:
    if not on:
        return "off"
    if enforcement == "advisory":
        return "advisory"
    return "on"


def _reason_code(status: str, reason: object) -> str | None:
    """The console accepts a reason code or null, never the prose the measure layer stores."""
    if status == "measured":
        return None
    if isinstance(reason, str) and _REASON_CODE.match(reason):
        return reason
    if status == "insufficient":
        return "below_minimum_n"
    if isinstance(reason, str) and "adoption" in reason:
        return "no_adoption_time"
    return "no_measurement"


def _effect(cell: dict) -> dict:
    status = cell.get("status")
    if status not in ("measured", "insufficient", "unavailable"):
        status = "unavailable"
    value = cell.get("value")
    if status != "measured" or isinstance(value, bool) or not isinstance(value, (int, float)):
        value = None
    n = cell.get("n")
    min_n = cell.get("min_n")
    return {
        "status": status,
        "value": value,
        "n": n if isinstance(n, int) and n >= 0 else 0,
        "min_n": min_n if isinstance(min_n, int) and min_n >= 0 else 0,
        "reason": _reason_code(status, cell.get("reason")),
    }


def _profile_state(db: Session, project_id: str, rule_id: str) -> str | None:
    """The applied profile's pin for this rule, or null when no profile is applied."""
    profile_id = rule_measure.project_profile(db, project_id)
    if not profile_id:
        pull = db.get(RuleDecisionPull, "instance")
        profile_id = pull.profile if pull is not None else None
    pack = rule_pack.CURRENT
    prof = pack.profiles.get(profile_id) if pack is not None and profile_id else None
    if not isinstance(prof, dict):
        return None
    pin = (prof.get("rules") or {}).get(rule_id)
    if not isinstance(pin, dict):
        return None
    state = pin.get("state", "on")
    return state if state in _STATES else None


def _rule(db: Session, project_id: str, rule_id: str, level: str | None = None) -> dict:
    rule = rule_toggles.LIBRARY[rule_id]
    resolved = rule_toggles.resolve(db, rule_id, project_id)
    on = bool(resolved["on"]["value"])
    counts = rule_measure.project_counts(db, rule_id, project_id)
    rules = rule_measure.project_effect(db, project_id, rule_id).get("rules") or []
    summary = rules[0] if rules else {}
    after = (summary.get("escape_rate") or {}).get("after") or {}
    observations = db.scalar(select(func.count(Observation.id)).where(
        Observation.project_id == project_id, Observation.rule_id == rule_id)) or 0
    out = {
        "rule_id": rule_id,
        "state": _state(on, rule.enforcement),
        "profile_state": _profile_state(db, project_id, rule_id),
        "overrides": len(counts["overrides"]),
        "adoption": 1.0 if on else 0.0,
        "observations": int(observations),
        "effect": _effect(after),
    }
    if level is not None:
        out["level"] = level
    return out


def _advertises(data: object, feature: str) -> bool:
    """Does a console config body name `feature`? A list of feature names, a mapping of
    name to bool, under `features` or `capabilities`, or a top-level `true`."""
    if not isinstance(data, dict):
        return False
    if data.get(feature) is True:
        return True
    for field in ("features", "capabilities"):
        val = data.get(field)
        if isinstance(val, (list, tuple)) and feature in val:
            return True
        if isinstance(val, dict) and val.get(feature) is True:
            return True
    return False


def _read_console_config(cloud_url: str) -> dict | None:
    """The console's public `/api/config`, or None when it cannot be read as a 200 JSON object.

    None is the old shape: an older console, an error, a body that is not a JSON object.
    One read per push, so a second gated field does not probe twice.
    """
    try:
        resp = httpx.get(f"{cloud_url.rstrip('/')}/api/config", timeout=_PROBE_TIMEOUT)
        if getattr(resp, "status_code", None) != 200:
            return None
        data = resp.json()
    except Exception:  # noqa: BLE001 — a probe failure means the old shape, never no push
        return None
    return data if isinstance(data, dict) else None


def console_accepts_counts(cloud_url: str) -> bool:
    """Has the console advertised `box_push_counts`?

    Anything short of a 200 that names the feature is False. Sending the new fields to a
    console that refuses unknown fields would lose the whole push, so the default is the
    old shape.
    """
    data = _read_console_config(cloud_url)
    return data is not None and _advertises(data, COUNTS_FEATURE)


def _aware(dt: datetime | None) -> datetime | None:
    if dt is not None and dt.tzinfo is None:
        return dt.replace(tzinfo=timezone.utc)
    return dt


def project_counts(db: Session, project_id: str, *, now: datetime | None = None) -> dict:
    """The project's tracker in numbers: items by status, open claims, active agents.

    Integers only — no ids, titles or names leave the box. An open claim is a live build
    or review lease (an expired one frees the item and is not counted). An active agent is
    one whose presence has not lapsed and that is neither dismissed nor quarantined.
    """
    from app.services import fleet

    now = now or datetime.now(timezone.utc)
    by_status = dict(db.execute(
        select(Item.status, func.count(Item.id))
        .where(Item.project_id == project_id).group_by(Item.status)).all())
    items = {s: int(by_status.get(s, 0) or 0) for s in _ITEM_STATUSES}
    cutoff = now - timedelta(seconds=fleet.DEFAULT_LEASE_SECONDS)
    held = db.execute(select(Item.claimed_by, Item.claimed_at, Item.review_claimed_by,
                             Item.review_claimed_at).where(
        Item.project_id == project_id,
        (Item.claimed_by.is_not(None)) | (Item.review_claimed_by.is_not(None)))).all()
    open_claims = 0
    for build_by, build_at, review_by, review_at in held:
        if build_by and build_at is not None and _aware(build_at) >= cutoff:
            open_claims += 1
        if review_by and review_at is not None and _aware(review_at) >= cutoff:
            open_claims += 1
    agents = db.scalars(select(Agent).where(
        Agent.project_id == project_id, Agent.dismissed_at.is_(None))).all()
    active = sum(1 for a in agents
                 if fleet.presence_state(a, now=now) not in ("offline", "quarantined"))
    return {"items": items, "open_claims": open_claims, "active_agents": active}


def _publishing(project: Project) -> dict:
    return {"specs": bool(project.publish_specs),
            "item_digests": bool(project.publish_item_digests)}


def _named_by_the_box(db: Session) -> dict[str, str]:
    """{name: project id} for every project on this box, less any name two of them share."""
    rows = db.scalars(select(Project).order_by(Project.name, Project.id))
    return _unique_names([((row.name or "").strip(), row.id) for row in rows])


def _unique_names(pairs: list[tuple[str, str]]) -> dict[str, str]:
    seen: dict[str, str] = {}
    shared: set[str] = set()
    for name, project_id in pairs:
        if not name:
            continue
        if name in seen:
            shared.add(name)
        seen[name] = project_id
    if shared:
        logger.warning("box push omitted projects whose names are not unique: %s",
                       ", ".join(sorted(shared)))
    return {name: pid for name, pid in seen.items() if name not in shared}


def build_box_push(db: Session, *, with_counts: bool = False, with_build: bool = False,
                   with_publication: bool = False,
                   with_rule_level: bool = False,
                   linked: dict[str, str] | None = None) -> dict | None:
    """The console's `box_push` record, or None when this box has no projects.

    A project name that is shared by two projects on the box is left out and
    logged. Sending it twice, or sending both, is a 422 for the whole push.

    `with_counts` adds `counts` and `publishing` to each project (GRPH-1675). Only a console
    that advertised `box_push_counts` is sent them.

    `with_publication` adds one deployment `publication` record (GRPH-2262). Only a console
    that advertised `box_push_publication` is sent it.

    `with_rule_level` adds `level` to each rule that has one (GRPH-2910), as the gates apply
    it now (`rules.levels_in_force`). Only a console whose receipt listed `rule_level`.

    `linked` ({console's name: local project id}) limits the push to those projects
    (GRPH-3407). It leaves out the primitive gaps, whose labels are not counts and which the
    console's `counts` does not accept.
    """
    seen = _named_by_the_box(db) if linked is None else linked
    rule_ids = [rid for rid in rule_toggles.LIBRARY if _RULE_ID.match(rid)]
    projects = []
    for name, project_id in seen.items():
        levels = rules_svc.levels_in_force(db, project_id) if with_rule_level else {}
        entry = {
            "project": name,
            "rules": [_rule(db, project_id, rid, levels.get(rid)) for rid in rule_ids],
        }
        if with_counts:
            entry["counts"] = project_counts(db, project_id)
            # GRPH-1780: primitive gaps ride the same opt-in as the other counts, stage and
            # label only. Without it they stay on the box.
            gaps = rule_proposals.gap_counts(db, project_id) if linked is None else []
            if gaps:
                entry["counts"]["primitive_gaps"] = gaps
            entry["publishing"] = _publishing(db.get(Project, project_id))
        projects.append(entry)
    if not projects:
        return None
    out = {"record": "box_push", "projects": projects}
    if with_build:
        out["build"] = _build()
        out["failing"] = _failing(db)
    if with_publication:
        # Per deployment, not per project: the console shows one row for this box.
        from app.services import sync_storage

        out["publication"] = sync_storage.publication_report(db)
    return out


def payload_key(body: dict) -> str:
    raw = json.dumps(body, sort_keys=True, separators=(",", ":")).encode()
    return hashlib.sha256(raw).hexdigest()


def push_box_view(db: Session, *, cloud_url: str, api_key: str) -> dict:
    """POST the org-view push. Never raises for a refusal; a network error does."""
    if db.scalar(select(func.count(Project.id))) == 0:
        return {"pushed": False, "reason": "no projects"}
    if not _box_build_seen:
        _failing(db)  # keep the run's start before the gate opens; nothing is sent
    config = _read_console_config(cloud_url)
    body = build_box_push(
        db,
        with_counts=config is not None and _advertises(config, COUNTS_FEATURE),
        with_build=_box_build_seen,
        with_publication=config is not None and _advertises(config, PUBLICATION_FEATURE),
        with_rule_level=_rule_level_seen,
    )
    if body is None:
        return {"pushed": False, "reason": "no projects"}
    return _post_box_push(db, body, cloud_url=cloud_url, auth={"X-API-Key": api_key})


def _linked_names(db: Session) -> dict[str, str] | None:
    """{console's name: local project id} for the linked projects the token reaches; None when
    the console gave no list. One name the console cannot place refuses the whole push, so a
    project it did not list, or whose console name is not unique, is left out."""
    from app.services import code_sync, link_device

    names = code_sync.console_project_names(db)
    if names is None:
        return None
    ids = list(names.values())
    pairs = [(names[m.cloud_project_id], local)
             for local, m in sorted(link_device.mappings(db).items())
             if m.cloud_project_id in names and ids.count(names[m.cloud_project_id]) == 1
             and db.get(Project, local) is not None]
    return _unique_names(pairs)


def push_linked_view(db: Session, *, base: str, auth: dict) -> dict:
    """The box push of a box signed in with a deployment token (GRPH-3407): its linked
    projects only, under the console's names, so no other project on the box is named.

    It carries rule states and rates, item, claim and agent counts, the publish switches, the
    box's build and whether its sync is failing. Its receipt opens only those fields and the
    scan categories: what else a console lists (`triage_facts`, `detail_sharing`, ...) would
    start other records being sent, so it is not stored from here."""
    global _box_build_seen, _rule_level_seen, _refused_key, _linked_auth
    who = (base, hashlib.sha256(json.dumps(auth, sort_keys=True).encode()).hexdigest())
    if who != _linked_auth:  # another sign-in: what the last console accepts says nothing
        _linked_auth = who
        _box_build_seen = _rule_level_seen = False
        _refused_key = None
    linked = _linked_names(db)
    if linked is None:
        return {"pushed": False, "reason": "the console gave no project list"}
    if not linked:
        return {"pushed": False, "reason": "no linked projects"}
    if not _box_build_seen:
        _failing(db)  # as in `push_box_view`
    config = _read_console_config(base)
    body = build_box_push(
        db, linked=linked,
        with_counts=config is not None and _advertises(config, COUNTS_FEATURE),
        with_build=_box_build_seen, with_rule_level=_rule_level_seen)
    return _post_box_push(db, body, cloud_url=base, auth=auth, linked=True)


def _post_box_push(db: Session, body: dict, *, cloud_url: str, auth: dict,
                   linked: bool = False) -> dict:
    global _refused_key
    key = payload_key(body)
    if key == _refused_key:
        return {"pushed": False, "refused": True, "repeated": True}
    resp = httpx.post(
        f"{cloud_url.rstrip('/')}/api/sync/box-push",
        json=body,
        headers={**auth, "Idempotency-Key": key},
        timeout=_TIMEOUT,
    )
    if resp.status_code == 422:
        try:
            failures = resp.json().get("failures") or []
        except ValueError:
            failures = []
        logger.warning("console refused the box push: %s", failures)
        _refused_key = key
        return {"pushed": False, "refused": True, "failures": failures}
    resp.raise_for_status()
    _refused_key = None
    _read_receipt(resp, db, linked=linked)
    return {"pushed": True, "projects": [p["project"] for p in body["projects"]],
            "idempotency_key": key}


#: GRPH-3440: the receipt names that open the team triage groups. Stored with the link.
TRIAGE_FACTS_CAPABILITY = "triage_facts"
DETAIL_SHARING_CAPABILITY = "detail_sharing"


def _read_receipt(resp: object, db: Session | None = None, *, linked: bool = False) -> None:
    """Note whether the receipt's `capabilities` names `box_build`, `assignable_self`,
    `work_summary`, `work_summary_v2`, `rule_level`, `proposal_item_id` and each
    `scan_<category>`. A `linked` push reads only `box_build`, `rule_level` and the scan
    categories (see `push_linked_view`)."""
    global _box_build_seen, _assignable_self_seen, _work_summary_seen, _work_summary_v2_seen
    global _rule_level_seen, _proposal_item_seen
    try:
        data = resp.json()
    except Exception:  # noqa: BLE001 — a receipt we cannot read grants nothing
        return
    caps = data.get("capabilities") if isinstance(data, dict) else None
    listed = isinstance(caps, (list, tuple))
    _box_build_seen = listed and BUILD_CAPABILITY in caps
    _rule_level_seen = listed and RULE_LEVEL_CAPABILITY in caps
    if db is not None:
        _store_scan_categories(db, frozenset(
            cat for cat, cap in SCAN_CATEGORY_CAPABILITIES.items() if listed and cap in caps))
    if linked:
        return
    _assignable_self_seen = listed and SELF_CAPABILITY in caps
    _work_summary_seen = listed and WORK_SUMMARY_CAPABILITY in caps
    _work_summary_v2_seen = listed and WORK_SUMMARY_V2_CAPABILITY in caps
    _proposal_item_seen = listed and PROPOSAL_ITEM_CAPABILITY in caps
    if db is not None:
        _store_group_capabilities(
            db, triage=listed and TRIAGE_FACTS_CAPABILITY in caps,
            sharing=listed and DETAIL_SHARING_CAPABILITY in caps)


def _store_scan_categories(db: Session, cats: frozenset[str]) -> None:
    """Keep the advertised categories on the link row (GRPH-3407): every process reads it."""
    from app.models import SyncLink

    from app.services import single_row

    # An env link has no row until now. Another process may be linking at this moment, so the
    # insert is the one that loses a race quietly.
    link, created = single_row.get_or_insert(db, SyncLink, {"id": "instance"})
    value = ",".join(sorted(cats))
    if created or link.scan_categories != value:
        link.scan_categories = value
        db.commit()


def _store_group_capabilities(db: Session, *, triage: bool, sharing: bool) -> None:
    """Keep the last receipt's answer for the two triage groups on the link, not in a global.

    Commits when the stored flags change. `push_box_view` calls this through `_read_receipt`
    after the console has already accepted the push, so the commit does not sit inside an
    open write of that push.
    """
    from app.models import SyncLink

    link = db.get(SyncLink, "instance")
    if link is None or (bool(link.triage_facts_seen) == triage
                        and bool(link.detail_sharing_seen) == sharing):
        return
    link.triage_facts_seen = triage
    link.detail_sharing_seen = sharing
    db.commit()


def group_capabilities(db: Session) -> tuple[bool, bool]:
    """(`triage_facts`, `detail_sharing`) as the last receipt left them on the link."""
    from app.models import SyncLink

    link = db.get(SyncLink, "instance")
    if link is None:
        return False, False
    return bool(link.triage_facts_seen), bool(link.detail_sharing_seen)


def assignable_self_seen() -> bool:
    """Has the latest box-push receipt listed `assignable_self`? Until it has, no `self`."""
    return _assignable_self_seen


def scan_categories_seen(db: Session) -> frozenset[str]:
    """The repository-wide scan categories whose `scan_<category>` capability the latest
    box-push receipt listed, read from the link row. Until a receipt lists one, the stack
    report omits it."""
    from app.models import SyncLink

    link = db.get(SyncLink, "instance")  # the identity map answers when it is loaded
    raw = link.scan_categories if link is not None else ""
    return frozenset(c for c in raw.split(",") if c in SCAN_CATEGORY_CAPABILITIES)


#: The running sync makes the box push at most this often.
SYNC_PUSH_SECONDS = 3600
_last_sync_push: datetime | None = None


def _utcnow() -> datetime:
    return datetime.now(timezone.utc)


def push_due(db: Session, now: datetime | None = None) -> dict | None:
    """The box push from the running sync (GRPH-3407), at most once an hour, so a linked box
    learns what its console advertises. A box signed in with a deployment token pushes its
    linked projects only (`push_linked_view`), to the console its stack report goes to; one
    with an API key alone sends the body a manual sync sends. Nothing else rides it. Never
    raises; a refused or failed push is retried an hour on."""
    global _last_sync_push
    from app.services import code_sync

    now = now or _utcnow()
    if _last_sync_push is not None and now < _last_sync_push + timedelta(seconds=SYNC_PUSH_SECONDS):
        return None
    try:
        try:
            base, auth = code_sync._console_auth(db)
        except code_sync.NotLinked:
            auth = {}
        if "Authorization" in auth:
            _last_sync_push = now
            return push_linked_view(db, base=base, auth=auth)
        creds = code_sync.cloud_credentials(db)
        if creds is None:
            return None
        _last_sync_push = now
        return push_box_view(db, cloud_url=creds[0], api_key=creds[1])
    except Exception as e:  # noqa: BLE001 — never stops the stack report
        db.rollback()
        logger.warning("box push from the running sync failed: %s", e)
        return {"pushed": False, "error": f"{type(e).__name__}: {e}"}


def proposal_item_seen() -> bool:
    """Has the latest box-push receipt listed `proposal_item_id`? Until it has, no `item_id`."""
    return _proposal_item_seen


def work_summary_seen() -> bool:
    """Has the latest box-push receipt listed `work_summary`? Until it has, no summary."""
    return _work_summary_seen or _work_summary_v2_seen


def work_summary_v2_seen() -> bool:
    """Has the latest box-push receipt listed `work_summary_v2`? Until it has, no v2 rows."""
    return _work_summary_v2_seen


def push_work_summary(db: Session, *, now: datetime | None = None) -> dict | None:
    """Send each mapped project's weekly work summary (GRPH-P121). None when nothing is sent
    because the box switch is off or the console has advertised neither `work_summary` nor
    `work_summary_v2` (which adds the v2 rows to every v1 one).

    It runs in the sync, after the box push whose receipt it reads, and sends one request at
    a time, each answered before the next is sent: the console takes one week of one project
    per request (`X-Cloud-Project` names it) and the newest request it receives is always
    built from the newest rows, so the body carries no timestamp or sequence. A project's
    first summary covers up to 52 weeks; every later one the current week and the 8 before
    it. A refusal or an error stops that project for this sync and leaves it to the next,
    which recomputes its rows rather than resending these. The deployment credential is the
    only auth the route takes; a box without one sends nothing.

    Two syncs never push at once, whichever API workers handle them: the second waits for
    the first to finish and only then reads the box (GRPH-2365, `_one_summary_push`), so
    "latest push wins" on the console is enough.
    """
    from app.config import settings

    if not settings.work_summary_push:
        return None
    if not (_work_summary_seen or _work_summary_v2_seen):
        return None
    with _one_summary_push(db):
        return _push_work_summary_locked(db, now=now)


@contextmanager
def _one_summary_push(db: Session) -> Iterator[None]:
    """Hold this box's one work-summary push slot for the length of the block (GRPH-2365).

    The thread lock queues the sync requests of one worker process. On Postgres the box runs
    several workers (`WEB_CONCURRENCY`) and any of them may take a sync, so a session-level
    advisory lock queues them all. It is held on its own connection, not the caller's, so
    the commits and rollbacks of the push never touch it, and it is session-level so that
    no transaction stays open while the console answers. Postgres frees it when that
    connection ends, so a worker killed mid-push never blocks the next sync. SQLite is
    always one process (`serve.effective_workers`): the thread lock is the whole guarantee.
    """
    with _summary_lock:
        bind = db.get_bind()
        if bind.dialect.name != "postgresql":
            yield
            return
        with bind.engine.connect() as conn:
            conn.execute(text("SELECT pg_advisory_lock(:k)"), {"k": _SUMMARY_PUSH_KEY})
            conn.commit()
            try:
                yield
            finally:
                try:
                    conn.execute(text("SELECT pg_advisory_unlock(:k)"),
                                 {"k": _SUMMARY_PUSH_KEY})
                    conn.commit()
                except Exception:  # noqa: BLE001 — the push is over; only the unlock failed
                    # Returned to the pool, this session would keep the lock and block
                    # every later push. Closing it is what makes Postgres let go.
                    logger.exception(
                        "work summary push lock was not released; closing its connection")
                    conn.invalidate()


def _push_work_summary_locked(db: Session, *, now: datetime | None) -> dict:
    # Every row below is read after `_one_summary_push` is held: a push that waited sends
    # what the box holds now, never what it held when it started waiting.
    from app.services import code_sync, link_device, work_summary

    try:
        base, auth = code_sync._console_auth(db)
    except code_sync.NotLinked:
        return {"sent": [], "skipped": "no deployment credential"}
    now = now or datetime.now(timezone.utc)
    url = f"{base.rstrip('/')}/api/sync/work-summary"
    out: dict = {"sent": [], "errors": []}
    for row in sorted(link_device.mappings(db).values(), key=lambda m: m.local_project_id):
        if not row.cloud_project_id:
            continue
        project_id = row.local_project_id
        weeks = (work_summary.RECENT_WEEKS if project_id in _summary_backfilled
                 else work_summary.FIRST_WEEKS)
        headers = {**auth, "X-Cloud-Project": row.cloud_project_id}
        sent = 0
        try:
            for body in work_summary.weekly_bodies(
                    db, project_id, now=now, weeks=weeks, v2=_work_summary_v2_seen):
                resp = httpx.post(url, json=body, headers=headers, timeout=_TIMEOUT)
                if resp.status_code == 422:
                    try:
                        detail = resp.json()
                    except ValueError:
                        detail = None
                    logger.warning("console refused the work summary for %s week %s: %s",
                                   project_id, body["week"], detail)
                    raise RuntimeError(f"refused week {body['week']}: {detail}")
                resp.raise_for_status()
                sent += 1
        except Exception as e:  # noqa: BLE001 — the next sync recomputes and sends again
            db.rollback()
            out["errors"].append({"project_id": project_id, "error": f"{type(e).__name__}: {e}"})
            continue
        _summary_backfilled.add(project_id)
        out["sent"].append({"project_id": project_id, "weeks": sent})
    return out


def publish_enabled(db: Session, project_id: str, flag: str) -> bool:
    """May this box publish `flag` ("specs" | "item_digests" | "stack_health") for this
    project? (GRPH-1674, GRPH-P155 S2)

    False on an unlinked box whatever the flags say, and False when the project opted out.
    Every spec, digest or stack report publish path asks this before it makes a call.
    """
    from app.services import code_sync, projects as projects_svc

    if code_sync.link_status(db)["linked"] is not True:
        return False
    project = db.get(Project, project_id)
    if project is None:
        return False
    return bool(getattr(project, projects_svc.PUBLISH_FLAGS[flag]))
