"""Observe Live board (PRD-33 D5): one aggregation over facts Graphban already writes.

Composes `fleet.list_agents` and `fleet.held_areas`. Does not query Agent in the
router, does not fetch GitHub, does not invent a sixth phase. A missing
measurement is a named third state: unreserved / unrecorded / unattributed.
"""
# area: fleet
from __future__ import annotations

from datetime import datetime, timezone

from sqlalchemy import and_, case, func, or_, select
from sqlalchemy.orm import Session, load_only

from app import tagging
from app.models import Agent, ApiKey, Item, Line, Prd, Project, User
from app.services import agent_calls as calls_svc
from app.services import delegation as delegation_svc
from app.services import fleet as fleet_svc
from app.services import handles
from app.services import hold_reasons as hold_svc
from app.services import items as items_svc
from app.services import live_stage as stage_svc
from app.services import waits as waits_svc

# D9: hard cap on agents in the payload. Census (`user_counts`) is still the
# full set. No number in the PRD; match presence's board size, not a page.
AGENT_CAP = fleet_svc.PRESENCE_CAP
# PRD-34 D22: `calls_in_window` counts over ten heartbeat intervals. The presence TTL is
# three and too short to count anything; `call_state` (D21) uses one.
CALL_WINDOW_INTERVALS = 10


def _pr_url(item: Item | None) -> str | None:
    """D4: first recorded URL wins. Graphban does not fetch a forge."""
    if item is None:
        return None
    pr = item.pr
    if isinstance(pr, dict):
        for v in pr.values():
            if isinstance(v, str) and items_svc.is_pr_url(v):
                return v
        for v in pr.values():
            if isinstance(v, str) and v.startswith("http"):
                return v
    if item.github_url and items_svc.is_pr_url(item.github_url):
        return item.github_url
    for e in item.evidence or []:
        if isinstance(e, dict) and items_svc.is_pr_url(e.get("url") or ""):
            return e["url"]
    return None


def _holding_pr(item: Item | None) -> dict:
    url = _pr_url(item)
    if url:
        return {"state": "recorded", "url": url}
    return {"state": "unrecorded"}


def _rendered_keys(db: Session, model, kind: str, ids: set[str], project_id: str) -> dict[str, str]:
    """`{stored id: rendered key}` for PRDs or lines, in ONE statement whatever `ids` holds.

    A key renders from its project's CURRENT tag (PRD-13), so the tag is joined in rather
    than read per row. A stored PRD id can be shared by two projects (GRPH-2537): the row
    in the board's own project wins, a lone row elsewhere is used, and two rows elsewhere
    are an ambiguity left as the stored id.
    """
    if not ids:
        return {}
    found: dict[str, list[tuple[str, str]]] = {}
    for stored, number, owner, tag in db.execute(
            select(model.id, model.number, model.project_id, Project.tag)
            .join(Project, Project.id == model.project_id).where(model.id.in_(ids))):
        found.setdefault(stored, []).append((owner, tagging.render(tag, kind, number)))
    out: dict[str, str] = {}
    for stored, rows in found.items():
        own = [key for owner, key in rows if owner == project_id]
        if own:
            out[stored] = own[0]
        elif len(rows) == 1:
            out[stored] = rows[0][1]
    return out


def _builders(db: Session, agent_ids: set[str]) -> dict[str, dict]:
    """`{id, key, label, vendor, model}` for each recorded builder, in one statement.

    `vendor` and `model` are the agent's DECLARED capabilities, read the way the room reads
    every other face (`live_stage.agent_identity`), so an offline builder keeps its face.
    An id with no agent row is absent from the result and renders as no builder.
    """
    if not agent_ids:
        return {}
    rows = db.execute(
        select(Agent.id, Agent.number, Agent.label, Agent.capabilities, Project.tag)
        .join(Project, Project.id == Agent.project_id)
        .where(Agent.id.in_(agent_ids))).all()
    out: dict[str, dict] = {}
    for agent_id, number, label, caps, tag in rows:
        key = tagging.render(tag, "agent", number) if tag and number is not None else agent_id
        out[agent_id] = {
            "id": agent_id,
            "key": key,
            "label": label or key,
            **stage_svc.agent_identity(Agent(capabilities=caps)),
        }
    return out


def _holding_builder(item: Item | None, builders: dict[str, dict]) -> dict | None:
    """The item's recorded builder, or None when it records none (or the row is gone)."""
    if item is None or not item.built_by:
        return None
    return builders.get(item.built_by)


def _holding_order(item: Item | None, prd_keys: dict[str, str], line_keys: dict[str, str],
                   questions: dict[str, str | None]) -> dict:
    """Tracker order, grouping and question state for one held ticket (GRPH-2937).

    Null when not stored. The keys and states are looked up in maps the board built once for
    all its items: `Item.prd_key` / `line_key` / `question_state` each query per row, and the
    board is read per room on every poll. A reference with no row degrades to the stored id,
    as `_key_of` does.
    """
    if item is None:
        return {"sort_order": None, "number": None, "kind": None, "prd": None, "line": None,
                "question_state": None}
    return {"sort_order": item.sort_order or 0, "number": item.number, "kind": item.kind or None,
            "prd": prd_keys.get(item.prd_id, item.prd_id) if item.prd_id else None,
            "line": line_keys.get(item.line_id, item.line_id) if item.line_id else None,
            # `checking` | `response_needed` | None, as `waits.question_state` decides it:
            # `blocked` alone does not say whether a person is needed.
            "question_state": questions.get(item.id)}


def _files_for(agent_id: str, areas: dict) -> list[dict]:
    files: list[dict] = []
    for row in areas.get("held") or []:
        if row.get("agent_id") != agent_id:
            continue
        kind = "predicted" if row.get("predicted") else "leased"
        files.append({
            "area": row.get("area") or "",
            "kind": kind,
            "reason": None,
            "node_paths": row.get("node_paths") or [],
        })
    for row in areas.get("off_map") or []:
        if row.get("agent_id") != agent_id:
            continue
        files.append({
            "area": row.get("area") or "",
            "kind": "off_map",
            "reason": row.get("reason"),
            "node_paths": row.get("node_paths") or [],
        })
    return files


def _file_state(agent_state: str, holdings: list, files: list[dict]) -> str:
    """D3/D16: dominant kind. offline > leased > predicted > off_map > unreserved > idle.

    `declared` is PR 3 polish on unreserved only — it must not win this table.
    """
    if agent_state == "offline":
        return "offline"
    kinds = {f["kind"] for f in files}
    for k in ("leased", "predicted", "off_map"):
        if k in kinds:
            return k
    if holdings:
        return "unreserved"
    return "idle"


def _declared_files(holdings_in: list, items: dict[str, Item]) -> list[dict]:
    """Item.touchpoints on an unreserved agent. Labelled declared, never leased."""
    seen: set[str] = set()
    out: list[dict] = []
    for h in holdings_in:
        it = items.get(h.get("stored_id") or "")
        if it is None:
            continue
        for area in it.touchpoints or []:
            if not isinstance(area, str) or not area or area in seen:
                continue
            seen.add(area)
            out.append({
                "area": area,
                "kind": "declared",
                "reason": None,
                "node_paths": [],
            })
    return out


def _reported_files(row: Agent | None) -> list[dict]:
    """What the agent SAYS it is editing (PRD-34 D7). Kind `reported`, never `leased`, and
    never in the D3/D16 priority table — a claim does not move `file_state`."""
    if row is None:
        return []
    return [{"area": f, "kind": "reported", "reason": None, "node_paths": []}
            for f in (row.status_files or []) if isinstance(f, str) and f]


def _status_fields(row: Agent | None, *, ttl: int) -> dict:
    """PRD-34 D6/D11: `unreported` is a word; a stale report says so and is not current."""
    if row is None or not row.status_at:
        return {"status": None, "status_state": "unreported"}
    state = fleet_svc.status_state(row, ttl_seconds=ttl)
    at = row.status_at
    if at.tzinfo is None:
        at = at.replace(tzinfo=timezone.utc)
    return {
        "status": {"text": row.status_text or "", "files": list(row.status_files or []),
                   "at": at.isoformat(), "stale": state == "stale"},
        "status_state": state,
    }


def _by_role(annotated: list[dict]) -> dict[str, int]:
    """Full-set census, same shape as fleet_status.by_role (D2, PR 3)."""
    counts = {r: 0 for r in fleet_svc.ROLES}
    counts[fleet_svc.ALL_IN_ONE] = 0
    for a in annotated:
        role = a.get("role") or fleet_svc.ALL_IN_ONE
        if role not in counts:
            counts[role] = 0
        counts[role] += 1
    return counts


def _call_fields(summary: dict | None) -> dict:
    """PRD-34 D7/D11: an agent the summary did not name is `never`, not a missing key."""
    if not summary:
        return {"last_call": None, "calls_in_window": 0, "silence_seconds": None,
                "call_state": "never"}
    return {
        "last_call": summary.get("last_call"),
        "calls_in_window": int(summary.get("calls_in_window") or 0),
        "silence_seconds": summary.get("silence_seconds"),
        "call_state": summary.get("call_state") or "never",
    }


def _user_meta(user: User | None, handle: str | None = None) -> dict:
    if user is None:
        return {"user_id": None, "label": "Unattributed", "initials": "", "color": None}
    return {
        "user_id": user.id,
        "label": user.name or handle or user.id,
        "initials": user.initials or "",
        "color": user.avatar,
    }


def _is_online(state: str) -> bool:
    return state != "offline"


def _sort_agents(agents: list[dict]) -> list[dict]:
    """Online before offline, then last_seen_at descending, nulls last (D17)."""
    def split(online: bool) -> list[dict]:
        xs = [a for a in agents if _is_online(a["state"]) is online]
        stamped = [a for a in xs if a.get("last_seen_at")]
        missing = [a for a in xs if not a.get("last_seen_at")]
        stamped.sort(key=lambda a: a["last_seen_at"], reverse=True)
        return stamped + missing
    return split(True) + split(False)


def _scoped_roster(db: Session, project_id: str, cap: int) -> tuple[list[dict], dict]:
    """The agents the board can show, and the census of all of them (GRPH-1253).

    The payload takes at most `cap` agents, online first and then most recently seen, so the
    roster needs every online agent plus, per user, the `cap` most recently seen of the rest; the other
    thousands only ever appear as counts. Those counts come from one grouped query, exact, and
    they are what the group headers, `total_agents` and `by_role` read.

    Quarantine and a revoked credential count as offline here, as they do on the board.
    """
    now = datetime.now(timezone.utc)
    c = fleet_svc.roster_clauses(db, now=now)
    quarantined = Agent.state == "quarantined"
    offline = case((c["offline"], 1), (quarantined, 1), else_=0).label("off")
    shown = Agent.dismissed_at.is_(None)
    census_rows = db.execute(
        select(ApiKey.user_id, Agent.active_role, offline, func.count())
        .select_from(Agent).outerjoin(ApiKey, ApiKey.id == Agent.api_key_id)
        .where(Agent.project_id == project_id, shown)
        .group_by(ApiKey.user_id, Agent.active_role, offline)).all()
    online_clause = and_(~c["offline"], Agent.state.is_distinct_from("quarantined"))
    # The cap is filled group by group (viewer first, then label order) and `user_filter` can
    # pick any one group, so the offline pick is the `cap` most recent of EACH user's, not of
    # the project's: whichever group the payload reaches, its shown agents are loaded. The
    # order is `_sort_agents`' (last seen descending, nulls last, roster order on a tie).
    rank = func.row_number().over(
        partition_by=ApiKey.user_id,
        order_by=(Agent.last_seen_at.is_(None), Agent.last_seen_at.desc(), Agent.number),
    ).label("rank")
    ranked = (select(Agent.id.label("id"), rank)
              .select_from(Agent).outerjoin(ApiKey, ApiKey.id == Agent.api_key_id)
              .where(Agent.project_id == project_id, shown, ~online_clause)).subquery()
    recent = db.scalars(select(ranked.c.id).where(ranked.c.rank <= cap)).all()
    roster = fleet_svc.list_agents(
        db, project_id, now=now,
        where=and_(shown, or_(online_clause, Agent.id.in_(recent))))
    return roster, {"rows": census_rows}


def done_today(db: Session, project_id: str, *, now: datetime | None = None) -> dict:
    """How many of the project's items reached `done` since the current UTC day began.

    UTC because a project has no timezone of its own; the payload names it, with the
    boundary it used, so a reader never has to guess whose midnight this is. `done_at` is
    cleared when an item leaves `done`, so a reopened item is not counted.
    """
    at = (now or datetime.now(timezone.utc)).astimezone(timezone.utc)
    since = at.replace(hour=0, minute=0, second=0, microsecond=0)
    count = db.scalar(select(func.count()).select_from(Item).where(
        Item.project_id == project_id, Item.status == "done", Item.done_at >= since))
    return {"count": int(count or 0), "since": since.isoformat(), "timezone": "UTC"}


def board(db: Session, project_id: str, *, user_filter: str | None = None,
          viewer_id: str | None = None, cap: int = AGENT_CAP,
          list_agents=None, held_areas=None, call_summary=None) -> dict:
    """One Live payload. Inject list_agents/held_areas/call_summary only in tests (D14 CALL)."""
    list_fn = list_agents if list_agents is not None else fleet_svc.list_agents
    areas_fn = held_areas if held_areas is not None else fleet_svc.held_areas
    summary_fn = call_summary if call_summary is not None else calls_svc.summary
    interval = fleet_svc.heartbeat_interval_seconds()
    window = interval * CALL_WINDOW_INTERVALS
    ttl = fleet_svc.presence_ttl_seconds()

    # Injected rosters (tests) are whole by definition; the real one is loaded scoped.
    census = None
    if list_agents is None:
        roster, census = _scoped_roster(db, project_id, cap)
    else:
        roster = list_fn(db, project_id)
    areas = areas_fn(db, project_id)

    live = [a for a in roster if not a.get("dismissed")]
    total_agents = len(live)
    # The one definition of "live": not dismissed, not offline by the presence TTL. The
    # shell badge (`projects.badge_counts`) counts the same rows in SQL; the dashboard tile
    # and the Live header read one of the two, never a count of their own.

    keys = {k.id: k for k in db.scalars(select(ApiKey)).all()}
    users = {u.id: u for u in db.scalars(select(User)).all()}
    org_id = db.scalar(select(Project.org_id).where(Project.id == project_id))

    def _handle(u: User | None) -> str | None:
        return handles.org_handle(db, u, org_id) if u is not None else None
    agent_stmt = select(Agent).where(Agent.project_id == project_id)
    if census is not None:
        agent_stmt = agent_stmt.where(Agent.id.in_([a["id"] for a in live]))
    agent_rows = {row.id: row for row in db.scalars(agent_stmt).all()}

    stored_ids = [h.get("stored_id") for a in live for h in (a.get("holdings") or []) if h.get("stored_id")]
    items: dict[str, Item] = {}
    if stored_ids:
        for it in db.scalars(select(Item).where(Item.id.in_(stored_ids))).all():
            items[it.id] = it
    # GRPH-P144: stage, bounces and escalation for every held ticket, in one batch.
    staged = stage_svc.for_items(db, list(items.values()))
    no_stage = {"stage": None, "blocked": False, "bounces": 0, "escalated": False}
    # GRPH-2937: PRD keys, line keys and question states for the same set, each batched, so
    # the read costs the same statements however many PRDs are held.
    prd_keys = _rendered_keys(db, Prd, "prd", {i.prd_id for i in items.values() if i.prd_id},
                              project_id)
    line_keys = _rendered_keys(db, Line, "line", {i.line_id for i in items.values() if i.line_id},
                               project_id)
    questions = waits_svc.question_states(db, list(items.values()))
    # GRPH-3119: the builder each held ticket records, read from `built_by` rather than
    # from who holds it now. A fleet builder hands off and exits, so at Review the only
    # holder on the board is its reviewer. One batched read, whether the builder is online,
    # offline or another project's agent.
    builders = _builders(db, {i.built_by for i in items.values() if i.built_by})

    # PRD-34 D6/D19: two statements for the whole board, never one per agent. The board
    # composes; it does not query the feed table itself (PRD-33 A12 extended, A16).
    calls = summary_fn(db, project_id, [a["id"] for a in live],
                       window_seconds=window, interval_seconds=interval)
    per_agent = calls.get("agents") or {}
    unattributed_by_key = calls.get("unattributed") or {}
    # PRD-35 D11/D19: one query for the whole board; an agent with none is `null`, not `[]`.
    delegations = delegation_svc.for_board(db, project_id,
                                           retention_days=calls_svc.retention_days())

    annotated: list[dict] = []
    for a in live:
        row = agent_rows.get(a["id"])
        key = keys.get(row.api_key_id) if row is not None and row.api_key_id else None
        user = users.get(key.user_id) if key is not None and key.user_id else None
        files = _files_for(a["id"], areas)
        holdings_in = a.get("holdings") or []
        holdings = [{
            "id": h.get("id"),
            "title": h.get("title"),
            "status": h.get("status"),
            "hold": h.get("hold", "build"),
            "phase": h.get("phase"),
            "phase_basis": h.get("phase_basis"),
            "pr": _holding_pr(items.get(h.get("stored_id"))),
            **staged.get(h.get("stored_id") or "", no_stage),
            # GRPH-2937: the room's queues sort in tracker order and group by PRD, with a
            # maintenance line for work that has none.
            **_holding_order(items.get(h.get("stored_id")), prd_keys, line_keys, questions),
            "builder": _holding_builder(items.get(h.get("stored_id")), builders),
        } for h in holdings_in]
        state = a.get("state") or "offline"
        # Quarantine is a verdict, not presence: it passes through the roster whatever the
        # clock says. Live counts by the shell badge's rule (`projects.badge_counts`: last
        # contact inside the TTL AND not quarantined), so a quarantined agent is never
        # online here, however recently it was heard from. It carries `quarantined` as a
        # separate marker so the verdict stays visible on the row.
        quarantined = state == "quarantined"
        if quarantined:
            state = "offline"
        # Only a BUILD lease speaks for files. A reviewer reserves no areas, so once the
        # roster started reporting review claims (GRPH-1001) an inclusive list would have
        # moved every reviewer from `idle` to `unreserved` and attributed the item's
        # touchpoints to it as declared files — a change of meaning smuggled in by a
        # change of visibility. The review hold still shows on the row.
        leased_in = [h for h in holdings_in if h.get("hold", "build") != "review"]
        file_state = _file_state(state, leased_in, files)
        if file_state == "unreserved":
            files = files + _declared_files(leased_in, items)
        # Reported files ride along whatever the lease state says; they are labelled and do
        # not change it (PRD-34 D7). Skip any path already shown as a lease.
        shown = {f["area"] for f in files}
        files = files + [f for f in _reported_files(row) if f["area"] not in shown]
        annotated.append({
            "id": a["id"],
            "key": a.get("key"),
            "label": a.get("label") or "",
            "role": a.get("active_role"),
            **stage_svc.agent_identity(row),
            "state": state,
            "quarantined": quarantined,
            "last_seen_at": a.get("last_seen_at"),
            "worktree": a.get("worktree"),
            "branch": a.get("branch"),
            "branch_orphaned": a.get("branch_orphaned"),
            "parent_agent_id": (row.parent_agent_id if row is not None else None)
                or a.get("parent_agent_id"),
            "file_state": file_state,
            "files": files,
            "holdings": holdings,
            # The feed summary (PRD-34 D6). `never` is a word, not a null; the reported
            # status is `unreported` until PR 2 gives heartbeat something to carry.
            **_call_fields(per_agent.get(a["id"])),
            **_status_fields(row, ttl=ttl),
            "delegations": delegations.get(a["id"]),
            "_user": _user_meta(user, _handle(user)),
            "_key_id": row.api_key_id if row is not None else None,
        })

    online_agents = sum(1 for a in annotated if _is_online(a["state"]))
    # "Working at a stage now": an online agent holding a ticket at that stage. Every online
    # agent is loaded (the scoped roster drops only offline ones), so this count is exact.
    stages = stage_svc.stage_counts({
        a["id"]: {h["stage"] for h in a["holdings"] if h.get("stage")}
        for a in annotated if _is_online(a["state"])})
    by_role_all = _by_role(annotated)
    online_by_role = _by_role([a for a in annotated if _is_online(a["state"])])

    groups: dict = {}
    for a in annotated:
        meta = a.pop("_user")
        a.pop("_key_id", None)
        uid = meta["user_id"]
        g = groups.get(uid)
        if g is None:
            g = {**meta, "online": 0, "total": 0, "agents": [],
                 "unattributed_calls": 0, "unattributed_by_key": []}
            groups[uid] = g
        g["agents"].append(a)
        g["total"] += 1
        if _is_online(a["state"]):
            g["online"] += 1

    # PRD-34 D3/D15: calls that named no agent are counted on the credential's owner, by
    # key name, so the operator knows which harness to fix. A key with such calls and NO
    # registered agent still gets a group — an empty roster with a non-zero count is the
    # honest picture of "this credential is calling but never registered".
    for key_id, n in unattributed_by_key.items():
        key = keys.get(key_id)
        user = users.get(key.user_id) if key is not None and key.user_id else None
        meta = _user_meta(user, _handle(user))
        uid = meta["user_id"]
        g = groups.get(uid)
        if g is None:
            g = {**meta, "online": 0, "total": 0, "agents": [],
                 "unattributed_calls": 0, "unattributed_by_key": []}
            groups[uid] = g
        g["unattributed_calls"] += int(n)
        g["unattributed_by_key"].append(
            {"key": (key.name if key is not None else None) or key_id, "calls": int(n)})
    if census is not None:
        # Replace the counts the loaded subset can give with the exact ones.
        for g in groups.values():
            g["online"] = g["total"] = 0
        by_role_census = {r: 0 for r in fleet_svc.ROLES}
        by_role_census[fleet_svc.ALL_IN_ONE] = 0
        total_agents = online_agents = 0
        online_by_role = {r: 0 for r in fleet_svc.ROLES}
        online_by_role[fleet_svc.ALL_IN_ONE] = 0
        for user_id, role, off, n in census["rows"]:
            user = users.get(user_id) if user_id else None
            meta = _user_meta(user, _handle(user))
            g = groups.get(meta["user_id"])
            if g is None:
                g = {**meta, "online": 0, "total": 0, "agents": [],
                     "unattributed_calls": 0, "unattributed_by_key": []}
                groups[meta["user_id"]] = g
            g["total"] += n
            total_agents += n
            role = fleet_svc._resolve_stored_role(role) or fleet_svc.ALL_IN_ONE
            if not off:
                g["online"] += n
                online_agents += n
                online_by_role[role] = online_by_role.get(role, 0) + n
            by_role_census[role] = by_role_census.get(role, 0) + n
    for g in groups.values():
        g["agents"] = _sort_agents(g["agents"])

    def user_sort_key(uid):
        if uid is None:
            return (2, "")
        if viewer_id and uid == viewer_id:
            return (0, "")
        return (1, (groups[uid]["label"] or "").lower())

    ordered_ids = sorted(groups.keys(), key=user_sort_key)
    user_counts = [
        {"user_id": groups[uid]["user_id"], "label": groups[uid]["label"],
         "online": groups[uid]["online"], "total": groups[uid]["total"]}
        for uid in ordered_ids
    ]
    unattributed_count = groups[None]["total"] if None in groups else 0
    if census is not None:
        by_role_all = by_role_census

    filt = (user_filter or "").strip() or None
    if filt == "unattributed":
        keep = [None] if None in groups else []
    elif filt:
        keep = [filt] if filt in groups else []
    else:
        keep = list(ordered_ids)

    remaining = cap
    users_out = []
    payload_agents = 0
    payload_online = 0
    for uid in keep:
        g = groups[uid]
        take = g["agents"][:max(remaining, 0)]
        remaining -= len(take)
        payload_agents += len(take)
        payload_online += sum(1 for a in take if _is_online(a["state"]))
        users_out.append({
            "user_id": g["user_id"],
            "label": g["label"],
            "initials": g["initials"],
            "color": g["color"],
            "online": g["online"],
            "total": g["total"],
            "unattributed_calls": g["unattributed_calls"],
            "unattributed_by_key": g["unattributed_by_key"],
            "agents": take,
        })
        if remaining <= 0:
            break

    return {
        "served_at": datetime.now(timezone.utc).isoformat(),
        "heartbeat_interval_seconds": fleet_svc.heartbeat_interval_seconds(),
        "presence_ttl_seconds": fleet_svc.presence_ttl_seconds(),
        "truncated": total_agents > payload_agents,
        "total_agents": total_agents,
        "online_agents": online_agents,
        "unattributed_count": unattributed_count,
        "by_role": by_role_all,
        # Online agents only; sums to `online_agents`. The Live header's role chips read it.
        "online_by_role": online_by_role,
        # True only when the cap left an online agent out of the payload.
        "online_truncated": sum(groups[uid]["online"] for uid in keep) > payload_online,
        "roles": list(fleet_svc.ROLES),
        "window_seconds": window,
        "retention_days": calls_svc.retention_days(),
        "users": users_out,
        "user_counts": user_counts,
        "stages": stages,
        # GRPH-2935. Each drain's last held set: why ready tickets were held back.
        "held": hold_svc.for_project(db, project_id),
        # GRPH-3121. The whole project's count: `user_filter` does not narrow it.
        "done_today": done_today(db, project_id),
    }


def linked_set(db: Session, project_id: str) -> dict[str, str]:
    """The Live filter's "one project and linked": project id -> direction.

    One project plus every project `project_links.list_touching()` returns for it, in
    either direction (GRPH-P144 Live data read). Links of links are NOT followed: A→B and
    B→C put B in A's set and never C — a project reached only that way has no room and no
    placeholder. A removed link is a fact about the past, not a link, so it adds nothing.
    `direction` is `self` for the home project, `out` when it links to the other, `in`
    when the other links to it, `both` when each links to the other.
    """
    from app.services import project_links as links_svc

    out: dict[str, str] = {project_id: "self"}
    for link in links_svc.list_touching(db, project_id):
        if link["removed_at"] is not None or link["consent"] != "live":
            continue
        other = link["to_project_id"] if link["direction"] == "out" else link["from_project_id"]
        if other == project_id:
            continue
        seen = out.get(other)
        out[other] = link["direction"] if seen in (None, link["direction"]) else "both"
    return out


#: Unheld tickets listed per stage in a room. The true total rides beside it (GRPH-3404).
UNHELD_CAP = 25
#: Statuses whose unheld tickets are listed. `backlog` is counted at its stage, never listed.
_UNHELD_LISTED = ("next", "in_progress", "review", "blocked")


#: `done`, `total`, latest change: what `_progress` reads, one aggregate.
_PROGRESS = (func.sum(case((Item.status == "done", 1), else_=0)), func.count(),
             func.max(Item.updated_at))


def _progress(done: int | None, total: int, latest: datetime | None) -> dict:
    if latest is not None and latest.tzinfo is None:  # SQLite hands back naive UTC
        latest = latest.replace(tzinfo=timezone.utc)
    return {"done": int(done or 0), "total": int(total),
            "last_activity_at": latest.isoformat() if latest else None}


def unheld_tickets(db: Session, project_id: str, held_keys: set[str],
                   *, cap: int = UNHELD_CAP) -> dict:
    """Tickets in `backlog`..`blocked` that no agent holds, for one room (GRPH-3404).

    `board()` draws a room from agents' holdings only, so a ticket waiting for a builder, a
    reviewer or a person had no row. This reads them in a fixed number of statements however
    many there are: one for the rows, one for the tag, then the batched stage, PRD, line and
    question reads over the capped list only. `held_keys` are the rendered keys the board
    already shows, so a held ticket is never also unheld.

    `totals[stage]` is `{total, backlog}`: every unheld ticket at the stage, and how many of
    those are backlog (counted, never listed). A stage with more listable tickets than `cap`
    lists the first `cap` in tracker order, so a capped list never reads as complete.
    """
    tag = db.scalar(select(Project.tag).where(Project.id == project_id))
    rows = db.scalars(
        select(Item).options(load_only(
            Item.id, Item.project_id, Item.number, Item.title, Item.status, Item.kind,
            Item.sort_order, Item.prd_id, Item.line_id, Item.blocker, Item.claimed_by,
            Item.review_claimed_by, Item.tags, Item.decision))
        .where(Item.project_id == project_id,
               Item.status.in_(("backlog", *_UNHELD_LISTED)))).all()
    cands = [(tagging.render(tag, "item", it.number), it) for it in rows]
    # A blocked ticket keeps the lease it was blocked under, which names no live holder;
    # every other status is unheld when nobody claims it. Held keys are the board's own.
    cands = [(k, it) for k, it in cands if k not in held_keys
             and (it.status == "blocked" or not (it.claimed_by or it.review_claimed_by))]
    staged = stage_svc.for_items(db, [it for _, it in cands])
    totals = {s: {"total": 0, "backlog": 0} for s in stage_svc.STAGES}
    by_stage: dict[str, list[tuple[str, Item]]] = {s: [] for s in stage_svc.STAGES}
    for k, it in cands:
        st = staged[it.id]["stage"]
        if st not in totals:
            continue
        totals[st]["total"] += 1
        if it.status == "backlog":
            totals[st]["backlog"] += 1
        else:
            by_stage[st].append((k, it))
    picked: list[tuple[str, Item]] = []
    for s in stage_svc.STAGES:
        by_stage[s].sort(key=lambda p: (p[1].sort_order or 0, p[1].number))
        picked.extend(by_stage[s][:cap])
    items = [it for _, it in picked]
    prd_keys = _rendered_keys(db, Prd, "prd", {i.prd_id for i in items if i.prd_id}, project_id)
    line_keys = _rendered_keys(db, Line, "line", {i.line_id for i in items if i.line_id},
                               project_id)
    questions = waits_svc.question_states(db, items)
    tickets = [{
        "id": k, "title": it.title, "status": it.status,
        "stage": staged[it.id]["stage"], "blocked": staged[it.id]["blocked"],
        **_holding_order(it, prd_keys, line_keys, questions),
    } for k, it in picked]
    return {"cap": cap, "tickets": tickets, "totals": totals}


def room_progress(db: Session, project_id: str, *, readable: set[str] | frozenset[str]) -> dict:
    """`{prds, maintenance}` for one room's lanes (GRPH-3514), in a fixed number of statements.

    A PRD is listed once when the room has a ticket of it in `backlog`..`blocked`, held or
    not. `done` and `total` are the Roadmap card's: every ticket carrying the PRD in the PRD's
    own project, `done` meaning `status == "done"`, whether or not it is on the board.
    A PRD whose project the caller cannot read is not named. `maintenance` is the same three
    figures over the project's line, and null when the room has no open fix on it.
    """
    open_rows = db.execute(
        select(Item.prd_id, Item.line_id).where(
            Item.project_id == project_id,
            Item.status.in_(("backlog", *_UNHELD_LISTED))).distinct()).all()
    prd_ids = {p for p, _ in open_rows if p}

    prds = []
    if prd_ids:
        found: dict[str, list] = {}
        for row in db.execute(
                select(Prd.id, Prd.number, Prd.title, Prd.project_id, Project.tag)
                .join(Project, Project.id == Prd.project_id).where(Prd.id.in_(prd_ids))):
            found.setdefault(row.id, []).append(row)
        chosen = []
        for rows in found.values():
            # A stored PRD id can be shared by two projects (GRPH-2537): as `_rendered_keys`.
            own = [r for r in rows if r.project_id == project_id]
            row = own[0] if own else rows[0] if len(rows) == 1 else None
            if row is not None and (row.project_id == project_id or row.project_id in readable):
                chosen.append(row)
        counts = {(owner, prd): figures for owner, prd, *figures in db.execute(
            select(Item.project_id, Item.prd_id, *_PROGRESS)
            .where(Item.prd_id.in_([r.id for r in chosen]),
                   Item.project_id.in_({r.project_id for r in chosen}))
            .group_by(Item.project_id, Item.prd_id))}
        prds = [{"key": tagging.render(r.tag, "prd", r.number), "title": r.title,
                 **_progress(*counts.get((r.project_id, r.id), (0, 0, None)))} for r in chosen]
        prds.sort(key=lambda p: (p["last_activity_at"] or "", p["key"]), reverse=True)

    maintenance = None
    if any(line for _, line in open_rows):
        maintenance = _progress(*db.execute(
            select(*_PROGRESS).where(Item.project_id == project_id,
                                     Item.line_id.is_not(None))).one())
    return {"prds": prds, "maintenance": maintenance}


def rooms(db: Session, project_id: str, *, readable: set[str] | frozenset[str],
          viewer_id: str | None = None, board_fn=None) -> dict:
    """One read for the Live rooms: the board of every project in `linked_set`.

    `readable` is the caller's readable project ids; a linked project outside it is
    dropped whole — no room, no name, no count — so the read never says a project the
    caller cannot see exists. The home project is the router's to check. Each room
    carries the same `board()` payload the single-project read returns, and the read
    carries the time it was taken.
    """
    compose = board_fn if board_fn is not None else board
    served_at = datetime.now(timezone.utc).isoformat()
    members = {pid: d for pid, d in linked_set(db, project_id).items()
               if pid == project_id or pid in readable}
    names = dict(db.execute(
        select(Project.id, Project.name).where(Project.id.in_(list(members)))).all())
    order = [project_id] + sorted((p for p in members if p != project_id and p in names),
                                  key=lambda p: ((names.get(p) or "").lower(), p))
    out = []
    for pid in order:
        board_out = compose(db, pid, viewer_id=viewer_id)
        out.append({
            "project_id": pid,
            "name": names.get(pid) or pid,
            "direction": members[pid],
            "board": board_out,
            # GRPH-3404: tickets nobody holds. Beside the board, not in it: `board()` is also
            # the agent board's read and is polled per room.
            "unheld": unheld_tickets(db, pid, {
                h.get("id") for u in board_out.get("users", []) for a in u.get("agents", [])
                for h in (a.get("holdings") or [])}),
            **room_progress(db, pid, readable=readable),
        })
    return {"served_at": served_at, "project_id": project_id, "rooms": out}
