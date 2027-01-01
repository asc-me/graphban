"""Roadmap service — PRD lanes built from lifecycle state (`list_lanes`), and the legacy
hand-entered milestones grouped into phases (`list_roadmap`)."""
# area: core
from __future__ import annotations

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.models import Milestone

PHASE_META = {
    "mvp": {"key": "mvp", "name": "MVP", "window": "2–4 weeks", "color": "#c6f24e"},
    "post": {"key": "post", "name": "Post-MVP", "window": "Q3 2026", "color": "#7ca2ff"},
    "later": {"key": "later", "name": "Later", "window": "exploring", "color": "#a78bfa"},
}
PHASE_ORDER = ["mvp", "post", "later"]


def list_roadmap(db: Session, project_id: str | None = None) -> list[dict]:
    stmt = select(Milestone)
    if project_id:
        stmt = stmt.where(Milestone.project_id == project_id)
    milestones = list(db.scalars(stmt.order_by(Milestone.sort_order.asc())).all())

    out = []
    for key in PHASE_ORDER:
        group = [m for m in milestones if m.phase == key]
        if not group:
            continue
        done = sum(1 for m in group if m.done)
        meta = PHASE_META[key]
        out.append({
            **meta,
            "done": done,
            "total": len(group),
            "milestones": [
                {"title": m.title, "tag": m.tag, "done": m.done} for m in group
            ],
        })
    return out


# ---- Lanes: the roadmap builds itself from PRD state (GRPH-P119, GRPH-2345) ---------------
#
# Every PRD in the project sits in exactly one of Now, Next, Later or Shipped, placed on READ
# from the state at that read alone. Nothing from an earlier classification is stored or
# remembered: a card is at worst one refresh interval behind.

LANES = ("now", "next", "later", "shipped")
LANE_NAMES = {"now": "Now", "next": "Next", "later": "Later", "shipped": "Shipped"}

#: An item that has started: someone picked it up. `done` counts — a built and merged PRD
#: waits in Now for the person step that closes it.
STARTED = ("in_progress", "review", "done")
#: An item in flight right now.
ACTIVE = ("in_progress", "review")

RULE_CLOSED = "closed"
RULE_STARTED = "item started"
RULE_DRAIN = "drain live"
RULE_DECOMPOSED = "approved, decomposed, nothing started"
RULE_APPROVED = "approved, not decomposed"
RULE_UNGRILLED = "draft or under grill"

READY_TO_CLOSE = "all tasks done, ready to close"


def _drain_live(db: Session, run, now) -> bool:
    """An open, unsettled run — read the way the Runs report reads it, without writing.

    Settled means closed (any outcome, success or failure), ended with every seat agent out
    of presence, or past its idle window with no seat agent present (what `runs.settle`
    would close on its next pass). A public read must not write, so the settle rule is
    evaluated here rather than invoked.
    """
    from app.services import fleet as fleet_svc
    from app.services import runs as runs_svc

    if run.closed_at is not None or runs_svc.state(db, run) != "open":
        return False
    last = runs_svc.last_activity(db, run)
    if last is None or now - last <= runs_svc.idle_window(db, run):
        return True
    _seats, seat_agents, _sup = runs_svc._supervisors_and_seats(db, run)
    return any(fleet_svc.presence_state(a, now=now) != "offline" for a in seat_agents)


def _place(prd, statuses: list[str], drain: bool) -> tuple[str, str]:
    """(lane, rule) for one PRD. The order is the rule order: Shipped, Now, Next, Later."""
    if prd.close_record is not None:
        return "shipped", RULE_CLOSED
    if any(s in STARTED for s in statuses):
        return "now", RULE_STARTED
    if drain:
        return "now", RULE_DRAIN
    if prd.status == "approved":
        return ("next", RULE_DECOMPOSED) if statuses else ("next", RULE_APPROVED)
    return "later", RULE_UNGRILLED


def _tasks(n: int) -> str:
    return f"{n} task" if n == 1 else f"{n} tasks"


def state_reason(prd, statuses: list[str]) -> str:
    """The card's one-line state reason, e.g. "approved, 6 tasks, none started"."""
    word = "closed" if prd.close_record is not None else prd.status
    if not statuses:
        return f"{word}, not decomposed"
    n, done = len(statuses), statuses.count("done")
    active = sum(1 for s in statuses if s in ACTIVE)
    if done == n:
        progress = "all done"
    elif prd.close_record is not None:
        progress = f"{done} done"
    elif not any(s in STARTED for s in statuses):
        progress = "none started"
    else:
        progress = f"{done} done, {active} in flight"
    return f"{word}, {_tasks(n)}, {progress}"


def _ref(obj) -> dict:
    return {"id": obj.id, "key": obj.key, "title": obj.title}


def _waits_on(item, open_deps: list) -> list[dict]:
    """What one blocked item waits on: items, a person, a decision — each named."""
    from app.services import items as items_svc
    from app.services.waits import wait_tags_on

    out: list[dict] = []
    for tag in wait_tags_on(item):
        if str(tag).lower() == "wait:decision":
            question = (item.decision or {}).get("question") or item.blocker or "decision"
            out.append({"kind": "decision", "label": question})
        else:
            out.append({"kind": "person", "label": str(tag).lower()})
    for dep in open_deps:
        out.append({"kind": "item", **_ref(dep)})
    text = (item.blocker or "").strip()
    if text and not out:
        if items_svc.blocker_names_person_or_decision(text):
            kind = "decision" if "decision" in text.lower() else "person"
        else:
            kind = "note"
        out.append({"kind": kind, "label": text})
    return out


def _flags(prd, items: list, deps: dict[str, list], prds_by_id: dict) -> list[dict]:
    """The card's flags, in a fixed order: Blocked, Follow-up of, Waiting on.

    - `blocked`: one or more of the PRD's items is `blocked`; `items` names each with what
      it waits on (an unfinished item, a person, a decision).
    - `follow_up_of`: the PRD was promoted from a closed PRD's disposition or supersedes
      another (`supersedes_prd_id`); `parent` links it.
    - `waiting_on`: an unfinished item of this PRD depends on an unfinished item of another
      PRD; `prds` names each such PRD and the items waited on.
    """
    flags: list[dict] = []
    blocked = [
        {**_ref(it), "waits_on": _waits_on(it, deps.get(it.id, []))}
        for it in items if it.status == "blocked"
    ]
    if blocked:
        flags.append({"kind": "blocked", "items": blocked})
    parent = prds_by_id.get(prd.supersedes_prd_id) if prd.supersedes_prd_id else None
    if parent is not None:
        flags.append({"kind": "follow_up_of", "parent": _ref(parent)})
    elif prd.supersedes_prd_id:
        flags.append({"kind": "follow_up_of",
                      "parent": {"id": prd.supersedes_prd_id, "key": None, "title": None}})
    waiting: dict[str, dict] = {}
    for it in items:
        if it.status == "done":
            continue
        for dep in deps.get(it.id, []):
            if not dep.prd_id or dep.prd_id == prd.id:
                continue
            other = prds_by_id.get(dep.prd_id)
            if other is None:
                continue
            row = waiting.setdefault(other.id, {**_ref(other), "items": []})
            if dep.key not in row["items"]:
                row["items"].append(dep.key)
    if waiting:
        flags.append({"kind": "waiting_on", "prds": list(waiting.values())})
    return flags


def repo_known_public(db: Session, project_id: str | None) -> bool:
    """Whether the project's primary repository is KNOWN to be public from the recorded
    answer. Never checked, a failed check and a stale answer all read False; unknown must
    stay False. The public read does not ask GitHub. See services/repo_visibility."""
    from app.services import repo_visibility

    return repo_visibility.known_public(db, project_id)


def _delivery(db: Session, items: list, index, has_releases: bool, *, public: bool, show_prs: bool,
              merge_when: dict | None = None, repo_is_public=None) -> dict:
    """Delivery of one PRD: tasks, done, released, latest release, and merged pull requests.

    `released` is None when the project has recorded no release: such a project shows merged
    pull requests and says nothing about releases, never zero released. In that case every
    row's `state` is `merged`.

    A public reply lists no pull requests unless the repository is known public: titles must
    not leave the server. When it is known public, a task with `severity: security` stays
    off the list until a recorded release contains it."""
    from app.services import audit_export, flow_stages
    from app.services import releases as releases_svc

    prs, released, latest = [], 0, None
    list_prs = (not public) or show_prs
    for it in items:
        if it.status != "done" or not audit_export.is_merged(it):
            continue
        sha = audit_export.merge_commit(it)
        if not has_releases:
            state, rel = "merged", None
        elif not sha:
            state, rel = "unknown", None
        else:
            rel = index.first(sha)
            state = "released" if rel else "unreleased"
            predates_kw = {} if merge_when is None else {"when": merge_when.get(it.id)}
            if rel is None and releases_svc.predates_records(
                    db, it, index.first_published, **predates_kw):
                state = "unknown"  # older than the first recorded range: release not known
        if rel is not None:
            released += 1
            if latest is None or (rel.published_at, rel.version) > (latest.published_at,
                                                                     latest.version):
                latest = rel
        if not list_prs:
            continue
        if public and (getattr(it, "severity", "") or "") == "security" and state != "released":
            continue
        url = flow_stages.waited_pr_url(it)
        ref = flow_stages._pr_ref(url)
        if public:
            # Decide from the repository in this pull request's own URL. A missing URL, or a
            # repository that is not known public, sends nothing — title included.
            if not ref or repo_is_public is None or not repo_is_public(ref[0]):
                continue
        pr = {"task": it.key, "title": it.title, "type": it.kind, "state": state,
              "release": rel.version if rel else None}
        if show_prs and ref:
            pr["number"], pr["url"] = ref[1], url
        prs.append(pr)
    return {"tasks": len(items), "done": sum(1 for i in items if i.status == "done"),
            "released": released if has_releases else None,
            "latest_release": latest.version if latest else None,
            "has_releases": has_releases, "pull_requests": prs}


def list_lanes(db: Session, project_id: str | None = None, *, now=None,
               public: bool = False) -> dict:
    """`{"lanes": [{key, name, prds: [card]}]}` in Now, Next, Later, Shipped order.

    A card: `id`, `title`, `status`, `lane`, `rule` (what placed it), `reason` (the state
    reason, `state_reason`), `done`, `total`, `active` (items in progress or review),
    `drain_live`, `note` — "all tasks done, ready to close" when every item of an unclosed
    PRD is done — and `flags` (`_flags`: Blocked, Follow-up of, Waiting on).

    A drain is live on a PRD only through a run STARTED with that PRD id (`scope_kind`
    "prd"). A line or unscoped drain scopes no PRD and has no effect on any card.
    """
    from datetime import datetime, timezone

    from app.models import Item, Link, Prd, Run

    now = now or datetime.now(timezone.utc)
    pstmt = select(Prd)
    istmt = select(Item).where(Item.prd_id.is_not(None))
    rstmt = select(Run).where(Run.closed_at.is_(None), Run.scope_kind == "prd",
                              Run.scope_id.is_not(None))
    if project_id:
        pstmt = pstmt.where(Prd.project_id == project_id)
        istmt = istmt.where(Item.project_id == project_id)
        rstmt = rstmt.where(Run.project_id == project_id)
    prds = list(db.scalars(pstmt.order_by(Prd.number.asc())))
    by_prd: dict[str, list] = {}
    for it in db.scalars(istmt.order_by(Item.number.asc())):
        by_prd.setdefault(it.prd_id, []).append(it)
    live = {r.scope_id for r in db.scalars(rstmt) if _drain_live(db, r, now)}

    # Unfinished dependencies of every PRD item: what Blocked and Waiting on name.
    item_ids = [it.id for its in by_prd.values() for it in its]
    edges = list(db.execute(select(Link.a, Link.b).where(
        Link.type == "dependency", Link.a.in_(item_ids)))) if item_ids else []
    # Scoped to the project: the public route serves this, and another project's item or
    # PRD title is not this board's to show.
    tstmt = select(Item).where(Item.id.in_({b for _a, b in edges}), Item.status != "done")
    if project_id:
        tstmt = tstmt.where(Item.project_id == project_id)
    targets = {it.id: it for it in db.scalars(tstmt)} if edges else {}
    deps: dict[str, list] = {}
    for a, b in edges:
        if b in targets and b != a and targets[b] not in deps.setdefault(a, []):
            deps[a].append(targets[b])
    prds_by_id = {p.id: p for p in prds}
    wanted = ({p.supersedes_prd_id for p in prds if p.supersedes_prd_id}
              | {t.prd_id for t in targets.values() if t.prd_id}) - set(prds_by_id)
    if wanted:
        wstmt = select(Prd).where(Prd.id.in_(wanted))
        if project_id:
            wstmt = wstmt.where(Prd.project_id == project_id)
        prds_by_id.update({p.id: p for p in db.scalars(wstmt)})

    from app.models import Project
    from app.services import audit_export
    from app.services import releases as releases_svc
    from app.services import repo_visibility

    # One release read and one index for the whole board: no query per card.
    rel_rows = releases_svc.list_releases(db, project_id) if project_id else []
    index = releases_svc.ReleaseIndex(rel_rows)
    project = db.get(Project, project_id) if project_id else None
    # Public replies decide each pull request from the repository in its own URL, so the
    # list is not gated on the primary repository alone.
    show_prs = True

    def _repo_is_public(repo: str) -> bool:
        return repo_visibility.recorded_public(project, repo)

    # One merge-time read for the whole board when any release is recorded.
    merge_when = None
    if rel_rows:
        merged_items = [it for its in by_prd.values() for it in its
                        if it.status == "done" and audit_export.is_merged(it)]
        merge_when = audit_export.merge_times(db, merged_items)

    lanes: dict[str, list[dict]] = {k: [] for k in LANES}
    for prd in prds:
        items = by_prd.get(prd.id, [])
        statuses = [it.status for it in items]
        lane, rule = _place(prd, statuses, prd.id in live)
        done = statuses.count("done")
        all_done = lane == "now" and bool(statuses) and done == len(statuses)
        lanes[lane].append({
            "id": prd.id, "title": prd.title, "status": prd.status, "lane": lane,
            "rule": rule, "reason": state_reason(prd, statuses),
            "done": done, "total": len(statuses),
            "active": sum(1 for s in statuses if s in ACTIVE),
            "drain_live": prd.id in live,
            "note": READY_TO_CLOSE if all_done else None,
            "flags": _flags(prd, items, deps, prds_by_id),
            "delivery": _delivery(db, items, index, bool(rel_rows), public=public, show_prs=show_prs,
                                 merge_when=merge_when, repo_is_public=_repo_is_public),
        })
    # Next: a decomposed PRD with nothing started heads the lane; not-decomposed follows.
    lanes["next"].sort(key=lambda c: 0 if c["rule"] == RULE_DECOMPOSED else 1)
    return {"lanes": [{"key": k, "name": LANE_NAMES[k], "prds": lanes[k]} for k in LANES]}


VIEWS = ("phases", "lanes")


def read(db: Session, project_id: str | None, view: str = "phases", *, public: bool = False):
    """What every roadmap route returns: the project route, the public/embed route and the
    hosted `{org}/{path_id}/roadmap` route all read through here, so they read the same
    lanes. `view=phases` is the legacy milestone list the current board renders; `lanes` is
    the PRD lane board. Raises ValueError on any other view."""
    if view == "lanes":
        return list_lanes(db, project_id=project_id, public=public)
    if view == "phases":
        return list_roadmap(db, project_id=project_id)
    raise ValueError(f"view must be one of {', '.join(VIEWS)}")
