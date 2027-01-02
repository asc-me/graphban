"""Alerts: the inbox rows behind the bell (GRPH-1527, P75 D4).

Writes never commit: `waits.hand_to_person` writes the rows and stamps `needs_person_at` in
ONE transaction, so a failed write leaves the wait unhanded and the next sweep retries it.
"""
# area: accounts
from __future__ import annotations

import uuid
from contextlib import contextmanager
from datetime import timedelta
from types import SimpleNamespace

from sqlalchemy import and_, or_, select
from sqlalchemy.orm import Session, defer

from app import tagging
from app.models import Alert, Item, Link, OrgMembership, Prd, Project, Run, WatcherReport, utcnow
from app.security.authz import readable_project_ids
from app.services import runs as runs_svc

KIND = "response_needed"
#: Drain notice outcomes (GRPH-1913, P99) -> the alert kind each writes.
#: `reach_refused` (GRPH-2727): the drain's only remaining build items are reach-refused. It
#: is finished for the watcher — a planner's acknowledgement or a person, not a retry, clears
#: it — so the next queued PRD may start. The refused items stay listed in the notice.
DRAIN_KINDS = {"drained": "drain_drained", "stalled": "drain_stalled",
               "waiting": "drain_waiting", "reach_refused": "drain_reach_refused"}
DRAIN_OUTCOMES = (*DRAIN_KINDS, "working")
#: The alert kind -> the outcome it records, for reading a PRD's last drain outcome back.
DRAIN_OUTCOME_BY_KIND = {kind: outcome for outcome, kind in DRAIN_KINDS.items()}
#: Web Push for a drain fires on a change of outcome kind, else at most this often per PRD.
DRAIN_PUSH_GAP = timedelta(minutes=30)


def write_for_wait(db: Session, wait: Item, user_ids: list[str], *, body: str = "") -> list[Alert]:
    """One alert per recipient for this wait. Adds to the session; the caller commits."""
    rows = []
    for uid in dict.fromkeys(user_ids):
        row = Alert(id="al_" + uuid.uuid4().hex[:12], user_id=uid, project_id=wait.project_id,
                    kind=KIND, item_id=wait.id,
                    title=(wait.decision or {}).get("question") or wait.title, body=body)
        db.add(row)
        rows.append(row)
    db.flush()
    return rows


def clear_for_item(db: Session, item_id: str) -> int:
    """Set `cleared_at` on every live alert for this wait. Caller commits."""
    now = utcnow()
    n = 0
    for row in db.scalars(select(Alert).where(Alert.item_id == item_id, Alert.cleared_at.is_(None))):
        row.cleared_at = now
        n += 1
    return n


def _aware(dt):
    from datetime import timezone

    return dt if dt is None or dt.tzinfo is not None else dt.replace(tzinfo=timezone.utc)


def _drain_text(prd_key: str, outcome: str, open_items: list[dict],
                drain: str = "") -> tuple[str, str]:
    if outcome == "drained":
        if drain:
            # GRPH-2399. One scope of a multi-scope drain: it left, the drain did not stop.
            return (f"{prd_key} drained",
                    f"{prd_key} finished in drain '{drain}': nothing is left to build, so it "
                    "left the drain. The drain keeps running for its other scopes.")
        return f"{prd_key} drained", f"The drain for {prd_key} finished: nothing is left to build."
    lines = [f"{o['item']}: {o['reason']}" if o.get("reason") else str(o["item"]) for o in open_items]
    if drain:
        lines.insert(0, f"In drain '{drain}':")
    if outcome == "waiting":
        return f"{prd_key} waiting on a model limit", "\n".join(lines)
    if outcome == "reach_refused":
        # GRPH-2727. Finished for the watcher, not drained: the items below are refused for
        # reach and no retry moves them. The two ways forward are named, so the notice is an
        # act someone can take, not a stall to wait out.
        lines.append(
            "Only reach-refused items remain; the drain will not retry them. Two ways "
            "forward: a planner records an acknowledgement on the item (update_item with "
            "ack_reach and a reason), or a person sets the item's reach to deploy in the UI "
            "and does the work themselves.")
        return f"{prd_key} waits on a reach acknowledgement", "\n".join(lines)
    return f"{prd_key} stalled", "\n".join(lines)


def _reach_notice_is_stale(db: Session, prd: Prd, open_items: list[dict]) -> bool:
    """Whether a named item is no longer refused for reach (GRPH-2727).

    A drain keeps its refusals for the whole run. One that outlives an acknowledgement or a
    description edit would re-post the notice that write cleared, and the watcher starts no
    drain while it stands, so nothing would ever clear it again.
    """
    from app.services import delegation as delegation_svc
    from app.services import keys

    for o in open_items:
        ref = str(o.get("item") or "")
        item = db.get(Item, keys.resolve_item(db, ref) or ref) if ref else None
        if item is not None and item.prd_id == prd.id \
                and not delegation_svc.reach_refused_now(item):
            return True
    return False


def post_drain_notice(db: Session, project_id: str, prd: Prd, outcome: str,
                      open_items: list[dict] | None = None, *, drain: str = "",
                      held: list[dict] | None = None) -> dict:
    """Turn a drain notice into the PRD's live alert (GRPH-1913, P99 D6/D7). Commits.

    `drain` (GRPH-2399) names the multi-scope drain the PRD is a scope of: its `drained`
    notice says the PRD left that drain and the drain runs on, and a stall says which drain.

    `held` (GRPH-2935) replaces the drain's held set, whatever the outcome; None is a notice
    with no held field, kept as "not reported" (`services/hold_reasons.py`).

    One live alert per (PRD, recipient). `working` clears it. The same outcome with the same
    text changes nothing; the same outcome with new text updates the row in place; a changed
    outcome replaces the row. Returns `{"alerts": [ids], "push": [ids to push]}` — the caller
    pushes AFTER this commit, best-effort.
    """
    from app.services import hold_reasons as hold_svc
    from app.services.question_recipients import question_recipients

    if outcome == "reach_refused" and _reach_notice_is_stale(db, prd, open_items or []):
        outcome = "working"
    now = utcnow()
    hold_svc.record(db, prd.project_id, prd_id=prd.id, drain=drain, held=held)
    live = list(db.scalars(select(Alert).where(
        Alert.prd_id == prd.id, Alert.kind.in_(tuple(DRAIN_KINDS.values())),
        Alert.cleared_at.is_(None)).order_by(Alert.created_at, Alert.id)))
    if outcome == "working":
        for row in live:
            row.cleared_at = now
        db.commit()
        return {"alerts": [], "cleared": len(live), "push": [], "changed": bool(live)}
    kind = DRAIN_KINDS[outcome]
    project = db.get(Project, prd.project_id)
    title, body = _drain_text(tagging.render(project.tag, "prd", prd.number), outcome,
                              open_items or [], drain)
    users = list(dict.fromkeys(question_recipients(
        db, SimpleNamespace(project_id=prd.project_id, prd_id=prd.id))["users"]))
    by_user: dict[str, list[Alert]] = {}
    for row in live:
        by_user.setdefault(row.user_id, []).append(row)
    ids, push = [], []
    changed = False
    for row in live:  # no longer a recipient, or a duplicate beyond the one live row
        if row.user_id not in users or by_user[row.user_id][0] is not row:
            row.cleared_at = now
    for uid in users:
        row = by_user.get(uid, [None])[0]
        if row is not None and row.kind == kind:
            ids.append(row.id)
            if row.title == title and row.body == body:
                continue  # identical to the last notice: nothing changes
            row.title, row.body = title, body
            changed = True
            last = _aware(row.pushed_at)
            if last is None or now - last >= DRAIN_PUSH_GAP:
                row.pushed_at = now
                push.append(row.id)
            continue
        if row is not None:
            row.cleared_at = now  # stalled <-> drained replaces the row
        new = Alert(id="al_" + uuid.uuid4().hex[:12], user_id=uid, project_id=prd.project_id,
                    kind=kind, item_id="", prd_id=prd.id, title=title, body=body, pushed_at=now)
        db.add(new)
        changed = True
        ids.append(new.id)
        push.append(new.id)
    runs_svc.close_from_alert(db, project_id=prd.project_id, prd_id=prd.id, outcome=outcome,
                              text=body)  # GRPH-2214: only terminal outcomes close the run
    db.commit()
    return {"alerts": ids, "push": push, "changed": changed}


def clear_reach_refused_notice(db: Session, prd_id: str) -> int:
    """Clear the PRD's live `reach_refused` drain notice (GRPH-2727). Caller commits.

    The notice says the drain's remaining work is only reach-refused items, and the watcher
    starts no drain while it stands. An acknowledgement recorded on an item, a description
    edit, or an item leaving the open build set can make that statement false, and no drain
    is left to re-post it — so the server clears it here and the next run re-establishes the
    truth. If another item is still reach-refused, that run re-posts the notice; clearing
    here only costs that run. Returns the number of alerts cleared.
    """
    now = utcnow()
    n = 0
    for row in db.scalars(select(Alert).where(
            Alert.prd_id == prd_id, Alert.kind == DRAIN_KINDS["reach_refused"],
            Alert.cleared_at.is_(None))):
        row.cleared_at = now
        n += 1
    return n


def _only_reach_refused_work_remains(db: Session, prd_id: str) -> bool:
    """Whether the PRD's open build work is, as it stands now, only reach-refused items.

    The fleet's `drain_outcome.only_reach_refused`, asked of the server's rows: a build item
    is not done and not a walk or planner-only item, and one parked on a person's typed wait
    is not part of the remainder. Empty is not this state: a PRD with nothing left is not
    waiting on an acknowledgement.
    """
    from app.services import delegation as delegation_svc
    from app.services import waits as waits_svc

    parked = {f"wait:{kind}" for kind in waits_svc.WAIT_KINDS if kind != "merge"}
    remaining = False
    for item in db.scalars(select(Item).where(Item.prd_id == prd_id, Item.status != "done")):
        tags = {str(t) for t in item.tags or ()}
        if tags & NOT_BUILD_TAGS or tags & parked:
            continue
        if not delegation_svc.reach_refused_now(item):
            return False
        remaining = True
    return remaining


def prd_drain_outcome(db: Session, prd_id: str) -> str | None:
    """The outcome of the PRD's live drain notice, or None when none stands (GRPH-2727).

    The watcher reads this on `get_prd` to tell a PRD whose only remaining work is
    reach-refused (finished for the watcher) from one a drain should still start for.
    None is a real answer — the server looked and no live notice stands — not "unknown".

    `reach_refused` is reported only while it is still true. The notice is posted once, by
    a drain that then exits, and the watcher starts no drain while it reads this outcome —
    so an item filed into the PRD, moved into it, reopened, or decomposed into it afterwards
    would never be built. The outcome is therefore read against the PRD's items as they
    stand, which covers every write path without each one having to clear the notice. The
    alert row itself stays until the drain this starts posts its own notice.
    """
    row = db.scalars(select(Alert).where(
        Alert.prd_id == prd_id, Alert.kind.in_(tuple(DRAIN_KINDS.values())),
        Alert.cleared_at.is_(None)).order_by(Alert.created_at.desc(), Alert.id.desc())).first()
    if row is None:
        return None
    outcome = DRAIN_OUTCOME_BY_KIND.get(row.kind)
    if outcome == "reach_refused" and not _only_reach_refused_work_remains(db, prd_id):
        return None
    return outcome


#: A stuck drain's Response Needed (GRPH-2286, P115 D1). `item_id` carries the drain and
#: stuck reason (`fleet.unstick_wave`), the pair the watcher posts once per; `prd_id` is the
#: drain's PRD when it has one.
STUCK_KIND = "drain_stuck"
#: An owned key's 7-day idle notice (GRPH-P137). Same string as `security/apikey.IDLE_NOTICE_KIND`.
KEY_IDLE_KIND = "key_idle_notice"


def _live_stuck(db: Session, project_id: str, key: str) -> list[Alert]:
    return list(db.scalars(select(Alert).where(
        Alert.project_id == project_id, Alert.kind == STUCK_KIND, Alert.item_id == key,
        Alert.cleared_at.is_(None)).order_by(Alert.created_at, Alert.id)))


def stuck_alert_open(db: Session, project_id: str, key: str) -> bool:
    """Whether a live Response Needed stands for this drain and stuck reason."""
    return bool(_live_stuck(db, project_id, key))


def post_stuck_alert(db: Session, project_id: str, key: str, *, title: str, body: str,
                     prd_id: str | None = None) -> dict:
    """Post Response Needed for one stuck drain and reason, once. Commits.

    A live alert for the same pair means nothing is written: the watcher posts on every cycle
    the reason holds, and the person sees one row, not one per cycle. Returns
    `{"posted": bool, "alerts": [ids], "push": [ids to push]}`; the caller pushes after.
    """
    from app.services.question_recipients import question_recipients

    live = _live_stuck(db, project_id, key)
    if live:
        return {"posted": False, "alerts": [r.id for r in live], "push": []}
    users = question_recipients(db, SimpleNamespace(project_id=project_id, prd_id=prd_id))["users"]
    now = utcnow()
    ids = []
    for uid in dict.fromkeys(users):
        row = Alert(id="al_" + uuid.uuid4().hex[:12], user_id=uid, project_id=project_id,
                    kind=STUCK_KIND, item_id=key, prd_id=prd_id or None, title=title,
                    body=body, pushed_at=now)
        db.add(row)
        ids.append(row.id)
    db.commit()
    return {"posted": bool(ids), "alerts": ids, "push": list(ids)}


#: One notice per drain and missing capability (GRPH-2599). Not a stall: a stall
#: is one live alert per PRD, and this names a capability the record is waiting on.
CAPABILITY_KIND = "drain_capability"


def capability_alert_key(drain: str, capability: str) -> str:
    return f"capability:{drain}:{capability}"


def _capability_text(drain: str, capability: str, open_items: list[str]) -> tuple[str, str]:
    title = f"drain {drain} waits on {capability}"
    body = (f"No host of drain {drain} declares {capability}. "
            f"Waiting: {', '.join(open_items)}. "
            f"Items stay where they are until a host that declares {capability} "
            f"serves this record.")
    return title, body


def post_capability_notice(db: Session, project_id: str, *, drain: str, capability: str,
                           open_items: list[str], prd_id: str | None = None) -> dict:
    """One drain notice naming a missing capability and the items waiting on it.

    Empty `open_items` clears it. A second post of the same text writes nothing.
    A changed list updates the live row. No item status is written here.
    Commits. Returns posted, cleared, alerts and the sentence.
    """
    from app.services.question_recipients import question_recipients

    key = capability_alert_key(drain, capability)
    names = []
    for item in open_items:
        text = str(item or "").strip()
        if text and text not in names:
            names.append(text)
    live = list(db.scalars(select(Alert).where(
        Alert.project_id == project_id, Alert.kind == CAPABILITY_KIND, Alert.item_id == key,
        Alert.cleared_at.is_(None)).order_by(Alert.created_at, Alert.id)))
    now = utcnow()
    if not names:
        for row in live:
            row.cleared_at = now
        if live:
            db.commit()
        return {"posted": False, "cleared": len(live), "alerts": [], "text": ""}
    title, body = _capability_text(drain, capability, names)
    if live and all(row.title == title and row.body == body for row in live):
        return {"posted": False, "cleared": 0, "alerts": [r.id for r in live], "text": body}
    users = question_recipients(
        db, SimpleNamespace(project_id=project_id, prd_id=prd_id))["users"]
    by_user = {row.user_id: row for row in live}
    ids = []
    for row in live:
        if row.user_id not in users:
            row.cleared_at = now
    for uid in dict.fromkeys(users):
        row = by_user.get(uid)
        if row is not None and row.cleared_at is None:
            row.title, row.body = title, body
            ids.append(row.id)
            continue
        row = Alert(id="al_" + uuid.uuid4().hex[:12], user_id=uid, project_id=project_id,
                    kind=CAPABILITY_KIND, item_id=key, prd_id=prd_id or None, title=title,
                    body=body, pushed_at=now)
        db.add(row)
        ids.append(row.id)
    db.commit()
    return {"posted": bool(ids), "cleared": 0, "alerts": ids, "text": body}


#: One notice per drain held by a GitHub rate limit (GRPH-2633, P134 "Seeing the GitHub
#: budget"). Not a stall: the build continues; only GitHub calls wait for the reset. The
#: notice is raised the first time a run is held and clears when the reset passes.
RATE_LIMIT_KIND = "drain_rate_limited"


def rate_limit_alert_key(drain: str) -> str:
    return f"ratelimit:{drain}"


def post_rate_limit_notice(db: Session, project_id: str, *, drain: str, text: str,
                           prd_id: str | None = None) -> dict:
    """One drain notice naming the GitHub rate-limit wait, once per run. Commits.

    `text` is the sentence the drain composes from its active holds (identity, limit,
    reset). Empty `text` clears the notice — the reset passed. A second post of the same
    text writes nothing; a changed text updates the live row. No item status is written.
    Returns posted, cleared, alerts and the sentence.
    """
    from app.services.question_recipients import question_recipients

    key = rate_limit_alert_key(drain)
    body = " ".join(str(text or "").split())
    live = list(db.scalars(select(Alert).where(
        Alert.project_id == project_id, Alert.kind == RATE_LIMIT_KIND, Alert.item_id == key,
        Alert.cleared_at.is_(None)).order_by(Alert.created_at, Alert.id)))
    now = utcnow()
    if not body:
        for row in live:
            row.cleared_at = now
        if live:
            db.commit()
        return {"posted": False, "cleared": len(live), "alerts": [], "text": ""}
    title = f"drain {drain} waits on GitHub's rate limit"
    if live and all(row.title == title and row.body == body for row in live):
        return {"posted": False, "cleared": 0, "alerts": [r.id for r in live], "text": body}
    users = question_recipients(
        db, SimpleNamespace(project_id=project_id, prd_id=prd_id))["users"]
    by_user = {row.user_id: row for row in live}
    ids = []
    for row in live:
        if row.user_id not in users:
            row.cleared_at = now
    for uid in dict.fromkeys(users):
        row = by_user.get(uid)
        if row is not None and row.cleared_at is None:
            row.title, row.body = title, body
            ids.append(row.id)
            continue
        row = Alert(id="al_" + uuid.uuid4().hex[:12], user_id=uid, project_id=project_id,
                    kind=RATE_LIMIT_KIND, item_id=key, prd_id=prd_id or None, title=title,
                    body=body, pushed_at=now)
        db.add(row)
        ids.append(row.id)
    db.commit()
    return {"posted": bool(ids), "cleared": 0, "alerts": ids, "text": body}


def clear_stuck_alert(db: Session, project_id: str, key: str) -> int:
    """Clear the live alert for this drain and reason: the reason is gone. Commits."""
    live = _live_stuck(db, project_id, key)
    now = utcnow()
    for row in live:
        row.cleared_at = now
    if live:
        db.commit()
    return len(live)


def _drain_and_reason(key: str) -> tuple[str, str]:
    """(drain, reason) from a stuck alert's `item_id` (`fleet.unstick_wave`:
    `unstick:<drain>:<reason>`). Reasons are the watcher's fixed words, none with a colon, so
    the drain is everything before the last one."""
    from app.services.fleet import UNSTICK_WAVE_PREFIX

    rest = key[len(UNSTICK_WAVE_PREFIX):] if key.startswith(UNSTICK_WAVE_PREFIX) else key
    drain, _, reason = rest.rpartition(":")
    return (drain, reason) if drain else (rest, "")


def stalled_drains(db: Session, project_id: str) -> list[dict]:
    """The project's stalled drains (GRPH-2342): one row per drain with an open stuck notice.

    A notice is written once per person, so rows are grouped by drain; a drain stuck for two
    reasons is still one drain. Home's count is this list's length, so the two cannot differ.
    Each row: `drain`, `reasons` (sorted), `prd_id` (or None), `since` (the oldest open notice).
    """
    out: dict[str, dict] = {}
    for row in db.scalars(select(Alert).where(
            Alert.project_id == project_id, Alert.kind == STUCK_KIND,
            Alert.cleared_at.is_(None)).order_by(Alert.created_at, Alert.id)):
        drain, reason = _drain_and_reason(row.item_id)
        entry = out.setdefault(drain, {"drain": drain, "reasons": [], "prd_id": row.prd_id,
                                       "since": _aware(row.created_at).isoformat()
                                       if row.created_at else None})
        if reason and reason not in entry["reasons"]:
            entry["reasons"].append(reason)
        entry["prd_id"] = entry["prd_id"] or row.prd_id
    for entry in out.values():
        entry["reasons"].sort()
    return [out[d] for d in sorted(out)]


#: The event whose watcher posts the stuck notices Home counts (gbfleet `watcher.STUCK`).
STUCK_WATCHER_EVENT = "stuck"


def record_watcher_report(db: Session, project_id: str, watcher: str, event: str,
                          every: int) -> WatcherReport:
    """Stamp one watcher cycle (GRPH-2342): the latest report per project and tag. Commits."""
    row = db.get(WatcherReport, (project_id, watcher))
    now = utcnow()
    if row is None:
        row = WatcherReport(project_id=project_id, watcher=watcher)
        db.add(row)
    row.event, row.every_seconds, row.reported_at = event, every, now
    db.commit()
    return row


def stuck_watcher(db: Session, project_id: str, *, now=None) -> dict:
    """Is the stuck watcher reporting? (GRPH-2342)

    Reporting means a watcher on the `stuck` event reported within its own interval plus the
    restart margin service drains get (`fleet.DRAIN_RESTART_MARGIN_SECONDS`). No report at all
    is not reporting: nothing is watching, so no stuck notice would be posted either.
    `{"reporting": bool, "reported_at": iso | None, "every": int | None}`, newest report first.
    """
    from app.services.fleet import DRAIN_RESTART_MARGIN_SECONDS

    now = now or utcnow()
    rows = list(db.scalars(select(WatcherReport).where(
        WatcherReport.project_id == project_id,
        WatcherReport.event == STUCK_WATCHER_EVENT).order_by(WatcherReport.reported_at.desc())))
    for row in rows:
        at = _aware(row.reported_at)
        if at is not None and now - at <= timedelta(
                seconds=row.every_seconds + DRAIN_RESTART_MARGIN_SECONDS):
            return {"reporting": True, "reported_at": at.isoformat(), "every": row.every_seconds}
    if rows:
        at = _aware(rows[0].reported_at)
        return {"reporting": False, "reported_at": at.isoformat() if at else None,
                "every": rows[0].every_seconds}
    return {"reporting": False, "reported_at": None, "every": None}


#: A standing watcher's spend-cap notice (GRPH-2289, P115 D2). A notice, not a Response Needed:
#: reaching the cap is the limit working. `item_id` carries `watcher:<key id>:<wave tag>:<condition>`
#: so the watcher can read its own latest notice back; `prd_id` is NULL.
CAP_KIND = "watcher_cap"


def _cap_scope(key_id: str, watcher: str) -> str:
    return f"watcher:{key_id}:{watcher}:"


def post_cap_notice(db: Session, project_id: str, key_id: str, watcher: str, condition: str, *,
                    title: str, body: str) -> dict:
    """Post one watcher cap notice to everyone on the project. Commits.

    Always writes: the watcher decides when a notice is due (`latest_cap_notice`), so a second
    post is a second stretch over the cap. The watcher's earlier live cap notice is cleared,
    leaving one live row per person. Returns `{"alerts": [ids], "push": [ids to push]}`.
    """
    from app.services.question_recipients import question_recipients

    scope = _cap_scope(key_id, watcher)
    now = utcnow()
    for row in db.scalars(select(Alert).where(
            Alert.project_id == project_id, Alert.kind == CAP_KIND, Alert.cleared_at.is_(None))):
        if row.item_id.startswith(scope):
            row.cleared_at = now
    users = question_recipients(db, SimpleNamespace(project_id=project_id, prd_id=None))["users"]
    ids = []
    for uid in dict.fromkeys(users):
        row = Alert(id="al_" + uuid.uuid4().hex[:12], user_id=uid, project_id=project_id,
                    kind=CAP_KIND, item_id=scope + condition, prd_id=None, title=title,
                    body=body, created_at=now, pushed_at=now)
        db.add(row)
        ids.append(row.id)
    db.commit()
    return {"alerts": ids, "push": list(ids)}


#: A standing watcher's refused start (GRPH-2290, P115 D2). `item_id` carries
#: `watcher:<key id>:<wave tag>:refused:<prd or *>`; `prd_id` is NULL because the refused PRD
#: may not resolve in this project at all.
REFUSED_KIND = "watcher_refused"

#: Watcher-scoped notices: no wait, no PRD row, rendered and pushed alike. `watcher_notice` is
#: the start/idle/stuck notice (GRPH-2292, `WATCHER_KIND` below).
WATCHER_KINDS = frozenset({CAP_KIND, REFUSED_KIND, "watcher_notice"})


def post_refused_notice(db: Session, project_id: str, key_id: str, watcher: str, prd: str, *,
                        title: str, body: str) -> dict:
    """Post one watcher refusal to everyone on the project, once per refusal. Commits.

    The watcher keeps no memory and posts every cycle the server refuses it; this keeps one live
    row per person for the watcher and PRD. An unchanged live refusal writes nothing
    (`changed: false`); a different one replaces it. Returns `{"alerts", "push", "changed"}`.
    """
    from app.services.question_recipients import question_recipients

    scope = _cap_scope(key_id, watcher) + "refused:" + (prd or "*")
    live = list(db.scalars(select(Alert).where(
        Alert.project_id == project_id, Alert.kind == REFUSED_KIND, Alert.item_id == scope,
        Alert.cleared_at.is_(None))))
    if live and all(r.body == body for r in live):
        return {"alerts": [], "push": [], "changed": False}
    now = utcnow()
    for row in live:
        row.cleared_at = now
    users = question_recipients(db, SimpleNamespace(project_id=project_id, prd_id=None))["users"]
    ids = []
    for uid in dict.fromkeys(users):
        row = Alert(id="al_" + uuid.uuid4().hex[:12], user_id=uid, project_id=project_id,
                    kind=REFUSED_KIND, item_id=scope, prd_id=None, title=title,
                    body=body, created_at=now, pushed_at=now)
        db.add(row)
        ids.append(row.id)
    db.commit()
    return {"alerts": ids, "push": list(ids), "changed": True}


def latest_cap_notice(db: Session, project_ids, key_id: str, watcher: str) -> dict | None:
    """The watcher's most recent cap notice, cleared or read or not: `{"condition", "posted_at"}`,
    or None when it has never posted one. The server is the watcher's memory of what it said."""
    scope = _cap_scope(key_id, watcher)
    for row in db.scalars(select(Alert).where(
            Alert.project_id.in_(list(project_ids)), Alert.kind == CAP_KIND)
            .order_by(Alert.created_at.desc(), Alert.id.desc())):
        if row.item_id.startswith(scope):
            return {"condition": row.item_id[len(scope):], "posted_at": _aware(row.created_at)}
    return None


#: A standing watcher's visibility notice (GRPH-2292, P115 D3): one when it starts work and one
#: when that work ends idle or stuck. Unlike the cap notice, nothing reads these back: each
#: post is one notice. `item_id` carries `watcher:<key id>:<wave tag>:<event>:<subject>`.
WATCHER_KIND = "watcher_notice"
WATCHER_EVENTS = ("started", "idle", "stuck")
#: A person's pause of a watcher (GRPH-2292). A live row is a paused watcher; resuming clears
#: it. Never listed in the bell: it is state, not a notice.
PAUSE_KIND = "watcher_pause"


def post_watcher_notice(db: Session, project_id: str, key_id: str, watcher: str, event: str,
                        subject: str, *, title: str, body: str) -> dict:
    """Post one watcher start/idle/stuck notice to everyone on the project. Commits."""
    from app.services.question_recipients import question_recipients

    now = utcnow()
    users = question_recipients(db, SimpleNamespace(project_id=project_id, prd_id=None))["users"]
    ids = []
    for uid in dict.fromkeys(users):
        row = Alert(id="al_" + uuid.uuid4().hex[:12], user_id=uid, project_id=project_id,
                    kind=WATCHER_KIND, item_id=f"watcher:{key_id}:{watcher}:{event}:{subject}",
                    prd_id=None, title=title, body=body, created_at=now, pushed_at=now)
        db.add(row)
        ids.append(row.id)
    db.commit()
    return {"alerts": ids, "push": list(ids)}


def _pause_item(watcher: str) -> str:
    return f"watcher-pause:{watcher}"


def set_watcher_pause(db: Session, project_id: str, user_id: str, watcher: str,
                      paused: bool) -> bool:
    """Pause or resume a watcher (by wave tag) in a project. Idempotent. Commits."""
    item = _pause_item(watcher)
    live = list(db.scalars(select(Alert).where(
        Alert.project_id == project_id, Alert.kind == PAUSE_KIND, Alert.item_id == item,
        Alert.cleared_at.is_(None))))
    if paused and not live:
        now = utcnow()
        db.add(Alert(id="al_" + uuid.uuid4().hex[:12], user_id=user_id, project_id=project_id,
                     kind=PAUSE_KIND, item_id=item, prd_id=None, title=f"watcher {watcher} paused",
                     body="", created_at=now, read_at=now))
    elif not paused:
        now = utcnow()
        for row in live:
            row.cleared_at = now
    db.commit()
    return paused


def paused_watchers(db: Session, project_ids) -> list[str]:
    """The watcher tags with a live pause in any of these projects."""
    prefix = _pause_item("")
    return sorted({r.item_id[len(prefix):] for r in db.scalars(select(Alert).where(
        Alert.project_id.in_(list(project_ids)), Alert.kind == PAUSE_KIND,
        Alert.cleared_at.is_(None)))})


def _watcher_tag(item_id: str) -> str | None:
    """The wave tag in a watcher notice's `watcher:<key id>:<wave tag>:...` item id."""
    parts = (item_id or "").split(":", 3)
    if len(parts) < 3 or parts[0] != "watcher" or not parts[2]:
        return None
    return parts[2]


def project_watchers(db: Session, project_id: str) -> list[dict]:
    """The watchers a project has heard from or paused, by wave tag (GRPH-2307).

    Each row: `watcher`, `paused`, and its latest notice (`last_kind`, `last_title`, `last_at`;
    None for a tag known only by its pause). A notice is written once per person, so the newest
    row per tag stands for all of them. Sorted by tag."""
    out: dict[str, dict] = {}
    for row in db.scalars(select(Alert).where(
            Alert.project_id == project_id, Alert.kind.in_(WATCHER_KINDS))
            .order_by(Alert.created_at.desc(), Alert.id.desc())):
        tag = _watcher_tag(row.item_id)
        if tag is None or tag in out:
            continue
        out[tag] = {"watcher": tag, "paused": False, "last_kind": row.kind,
                    "last_title": row.title,
                    "last_at": _aware(row.created_at).isoformat() if row.created_at else None}
    for tag in paused_watchers(db, [project_id]):
        out.setdefault(tag, {"watcher": tag, "paused": False, "last_kind": None,
                             "last_title": None, "last_at": None})["paused"] = True
    return [out[t] for t in sorted(out)]


#: Tags that make an item never a build item — fleet's `drain_outcome._build_open` rule.
NOT_BUILD_TAGS = frozenset({"walk", "planner-only"})


def clear_settled_stall(db: Session, prd_id: str | None) -> int:
    """Clear a PRD's live `drain_stalled` alert once it has no open build item (GRPH-1972).

    A stall a person resolves after its drain has stopped has nobody left to post `working`
    or `drained`, so the server clears it when the last open build item leaves the PRD. Not
    turned into `drained`: that stays the drain's notice to send. While another open build
    item remains the alert is left alone, so the drain's next notice keeps owning it.
    Commits when it clears anything. Returns the number of alerts cleared.
    """
    if not prd_id:
        return 0
    live = list(db.scalars(select(Alert).where(
        Alert.prd_id == prd_id, Alert.kind == DRAIN_KINDS["stalled"],
        Alert.cleared_at.is_(None))))
    if not live:
        return 0
    for item in db.scalars(select(Item).where(Item.prd_id == prd_id, Item.status != "done")):
        if not (set(item.tags or ()) & NOT_BUILD_TAGS):
            return 0  # still open build work: the drain's next notice owns the alert
    now = utcnow()
    for row in live:
        row.cleared_at = now
    db.commit()
    return len(live)


#: An alert renders an item's key, title, PRD and holder, never its text (GRPH-3063): the
#: bodies and evidence stay unread, and are fetched if something reads them after all.
_LIGHT = (defer(Item.evidence), defer(Item.description), defer(Item.bounce_reason))


def unfinished_dependants(db: Session, wait_ids: list[str]) -> dict[str, list[Item]]:
    """The tickets each wait still holds up, once per ticket in link order.

    The bell uses the first link for the asker. Triage sorts the same tickets by key.
    A finished ticket can keep its dependency link but no longer counts towards impact.
    """
    if not wait_ids:
        return {}
    pairs = db.execute(
        select(Link.b, Item).join(Item, Item.id == Link.a).options(*_LIGHT)
        .where(Link.type == "dependency", Link.b.in_(wait_ids), Item.status != "done")
        .order_by(Link.id)
    ).unique()
    dependants: dict[str, list[Item]] = {}
    for wait_id, ticket in pairs:
        dependants.setdefault(wait_id, []).append(ticket)
    return dependants


def _askers(db: Session, wait_ids: list[str]) -> dict[str, Item]:
    return {wait_id: tickets[0] for wait_id, tickets in unfinished_dependants(db, wait_ids).items()}


def _stages(db: Session, tickets: list[Item]) -> dict[str, str | None]:
    """`{ticket id: stage}` as the Live read decides it (GRPH-3515), in a fixed number of
    statements. A ticket here is unfinished, so its stage never reads the `evidence` that
    `_LIGHT` defers."""
    from app.services import live_stage as stage_svc

    return {i: row["stage"] for i, row in stage_svc.for_items(db, tickets).items()}


def _recommendations(db: Session, waits: list[Item]) -> dict[str, dict | None]:
    """`{wait id: {text, reason, source} | None}` (GRPH-3515), one statement for all of them.

    Triage's rule: its primary Accept is the arbiter's `recommend` row for this version of
    the question, shown; one held back to be answered first is not read here either. With no
    such row, the asking agent's own pick. None is "neither exists"."""
    from app.services import rulings as rulings_svc

    rows = rulings_svc.rows_for(db, waits)
    out: dict[str, dict | None] = {}
    for wait in waits:
        arbiter = next((r for r in rulings_svc.for_item(db, wait, rows[wait.id])
                        if r["kind"] == "recommend" and not r["hidden"]
                        and not r["out_of_date"]), None)
        rec, source = arbiter, "arbiter"
        if rec is None:
            rec, source = (wait.decision or {}).get("asker_recommendation"), "asker"
        text = (rec.get("option") or rec.get("text")) if rec else None
        out[wait.id] = {"text": text, "reason": rec.get("reason") or "",
                        "source": source} if text else None
    return out


def _asker(db: Session, wait: Item) -> Item | None:
    return _askers(db, [wait.id]).get(wait.id)


class _Lookup:
    """The rows behind a list of alerts, read once for the whole list (GRPH-1897).

    `alert_dict` used to read the wait, its asker and its project per alert and ask
    `drain_status` per alert, so the bell cost about six statements a row and 6 s on a first
    load. Each of these is one read for the list instead. The drain is memoized per
    (project, PRD) because it answers about that pair, not about a row: the count is flat in
    alerts and in the projects the user can read, and grows only with the distinct pairs the
    listed alerts actually name.
    """

    def __init__(self, db: Session, rows: list[Alert]):
        self.db = db
        wait_ids = [r.item_id for r in rows if r.item_id]
        self.waits = {i.id: i for i in db.scalars(
            select(Item).options(*_LIGHT).where(Item.id.in_(wait_ids)))}
        self.askers = _askers(db, wait_ids)
        self.projects = {p.id: p for p in db.scalars(
            select(Project).where(Project.id.in_({r.project_id for r in rows})))}
        self._drain: dict[tuple[str, str | None], str] = {}
        asked = [r.item_id for r in rows if r.kind == KIND and r.item_id in self.waits]
        self.stages = _stages(db, [self.askers[w] for w in asked if w in self.askers])
        self.recommendations = _recommendations(db, [self.waits[w] for w in asked])
        # GRPH-3063: every PRD a row renders — a drain notice's own, and the `prd_key` of a
        # wait or its asker — read in one statement. A `get(Prd, id)` per row cost a statement
        # each (the identity map holds them weakly, and a stored PRD id may be shared by two
        # projects, so a loaded row alone does not answer it): 6,000 alerts measured 4,700
        # statements and 3.7 s. Held as the full set of rows per id, the registration
        # `items.batched_row_lookups` makes, so `get` answers exactly what it would have read.
        prd_ids = {r.prd_id for r in rows if r.prd_id} | {
            i.prd_id for i in (*self.waits.values(), *self.askers.values()) if i.prd_id}
        self.prds: dict[str, list[Prd]] = {prd_id: [] for prd_id in prd_ids}
        if prd_ids:
            for prd in db.scalars(select(Prd).where(Prd.id.in_(prd_ids))):
                self.prds[prd.id].append(prd)
        # The runs of every (project, PRD) a drain notice names, newest first, one statement.
        self.runs: dict[tuple[str, str], list[Run]] = {}
        drained = {(r.project_id, r.prd_id) for r in rows
                   if r.prd_id and r.kind != STUCK_KIND and r.kind not in WATCHER_KINDS
                   and r.kind != KEY_IDLE_KIND}
        if drained:
            for run in db.scalars(select(Run).where(
                    Run.project_id.in_({p for p, _ in drained}), Run.scope_kind == "prd",
                    Run.scope_id.in_({d for _, d in drained}))
                    .order_by(Run.started_at.desc())):
                if (run.project_id, run.scope_id) in drained:
                    self.runs.setdefault((run.project_id, run.scope_id), []).append(run)

    @contextmanager
    def holding_prds(self):
        """Let `get(Prd, id)` answer from the PRDs read above while the list renders."""
        complete = self.db.info.setdefault("gb_complete_ids", {})
        before = complete.get(Prd)
        merged = dict(before) if isinstance(before, dict) else {}
        merged.update(self.prds)
        if before is None or isinstance(before, dict):
            complete[Prd] = merged
        try:
            yield
        finally:
            if before is None:
                complete.pop(Prd, None)
            else:
                complete[Prd] = before

    def wait(self, row: Alert) -> Item | None:
        return self.waits.get(row.item_id)

    def drain(self, project_id: str, prd_id: str | None) -> str:
        key = (project_id, prd_id)
        if key not in self._drain:
            from app.services import fleet as fleet_svc

            self._drain[key] = fleet_svc.drain_status(self.db, project_id, prd_id)
        return self._drain[key]


def _run_for_drain(db: Session, row: Alert, *, lookup: _Lookup | None = None) -> str | None:
    """The run a drain notice came from (GRPH-2217): the PRD's latest run that the alert's
    outcome closed, else its latest run. None when the PRD has no run (an alert older than runs)."""
    if lookup is not None:
        runs = lookup.runs.get((row.project_id, row.prd_id), [])
    else:
        runs = list(db.scalars(select(Run).where(
            Run.project_id == row.project_id, Run.scope_kind == "prd",
            Run.scope_id == row.prd_id,
        ).order_by(Run.started_at.desc())))
    outcome = row.kind.removeprefix("drain_")
    for run in runs:
        if run.outcome == outcome:
            return run.id
    return runs[0].id if runs else None


def impact_of(drain: str, blocks_ticket: bool) -> str:
    """The ONE priority rule (GRPH-1607, GRPH-3344): a live or scheduled drain waiting on
    this PRD, else a ticket blocked on the wait, else a plain question. The bell and Triage
    both rank by this — never a second rule. An `unknown` drain read claims nothing."""
    if drain in ("live", "scheduled"):
        return "drain_waiting"
    return "blocks" if blocks_ticket else "question"


def wait_holder(wait: Item | None, ticket: Item | None) -> Item | None:
    """The work a wait is about: the wait itself when it has a PRD or line, else the asking ticket.

    Triage and the bell both pick the holder this way, so a question with no PRD of its own
    still ranks against the drain of the ticket it holds up (GRPH-3399)."""
    if wait is None:
        return None
    if wait.prd_id or wait.line_id:
        return wait
    return ticket


def drain_for_rank(holder: Item | None, drain_of) -> str:
    """The drain read Triage and the bell rank by (GRPH-3399).

    A holder with no PRD and no line holds up no drain: `drain_status(None)` answers from
    any live agent in the project, so an unfiled question would rank as `drain_waiting`
    while any drain runs. An `unknown` read claims nothing (`impact_of`)."""
    if holder is None or not (holder.prd_id or holder.line_id):
        return "unknown"
    return drain_of(holder.prd_id)


def alert_dict(db: Session, row: Alert, *, lookup: _Lookup | None = None) -> dict:
    """One alert as the bell renders it. `lookup` carries a list's shared reads; without it
    this row's own are made here."""
    seen = lookup if lookup is not None else _Lookup(db, [row])
    if row.kind in WATCHER_KINDS:  # a watcher's cap, refusal or start/finish notice: no wait, no PRD
        project = seen.projects.get(row.project_id)
        return {
            "id": row.id, "kind": row.kind, "project": row.project_id,
            "project_tag": project.tag if project is not None else None,
            "title": row.title, "impact": "watcher",
            "question": row.title, "body": row.body, "wait": None, "ticket": None,
            "prd": None, "asked_by": None, "run_id": None, "prd_id": None,
            "created_at": row.created_at.isoformat() if row.created_at else None,
            "read": row.read_at is not None,
        }
    if row.kind == KEY_IDLE_KIND:  # an owned key about to idle out: `item_id` is the key
        project = seen.projects.get(row.project_id)
        return {
            "id": row.id, "kind": row.kind, "project": row.project_id or None,
            "project_tag": project.tag if project is not None else None,
            "title": row.title, "impact": "key",
            "question": row.title, "body": row.body, "wait": None, "ticket": None,
            "prd": None, "asked_by": None, "run_id": None, "prd_id": None,
            "created_at": row.created_at.isoformat() if row.created_at else None,
            "read": row.read_at is not None,
        }
    if row.kind == STUCK_KIND:  # a stuck drain: `item_id` names the drain, not a wait
        project = seen.projects.get(row.project_id)
        prd = db.get(Prd, row.prd_id) if row.prd_id else None
        return {
            "id": row.id, "kind": row.kind, "project": row.project_id,
            "project_tag": project.tag if project is not None else None,
            "title": row.title, "impact": "drain",
            "question": row.title, "body": row.body, "wait": None, "ticket": None,
            "prd": tagging.render(project.tag, "prd", prd.number)
            if project is not None and prd is not None else None,
            "asked_by": None, "run_id": None, "prd_id": row.prd_id,
            "created_at": row.created_at.isoformat() if row.created_at else None,
            "read": row.read_at is not None,
        }
    if row.prd_id:  # a drain notice: no wait, no asker, no impact to derive
        project = seen.projects.get(row.project_id)
        prd = db.get(Prd, row.prd_id)
        return {
            "id": row.id, "kind": row.kind, "project": row.project_id,
            "project_tag": project.tag if project is not None else None,
            "title": row.title, "impact": "drain",
            "question": row.title, "body": row.body, "wait": None, "ticket": None,
            "prd": tagging.render(project.tag, "prd", prd.number)
            if project is not None and prd is not None else None,
            "asked_by": None, "run_id": _run_for_drain(db, row, lookup=seen),
            "prd_id": row.prd_id,
            "created_at": row.created_at.isoformat() if row.created_at else None,
            "read": row.read_at is not None,
        }
    wait = seen.wait(row)
    ticket = seen.askers.get(wait.id) if wait is not None else None
    holder = wait_holder(wait, ticket)
    prd_key = holder.prd_key if holder is not None and holder.prd_id else None
    # Derived impact (GRPH-1607), never a stored priority: a live drain waiting on this PRD, else
    # a ticket blocked on the wait, else a plain question. An `unknown` drain read claims nothing.
    drain = "unknown"
    if wait is not None:
        drain = drain_for_rank(
            holder, lambda prd_id: seen.drain(wait.project_id, prd_id))
    impact = impact_of(drain, ticket is not None)
    project = seen.projects.get(row.project_id)
    return {
        "id": row.id, "kind": row.kind, "project": row.project_id,
        "project_tag": project.tag if project is not None else None,
        "title": wait.title if wait is not None else row.title,
        "impact": impact, "drain": drain,
        "question": row.title, "body": row.body,
        "wait": wait.key if wait is not None else row.item_id,
        "ticket": ticket.key if ticket is not None else None,
        "prd": prd_key,
        "asked_by": (ticket.claimed_by or ticket.built_by) if ticket is not None else None,
        **({"stage": seen.stages.get(ticket.id) if ticket is not None else None,
            "recommendation": seen.recommendations.get(wait.id) if wait is not None else None}
           if row.kind == KIND else {}),
        "created_at": row.created_at.isoformat() if row.created_at else None,
        "read": row.read_at is not None,
    }


def list_for_user(db: Session, user_id: str) -> dict:
    # D6: access is checked at read time, so an alert for a project the user lost is hidden.
    # Checked ONCE for the list, in the query, never again per alert (GRPH-1535, GRPH-1897).
    readable = readable_project_ids(db, user_id)
    # GRPH-P104 S5: a PRD-link alert falls back to the org's owners when nobody on the
    # receiving project can be found, so an org owner sees it for any project of their org.
    # Both the stale reminder and the request-time notice (GRPH-2668) use that fallback.
    owned_org_projects = select(Project.id).where(Project.org_id.in_(
        select(OrgMembership.org_id).where(OrgMembership.user_id == user_id,
                                           OrgMembership.role == "owner")))
    # Read as rows, not mapped Alerts (GRPH-3063): the list only reads columns, and building
    # an ORM object per alert was a third of what 6,000 of them cost. A row answers the same
    # attribute names `alert_dict` reads.
    rows = db.execute(select(*Alert.__table__.c).where(
        Alert.user_id == user_id, Alert.cleared_at.is_(None), Alert.kind != PAUSE_KIND,
        or_(Alert.project_id.in_(readable),
            # A key's idle notice is about the reader's own key (or their org's), which may
            # be global: it has no project to be readable through.
            Alert.kind == KEY_IDLE_KIND,
            and_(Alert.kind.in_(("link_stale", "link_request")),
                 Alert.project_id.in_(owned_org_projects))))
                      .order_by(Alert.created_at.desc(), Alert.id.desc())).all()
    lookup = _Lookup(db, rows)
    with lookup.holding_prds():
        alerts = [alert_dict(db, r, lookup=lookup) for r in rows]
    return {"unread": sum(r.read_at is None for r in rows), "alerts": alerts}


def mark_read(db: Session, user_id: str, alert_id: str) -> bool:
    row = db.get(Alert, alert_id)
    if row is None or row.user_id != user_id or (
            row.kind != KEY_IDLE_KIND and row.project_id not in readable_project_ids(db, user_id)):
        return False
    if row.read_at is None:
        row.read_at = utcnow()
        db.commit()
    return True
