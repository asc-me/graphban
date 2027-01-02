"""The unified triage feed (GRPH-1135 / PRD-60 D5): requests, blockers and collisions in one
per-project queue.

Each source is read by the function that already owns its snooze/decision rules —
`requests.is_untriaged`, `waits.triage_blockers`, `collision.triage` — so a row hidden there is
hidden here. This module only shapes and merges them.

An empty `rows` list must never read as "nothing waiting" when a source did not answer, so each
source is read inside its own guard and a failure is named in `failed_sources` while the other
kinds are still returned.
"""
# area: core
from __future__ import annotations

import logging
import re
import threading
import time
from contextlib import contextmanager
from functools import partial

from sqlalchemy import and_, func, or_, select
from sqlalchemy.orm import Session, defer

from app.models import FlowStage, Item, Request, User, utcnow
from app.services import alerts as alerts_svc
from app.services import collision as collision_svc
from app.services import duplicates as dup_svc
from app.services import items as items_svc
from app.services import keys
from app.services import prds as prds_svc
from app.services import prioritization as prio
from app.services import requests as req_svc
from app.services import rulings as rulings_svc

# PRD-47 S3: collision detail shows the risk in plain language, not a reorder hint.
_COLLISION_BLOCKED = (
    "the overlap is already held, so a second claim would be refused rather than queued"
)
_COLLISION_SERIALIZE = (
    "Running them together is what produces the conflict this check exists to predict."
)
from app.services import waits as waits_svc

logger = logging.getLogger("graphban.triage")

# The approved Triage design (GRPH-3344, DOC-358ca66147): the page opens on what a person
# can act on now, and the other views say why the rest is not that. `receipt` is the answered
# decision's own class — listed under All, counted in no view.
VIEWS = ("needs_you", "waiting", "no_reason", "all")
ROW_VIEWS = ("needs_you", "waiting", "no_reason", "receipt")
NEEDS_YOU_GROUPS = ("drain", "blocks", "questions", "other")
_GROUP_ORDER = {g: i for i, g in enumerate(NEEDS_YOU_GROUPS)}

#: A fact the server does not have is returned as not recorded — never a guess.
NOT_RECORDED = "Not recorded"
NO_AGENT = "No agent has worked on this"
NO_HOST = "Host not recorded"

#: The person's step a gate wait names (every `wait:` kind except decision, which is a question).
WAIT_STEP_WORDS = {"merge": "You do the merge",
                   "secret": "You provide the secret",  # nosec B105 — UI copy, not a credential
                   "access": "You grant the access", "deploy": "You do the deploy"}

#: Link types that record one ticket touching another. `code` and `tag` links name a code
#: node or a tag, not a ticket, so they are not "affects".
_AFFECT_LINK_TYPES = ("dependency", "semantic", "found_during", "fixes")


_PERSON_WORDS = re.compile(
    r"\b(a person|a human|the owner)\b", re.IGNORECASE)


def _names_a_person(item: Item) -> bool:
    """A blocked ticket whose own text or tag says a person has the next step (GRPH-3399):
    `refuse_unnamed_blocker` accepts a person's step written in words, with no `wait:` tag."""
    if any(str(t).lower() == "wait:human" for t in item.tags or []):
        return True
    return bool(_PERSON_WORDS.search(item.blocker or ""))


def _first_paragraph(text: object) -> str:
    for para in str(text or "").split("\n\n"):
        stripped = para.strip()
        if stripped:
            return stripped
    return ""


def _work_of(item: Item) -> str:
    """Type of work: on a PRD is feature, on a maintenance line is maintenance, else not filed."""
    if item.prd_id:
        return "feature"
    if item.line_id:
        return "maintenance"
    return "not_filed"


def _chain_end(ctx, item: Item):
    """The last unfinished ticket in the dependency chain below `item`, or None.

    At each hop the lowest-numbered unfinished dependency is named (the sort `_blocks_many`
    uses), so the answer does not depend on the order a link scan returned. A loop stops at
    the ticket it would revisit — the page never hangs on one (GRPH-3344)."""
    from app.services import prioritization as prio

    def first(ids):
        its = [i for i in (ctx.item(d) for d in ids) if i is not None]
        its.sort(key=lambda d: (d.number or 0, d.key))
        return its[0] if its else None

    cur = first(prio.blocked_by(ctx, item))
    seen = {item.id}
    while cur is not None:
        if cur.id in seen:
            break
        seen.add(cur.id)
        nxt = first(prio.blocked_by(ctx, cur))
        if nxt is None or nxt.id in seen:
            break  # a loop stops at the ticket before the revisit, never hangs
        cur = nxt
    return cur


def linked_component(db: Session, seed_ids, limit: int = 5000) -> set[str]:
    """Ids of every ticket reachable from `seed_ids` by ticket-to-ticket links, in either
    direction, seeds included (GRPH-3444).

    A change to one ticket moves the next step of whatever waits on it down a chain, and what
    is held up by whatever it waited on, so a direct-link read is not enough. One statement
    per level of the chain. A loop ends at the ticket already visited; `limit` bounds a
    pathological graph."""
    from sqlalchemy import or_

    from app.models import Link

    seen = {i for i in seed_ids if i}
    frontier = set(seen)
    while frontier and len(seen) < limit:
        nxt: set[str] = set()
        for a, b in db.execute(select(Link.a, Link.b).where(
                Link.type.in_(_AFFECT_LINK_TYPES),
                or_(Link.a.in_(frontier), Link.b.in_(frontier)))).all():
            for end in (a, b):
                if end not in seen:
                    nxt.add(end)
        seen |= nxt
        frontier = nxt
    return seen


def _outpost_of(agent, agent_id: str | None) -> tuple[str, dict | None]:
    """The outpost (the host the agent ran on) and the bot facts a row carries.

    The asking agent's for a question, otherwise the last builder's; it stays after the agent
    stops. No agent reads `No agent has worked on this`; an agent with no host reads
    `Host not recorded` (the approved design). `outpost_host` is the Outposts page's own rule."""
    from app.services import projects as projects_svc

    if not agent_id:
        return NO_AGENT, None
    caps = (agent.capabilities or {}) if agent is not None else {}
    host = projects_svc.outpost_host(caps.get("host"), agent.label if agent is not None else "")
    return (host or NO_HOST), {"id": agent_id, "vendor": str(caps.get("vendor") or ""),
                               "model": str(caps.get("model") or "")}


def outpost_agent_id(item: Item, asker: Item | None) -> str | None:
    """The agent whose host a row names, the one rule Triage and the sync record share: for a
    question, the holder or else the builder of the first ticket that waits on it (`asker`, the
    lowest-numbered unfinished dependant); the question ticket's own only when nothing waits
    on it. A plain ticket is its own."""
    who = asker if asker is not None else item
    return who.claimed_by or who.built_by


def first_dependant(dependants: list[Item]) -> Item | None:
    """The first unfinished ticket waiting on a question, by number then key (`_blocks_many`)."""
    return min(dependants, key=lambda t: (t.number or 0, t.key)) if dependants else None


def _agents_many(db: Session, ids) -> dict:
    from app.models import Agent

    wanted = {i for i in ids if i}
    if not wanted:
        return {}
    return {a.id: a for a in db.scalars(select(Agent).where(Agent.id.in_(wanted)))}


def _affects_many(db: Session, items: list[Item]) -> dict[str, list[Item]]:
    """The tickets each item is linked to by a recorded item-to-item link, in two statements.

    Only the other ends are read here; whether one is another PRD's ticket is judged at render
    against the row's own PRD. Ends that are no item (a code node, a tag, a deleted row) drop
    out. Sorted the way every other named list in the feed is, so a scan order cannot change
    what a row says."""
    from sqlalchemy import or_

    from app.models import Link

    ids = [it.id for it in items]
    if not ids:
        return {}
    idset = set(ids)
    ends: dict[str, set[str]] = {i: set() for i in ids}
    for a, b in db.execute(select(Link.a, Link.b).where(
            Link.type.in_(_AFFECT_LINK_TYPES),
            or_(Link.a.in_(ids), Link.b.in_(ids)))).all():
        if a in idset:
            ends[a].add(b)
        if b in idset:
            ends[b].add(a)
    by_id = {it.id: it for it in items}
    wanted = {e for s in ends.values() for e in s} - idset
    if wanted:
        from sqlalchemy.orm import selectinload

        by_id.update((it.id, it) for it in db.scalars(
            select(Item).options(selectinload(Item.project)).where(Item.id.in_(wanted))))
    out: dict[str, list[Item]] = {}
    for iid in ids:
        mine = [by_id[e] for e in ends[iid] if e in by_id and e != iid]
        if mine:
            mine.sort(key=lambda t: (t.number or 0, t.key))
            out[iid] = mine
    return out


@contextmanager
def _holding_prds(db: Session, prd_ids):
    """Let `get(Prd, id)` answer from the PRDs read here while the rows render — the
    registration `items.batched_row_lookups` makes, so a rendered `prd_key` is not a query
    per row. A stored PRD id may be shared by two projects, so the whole set per id is held."""
    from app.models import Prd

    prd_ids = {p for p in prd_ids if p}
    rows: dict[str, list] = {p: [] for p in prd_ids}
    if prd_ids:
        for prd in db.scalars(select(Prd).where(Prd.id.in_(prd_ids))):
            rows[prd.id].append(prd)
    complete = db.info.setdefault("gb_complete_ids", {})
    before = complete.get(Prd)
    merged = dict(before) if isinstance(before, dict) else {}
    merged.update(rows)
    if before is None or isinstance(before, dict):
        complete[Prd] = merged
    try:
        yield rows
    finally:
        if before is None:
            complete.pop(Prd, None)
        else:
            complete[Prd] = before

# GRPH-1529 (P75 D5): an answered decision stays on the feed this long, saying who answered
# and whether a drain will pick its ticket up. After that it is history, in the tracker.
ANSWERED_WINDOW_SECONDS = 24 * 3600


def _aware(dt):
    return req_svc._aware(dt)


def _age(dt, now) -> int:
    dt = _aware(dt)
    return max(0, int((now - dt).total_seconds())) if dt else 0


def _source(req: Request) -> str:
    """Where the report came from. An explicit `meta.source` wins; otherwise a page URL means
    the in-app widget and its absence the public form."""
    declared = (req.meta or {}).get("source")
    if declared:
        return str(declared)
    return "In-app widget" if req.source_url else "Public form"


def _request_rows(db: Session, project_id: str, now) -> list[dict]:
    rows = []
    waiting = [r for r in req_svc.list_requests(db, project_id=project_id)
               if req_svc.is_untriaged(r)]
    # One read and one embedding of the corpus for the whole queue (GRPH-2152). Per request,
    # `find_duplicates` and `best_prd_for_request` re-read and re-embedded every request, item
    # and PRD section in the project: 109 waiting rows against 2,017 items was ~8 s on the box
    # (and 135 s, 696k statements, on SQLite at that size). Same hits, same order.
    dups = dup_svc.find_duplicates_many(db, waiting, project_id=project_id, top_k=1)
    prds = prds_svc.best_prd_for_requests(db, waiting)
    for req in waiting:
        hits = dups.get(req.id) or []
        best = hits[0] if hits else None
        duplicate = None
        if best:
            if best["kind"] == "request":
                other = db.get(Request, best["id"])
                status = other.status if other is not None else ""
            else:
                status = best.get("status", "")
            duplicate = {"id": best["id"], "title": best["title"], "score": best["score"],
                         "status": status}
        row = {
            "id": req.key, "kind": req.type, "title": req.title,
            "age_seconds": _age(req.created_at, now),
            "by": req.by, "votes": req.votes, "source": _source(req), "body": req.detail,
            "paths": [], "duplicate": duplicate,
            # An untriaged request is a person's to act on (GRPH-3344). It is not filed work
            # yet, and no agent has worked on it.
            "view": "needs_you", "group": "other", "rank_reason": "needs triage",
            "next_step": "You accept or decline this request",
            "issue": _first_paragraph(req.detail) or NOT_RECORDED,
            "work": "not_filed", "prd": None, "affects": [], "holds_up": [],
            "outpost": NO_AGENT, "agent": None,
        }
        # Omitted rather than null when nothing fits (or the embedder is down): the field is
        # advisory and its absence must not read as a verdict.
        prd = prds.get(req.id)
        if prd:
            row["suggested_prd"] = {"id": prd["prd_id"], "score": prd["score"]}
        rows.append(row)
    return rows


def _nobody_alerted(db: Session, item: Item) -> bool:
    """The wait (or a wait this ticket depends on) was handed off with no one to alert."""
    return item.id in _nobody_alerted_many(db, [item])


def _nobody_alerted_many(db: Session, items: list[Item]) -> set[str]:
    """`_nobody_alerted` for a whole list, in two statements whatever its length (GRPH-1901).

    One query for the list's dependency edges, one for the dependencies. Returns the ids that
    read True; an id absent from the set is the same answer as the single-item read returning
    False, which is why the caller reads membership and not a lookup that could miss.
    """
    from sqlalchemy import select

    from app.models import Link

    alerted: set[str] = set()
    need: list[str] = []
    for item in items:
        if (item.decision or {}).get("nobody_alerted"):
            alerted.add(item.id)
        else:
            need.append(item.id)
    if not need:
        return alerted

    dep_ids: dict[str, list[str]] = {iid: [] for iid in need}
    for a, b in db.execute(select(Link.a, Link.b).where(
            Link.type == "dependency", Link.a.in_(need))).all():
        if b not in dep_ids[a]:
            dep_ids[a].append(b)
    wanted = {b for ids in dep_ids.values() for b in ids}
    deps = {d.id: d for d in db.scalars(select(Item).where(Item.id.in_(wanted)))} if wanted else {}
    for iid in need:
        for dep in (deps.get(d) for d in dep_ids[iid]):
            if dep is not None and (dep.decision or {}).get("nobody_alerted") and not (
                    dep.decision or {}).get("answer"):
                alerted.add(iid)
                break
    return alerted


def _is_open_question(dep: Item) -> bool:
    """A decision wait still waiting for its answer."""
    return bool(dep.decision) and not (dep.decision or {}).get("answer") and dep.status != "done"


def _blocks(db: Session, wait: Item) -> dict:
    """The ticket that depends on this wait (GRPH-1571): first by key, plus how many more."""
    return _blocks_many(db, [wait])[0].get(wait.id) or {}


def _blocks_many(db: Session, waits: list[Item]) -> tuple[dict[str, dict], dict[str, Item]]:
    """`_blocks` for a whole list, keyed by wait id (GRPH-1901).

    Each entry carries `holds_up` — every unfinished dependant with its status (GRPH-3344).
    The second map names the first such Item for the holder rule: a question with no PRD
    of its own is about the asking ticket's. Waits with no unfinished dependants are absent.
    """
    dependants = alerts_svc.unfinished_dependants(db, [w.id for w in waits])
    out: dict[str, dict] = {}
    firsts: dict[str, Item] = {}
    for wid, mine in dependants.items():
        mine.sort(key=lambda t: (t.number or 0, t.key))
        row = {"blocks": {"id": mine[0].key, "title": mine[0].title},
               "holds_up": [{"id": t.key, "title": t.title, "status": t.status} for t in mine]}
        if len(mine) > 1:
            row["blocks_more"] = len(mine) - 1
        out[wid] = row
        firsts[wid] = mine[0]
    return out, firsts


def _blocker_rows(db: Session, project_id: str, now) -> list[dict]:
    # Open items only (GRPH-3063): every row is an open item, and `blocked_by` answers the same
    # for one without the project's finished items — a finished same-project dependency blocks
    # nothing either way (GRPH-2970). Building thousands of finished items was most of the read.
    ctx = prio.context(db, project_id, open_only=True)
    # `triage_blockers` renders `it.key` for items it read with the same `list_items(project_id)`
    # call `ctx` made, so a row's item is a key lookup rather than a resolve and a get of its own
    # (GRPH-1901). Holding `ctx` for the whole render is what makes that safe: the identity map
    # keeps objects weakly, and it is the render's own `item.key` reads that would otherwise
    # re-query the project every row.
    by_key = {it.key: it for it in ctx.items}
    found = [(b, by_key[b["id"]]) for b in waits_svc.triage_blockers(
        db, project_id, include_open_questions=True) if b["id"] in by_key]
    items = [it for _, it in found]
    # The lookups a blocked row used to make on its own — its wait state, whether anyone was
    # alerted, what it blocks and holds up, what it affects, its PRD and its agent — are read
    # once for the whole list inside the batch, so the statement count is what the shortest feed
    # costs and not what the longest one does (GRPH-1901, GRPH-3344).
    with waits_svc.batched(db, items):
        states = {it.id: waits_svc.question_state(db, it) for it in items}
        alerted = _nobody_alerted_many(db, [it for it in items if states[it.id]])
        blocks, first_dep = _blocks_many(db, items)
        ruling_rows = rulings_svc.rows_for(db, [it for b, it in found if b.get("decision")])
        affects = _affects_many(db, items)
        # A wait with no PRD or line of its own is about the asking ticket's work (the holder
        # rule `alerts.wait_holder` uses); a plain ticket is its own holder.
        holders: dict[str, Item] = {}
        for b, item in found:
            is_wait = bool(b.get("decision")) or bool(waits_svc.wait_tags_on(item))
            holders[item.id] = item if not is_wait else (
                alerts_svc.wait_holder(item, first_dep.get(item.id)) or item)
        agent_ids = []
        for b, item in found:
            asker = first_dep.get(item.id) if b.get("decision") else None
            agent_ids.append(outpost_agent_id(item, asker))
        agents = _agents_many(db, agent_ids)
        prd_ids = {h.prd_id for h in holders.values()} | {
            o.prd_id for ends in affects.values() for o in ends}
        # One drain read for the project, never one per distinct PRD (GRPH-3344).
        # `drain_status` itself re-reads the project's agents and scheduled services, so a
        # cache keyed by PRD still grew two statements for every PRD a Needs-you row named.
        from app.services import fleet as fleet_svc

        drain_cache = fleet_svc.drain_status_many(
            db, project_id, {h.prd_id for h in holders.values()})

        def drain_of(prd_id: str | None) -> str:
            if prd_id not in drain_cache:
                drain_cache.update(
                    fleet_svc.drain_status_many(db, project_id, [prd_id]))
            return drain_cache[prd_id]

        with _holding_prds(db, prd_ids):
            rows = []
            for (b, item), agent_id in zip(found, agent_ids):
                # One row per question: a ticket held only by decision waits is represented by
                # the wait's row, which names it. One that also waits on something else keeps
                # its row.
                questions: list[Item] = []
                others = 0
                if not b.get("decision"):
                    for d in (ctx.item(i) for i in prio.blocked_by(ctx, item)):
                        if d is None:
                            continue
                        if _is_open_question(d):
                            questions.append(d)
                        else:
                            others += 1
                    if questions and not others:
                        continue
                row = {
                    "id": item.key, "kind": "blocker", "title": item.title,
                    "age_seconds": _age(item.created_at, now),
                    "owner": item.claimed_by, "blocked_seconds": _age(item.updated_at, now),
                    "reason": item.blocker or "", "paths": list(item.touchpoints or []),
                }
                qs = states[item.id]
                if qs:
                    row["question_state"] = qs
                if qs and item.id in alerted:
                    row["nobody_alerted"] = True
                if questions:
                    questions.sort(key=lambda q: (q.number or 0, q.key))
                    row["also_questions"] = [
                        {"id": q.key, "question": (q.decision or {}).get("question") or q.title}
                        for q in questions]
                held = blocks.get(item.id) or {}
                row["holds_up"] = held.get("holds_up") or []
                if b.get("decision"):
                    row["decision"] = {"question": b["decision"]["question"],
                                       "options": b["decision"]["options"]}
                    # GRPH-3347: who asked and what they ran on, the same read the item gives, so
                    # the row can say "not recorded" rather than leave the asker blank.
                    row["decision"].update(waits_svc.asker_read(item.decision or {}))
                    # GRPH-3345: the issue and the asker's own recommendation, when filed.
                    d3345 = waits_svc.decision_dict(item) or {}
                    for k3345 in ("issue", "asker_recommendation"):
                        if k3345 in d3345:
                            row["decision"][k3345] = d3345[k3345]
                    # GRPH-3111: this version's recommendation (a bare stub while it is to be
                    # answered first), the arbiter's tries and why it left the question to a
                    # person.
                    row["decision"].update(rulings_svc.current_for_person(db, item, ruling_rows.get(item.id)))
                    row.update({k: v for k, v in held.items() if k != "holds_up"})
                else:
                    deps = [d for d in (ctx.item(i) for i in prio.blocked_by(ctx, item)) if d]
                    if deps:
                        # `ctx.deps` is appended in the order an unsorted Link scan returns, so
                        # "the first dependency" was whichever row the engine happened to hand
                        # back: the same graph could name a different one under another plan, on
                        # another server, or after a restored dump. Sorted the way `_blocks_many`
                        # and `questions` here already are (GRPH-1923).
                        deps.sort(key=lambda d: (d.number or 0, d.key))
                        row["waiting_on"] = {"id": deps[0].key, "title": deps[0].title,
                                             "status": deps[0].status}
                row.update(_blocker_facts(
                    db, ctx, item, b, qs, holders[item.id], first_dep.get(item.id),
                    row["holds_up"], affects.get(item.id) or [], agents, agent_id, drain_of))
                rows.append(row)
    return rows


def _blocker_facts(db, ctx, item: Item, b: dict, qs: str | None, holder: Item,
                   asker: Item | None, holds_up: list[dict], linked: list[Item],
                   agents: dict, agent_id: str | None, drain_of) -> dict:
    """The approved design's facts for one blocked row: its view, group, rank reason, next
    step, type of work, PRD, affects, issue and outpost (GRPH-3344).

    Needs-you membership is the ONE rule the handoff names: a question handed to a person
    (`response_needed`), a `wait:` gate naming a person's step, and nothing else — a ticket
    blocked on other work or with only a written reason is not a person's to act on. The
    priority group is `alerts.impact_of`, the bell's own rule, never a second one."""
    is_decision = bool(b.get("decision"))
    human_step = waits_svc.is_human_wait(item) and not waits_svc.is_decision_wait(item)
    # A ticket whose state comes from a question it DEPENDS ON is blocked on other work: the
    # question's own row is the person's. Only the row's own handed question is needs-you.
    own_question = waits_svc.is_decision_wait(item) and qs == waits_svc.RESPONSE_NEEDED
    # GRPH-3399: a blocked ticket with no unfinished dependency whose blocker names a person.
    written_step = (not human_step and not is_decision and item.status == "blocked"
                    and not prio.blocked_by(ctx, item) and _names_a_person(item))
    human_step = human_step or written_step
    needs_you = own_question or human_step
    group = None
    if needs_you:
        view = "needs_you"
        if is_decision or human_step:
            # Only a question can hold up a drain. A person's step ranks by the tickets it blocks.
            # The drain read is `alerts.drain_for_rank`, the same helper the bell uses: a
            # holder with no PRD or line holds up no drain (GRPH-3399).
            drain = alerts_svc.drain_for_rank(holder, drain_of) if own_question else "unknown"
            impact = alerts_svc.impact_of(drain, bool(holds_up))
            group = {"drain_waiting": "drain", "blocks": "blocks"}.get(impact) \
                or ("questions" if is_decision else "other")
        else:
            group = "other"
        if is_decision:
            next_step = "You choose an answer"
        elif human_step:
            kinds = {t.split(":", 1)[1] for t in waits_svc.wait_tags_on(item)}
            next_step = next((WAIT_STEP_WORDS[k] for k in WAIT_STEP_WORDS if k in kinds),
                             (item.blocker or "").strip() or "Your step")
        else:
            next_step = NOT_RECORDED
    elif item.status == "blocked":
        has_reason = (bool(item.blocker) or bool(waits_svc.wait_tags_on(item))
                      or bool(prio.blocked_by(ctx, item)) or qs == waits_svc.CHECKING)
        view = "waiting" if has_reason else "no_reason"
        end = _chain_end(ctx, item)
        if end is not None:
            next_step = f"Waiting on {end.key}" + (
                ", which is also blocked" if end.status == "blocked" else "")
        elif qs == waits_svc.CHECKING:
            next_step = "An agent is checking context"
        else:
            next_step = (item.blocker or "").strip() or NOT_RECORDED
    else:
        # An open decision on an unblocked item, still Checking context: an agent is looking.
        view, next_step = "waiting", "An agent is checking context"
    if needs_you:
        if group == "drain":
            rank_reason = "holds up a drain"
        elif group == "blocks":
            n = len(holds_up)
            rank_reason = f"blocks {n} ticket{'s' if n != 1 else ''}"
        elif group == "questions":
            rank_reason = "a question for you"
        else:
            rank_reason = "your step" if human_step else NOT_RECORDED
    else:
        if view == "waiting":
            on_work = bool(prio.blocked_by(ctx, item)) or qs == waits_svc.CHECKING
            rank_reason = "waiting on other work" if on_work or not item.blocker else "reason written"
        else:
            rank_reason = "no reason recorded"
    if is_decision:
        issue = str((item.decision or {}).get("issue") or "").strip()
        if not issue:
            issue = _first_paragraph((asker or item).description)
    else:
        issue = _first_paragraph(item.description)
    prd = None
    if holder.prd_id:
        from app.models import Prd

        complete = db.info.get("gb_complete_ids", {}).get(Prd) or {}
        candidates = complete.get(holder.prd_id) or []
        same = [p for p in candidates if p.project_id == holder.project_id]
        p = (same or candidates or [None])[0]
        prd = {"id": holder.prd_key, "title": p.title if p is not None else None}
    affects = [{"id": o.key, "title": o.title, "prd": o.prd_key}
               for o in linked if o.prd_id and o.prd_id != holder.prd_id]
    outpost, agent = _outpost_of(agents.get(agent_id), agent_id)
    out = {"view": view, "rank_reason": rank_reason, "next_step": next_step,
           "issue": issue or NOT_RECORDED, "work": _work_of(holder), "prd": prd,
           "outpost": outpost, "agent": agent}
    if group is not None:
        out["group"] = group
    if affects:
        out["affects"] = affects
    return out


def _answered_rows(db: Session, project_id: str, now) -> list[dict]:
    """Decision waits answered inside the window: who answered (a person, or an agent from a
    source with its quote) and the drain note for the PRD the answer unblocks."""
    from datetime import timedelta

    from sqlalchemy import select

    since = now - timedelta(seconds=ANSWERED_WINDOW_SECONDS)
    waits = list(db.scalars(select(Item).where(
        Item.project_id == project_id, Item.status == "done",
        Item.decision.is_not(None)).order_by(Item.done_at.desc()).limit(200)))
    agents = _agents_many(db, [(w.claimed_by or w.built_by) for w in waits])
    rows = []
    for wait in waits:
        answer = (wait.decision or {}).get("answer")
        if not answer:
            continue
        # A negotiation question closed because the turn was taken or the link stopped
        # stores a system answer so the completion gate can mark it done. That is not a
        # person answering, so it is not an answered receipt.
        if answer.get("closed"):
            continue
        at = _aware(wait.done_at) or now
        if at < since:
            continue
        src = answer.get("source") or None
        by = answer.get("by") or {}
        aid = wait.claimed_by or wait.built_by
        outpost, agent = _outpost_of(agents.get(aid), aid)
        prd = None
        if wait.prd_id:
            from app.models import Prd

            p = db.get(Prd, wait.prd_id)
            prd = {"id": wait.prd_key, "title": p.title if p is not None else None}
        rows.append({
            "id": wait.key, "kind": "answered", "title": wait.title,
            "age_seconds": _age(at, now), "paths": [],
            "question": (wait.decision or {}).get("question") or wait.title,
            "answer": answer.get("choice") or answer.get("text") or "",
            "by": {"agent": by.get("agent"), "user": by.get("user") or None},
            "source": {"kind": src.get("kind"), "ref": src.get("ref")} if src else None,
            "quote": src.get("quote") if src else None,
            "answered_by": waits_svc.answered_by_line(answer),
            "drain": waits_svc.drain_note(db, wait),
            # GRPH-3111: the recommendation, shown now the question is answered.
            "rulings": rulings_svc.for_answered(db, wait),
            # A receipt, not work (GRPH-3344): listed under All, counted in no view.
            "view": "receipt", "rank_reason": "answered", "next_step": "Answered",
            "issue": (wait.decision or {}).get("question") or wait.title,
            "work": _work_of(wait), "prd": prd,
            "affects": [], "outpost": outpost, "agent": agent,
            **_blocks(db, wait),
        })
    return rows


def _collision_rows(db: Session, project_id: str, now) -> list[dict]:
    clusters = collision_svc.triage(db, project_id)
    # The items the clusters name, without their bodies (GRPH-3063). Reading the whole
    # project here, evidence and all, was most of what a missed held count cost on a project
    # of thousands of finished items, and a row renders none of it. Clusters are drawn from
    # open work, so the open items answer them; a named id that is not one is read by id,
    # rather than every member going into one IN list psycopg spends a third of a second
    # parsing.
    named = {i for c in clusters for i in c["items"]}
    by_id: dict[str, Item] = {}
    if named:
        light = (defer(Item.evidence), defer(Item.description), defer(Item.bounce_reason))
        by_id = {it.id: it for it in db.scalars(select(Item).options(*light).where(
            Item.project_id == project_id, Item.status != "done")) if it.id in named}
        rest = named - by_id.keys()
        if rest:
            by_id.update((it.id, it) for it in db.scalars(select(Item).options(*light).where(
                Item.project_id == project_id, Item.id.in_(rest))))
    clusters = [(c, sorted((by_id[i] for i in c["items"] if i in by_id),
                           key=lambda it: (it.sort_order, it.number or 0))) for c in clusters]
    clusters = [(c, m) for c, m in clusters if len(m) >= 2]
    agents = _agents_many(db, [(m[0].claimed_by or m[0].built_by) for _, m in clusters])
    rows = []
    for c, members in clusters:
        # `blocked`: someone already holds a member, so the rest cannot simply be reordered.
        held = any(m.status in ("in_progress", "review") for m in members)
        risk = "blocked" if held else "serialize"
        outpost, agent = _outpost_of(
            agents.get(members[0].claimed_by or members[0].built_by),
            members[0].claimed_by or members[0].built_by)
        rows.append({
            # Stable while the member set is unchanged; frozen ids, so a retag keeps it.
            "id": "col:" + collision_svc.member_key(c["items"]),
            "kind": "collision", "title": f"{len(members)} items touch the same code",
            "age_seconds": max(_age(m.created_at, now) for m in members),
            "risk": risk,
            "predicted": c["predicted"],
            "members": [{"id": m.key, "title": m.title, "owner": m.claimed_by,
                         "status": m.status} for m in members],
            "paths": c["areas"],
            "recommendation": _COLLISION_BLOCKED if held else _COLLISION_SERIALIZE,
            # A collision is a person's to decide (GRPH-3344); the cluster itself is not
            # filed work. Its outpost is the first member's agent's host.
            "view": "needs_you", "group": "other",
            "rank_reason": "needs a decision on the overlap",
            "next_step": "You decide how these run",
            "issue": f"{len(members)} items touch the same code",
            "work": "not_filed", "prd": None, "affects": [], "holds_up": [],
            "outpost": outpost, "agent": agent,
        })
    return rows


def _prd_link_rows(db: Session, project_id: str, now, user: User | None = None) -> list[dict]:
    """Pending PRD-link requests addressed to this project (GRPH-2668): the receiving
    project's Triage is the inbox for a request, not only the org's Link oversight page.
    Read straight off the pending `PrdLink`, so accepting or declining it removes the row
    with no second write to keep in step.

    `can_decide` is whether `user` may accept or decline: write access on the receiving
    project, the test Link oversight and the decide routes use (GRPH-2810). No user, no."""
    from app.models import Prd, PrdLink
    from app.services import oversight as oversight_svc

    links = db.scalars(select(PrdLink).where(
        PrdLink.project_b_id == project_id, PrdLink.status == "pending")
        .order_by(PrdLink.created_at, PrdLink.id)).all()
    can_decide = bool(links) and user is not None \
        and project_id in oversight_svc.caller_for(db, user).writable
    agents = _agents_many(db, [link.requested_by for link in links])
    rows = []
    for link in links:
        pa, pb = db.get(Prd, link.prd_a_id), db.get(Prd, link.prd_b_id)
        # `requested_by` may be a person's handle, not an agent id: only a recorded agent
        # gives an outpost; a person's request reads "No agent has worked on this".
        aid = link.requested_by if link.requested_by in agents else None
        outpost, agent = _outpost_of(agents.get(aid), aid)
        rows.append({
            "id": link.id, "kind": "prd_link",
            "title": f"PRD link request: {link.reason}",
            "age_seconds": _age(link.created_at, now),
            "by": link.requested_by, "reason": link.reason, "paths": [],
            # The requesting PRD is named by key only: a pending link shares no title
            # (services.links.render_prd_link). The receiving side is the viewer's own.
            "from": {"id": pa.key if pa is not None else link.prd_a_id},
            "to": {"id": pb.key if pb is not None else link.prd_b_id,
                   "title": pb.title if pb is not None else None},
            "can_decide": can_decide,
            # A link request is a person's to decide (GRPH-3344).
            "view": "needs_you", "group": "other", "rank_reason": "a link to decide",
            "next_step": "You accept or decline the link",
            "issue": link.reason or NOT_RECORDED,
            "work": "not_filed",
            "prd": {"id": pb.key if pb is not None else link.prd_b_id,
                    "title": pb.title if pb is not None else None},
            "affects": [], "holds_up": [],
            "outpost": outpost, "agent": agent,
        })
    return rows


def _pending_link_count(db: Session, project_id: str) -> int:
    """The Triage row count for pending link requests, as one COUNT (GRPH-2668)."""
    from app.models import PrdLink

    return db.scalar(select(func.count()).select_from(PrdLink).where(
        PrdLink.project_b_id == project_id, PrdLink.status == "pending")) or 0


# Same sentence the Project links panel uses for what an outgoing link grants (GRPH-3496).
PROJECT_LINK_ALLOWS = (
    "An outgoing link lets this project's agents read the other project, "
    "file items there, and add a dependency from their own item."
)


def _pending_on(project_id: str):
    """A link request whose owner of `project_id` has not yet agreed (GRPH-3740)."""
    from app.models import ProjectLink

    return or_(
        and_(ProjectLink.to_project_id == project_id, ProjectLink.agreed_at.is_(None)),
        and_(ProjectLink.from_project_id == project_id, ProjectLink.from_agreed_at.is_(None)))


def _project_link_rows(db: Session, project_id: str, now, user: User | None = None) -> list[dict]:
    """Pending project-link requests addressed to this project (GRPH-3496).

    The owner sees the request where questions for them already appear. Read
    straight off `ProjectLink` with `consent == requested` and no `removed_at`,
    so accepting or declining removes the row with no second write.

    `can_decide` is whether `user` is the signed-in owner of this project. A key
    or a writer is not. No user, no."""
    from app.models import Project, ProjectLink
    from app.security import authz

    links = db.scalars(select(ProjectLink).where(
        _pending_on(project_id),
        ProjectLink.consent == "requested",
        ProjectLink.removed_at.is_(None),
    ).order_by(ProjectLink.created_at, ProjectLink.id)).all()
    can_decide = bool(links) and user is not None \
        and authz.project_role(db, user.id, project_id) == "owner"
    agents = _agents_many(db, [link.created_by_agent_id for link in links if link.created_by_agent_id])
    rows = []
    for link in links:
        src, dst = db.get(Project, link.from_project_id), db.get(Project, link.to_project_id)
        aid = link.created_by_agent_id
        outpost, agent = _outpost_of(agents.get(aid), aid)
        by = link.created_by_agent_id or link.created_by_user_id or link.created_by_key_id or ""
        src_name = src.name if src is not None else link.from_project_id
        rows.append({
            "id": link.id, "kind": "project_link",
            "title": f"Project link request from {src_name}",
            "age_seconds": _age(link.created_at, now),
            "by": by, "reason": PROJECT_LINK_ALLOWS, "paths": [],
            "from": {"id": link.from_project_id, "name": src.name if src is not None else None},
            "to": {"id": link.to_project_id, "name": dst.name if dst is not None else None},
            "can_decide": can_decide,
            # GRPH-3667: what the asker wants, each direction; the owner may trim it.
            "forward_actions": list(link.forward_actions or []),
            "back_actions": list(link.back_actions or []),
            "agree_contract": bool(link.agree_contract is None or link.agree_contract),
            "view": "needs_you", "group": "other", "rank_reason": "a link to decide",
            "next_step": "You accept or decline the link",
            "issue": PROJECT_LINK_ALLOWS,
            "work": "not_filed", "prd": None,
            "affects": [], "holds_up": [],
            "outpost": outpost, "agent": agent,
        })
    return rows


def _signing_rows(db: Session, project_id: str, now, user: User | None = None) -> list[dict]:
    """A row for each contract ready to sign that this project has not signed (GRPH-3673).

    Read off the negotiation and its standing signatures, so signing or any change to the
    contract (which clears them and reopens it) removes the row with no second write."""
    from app.models import Project, ProjectLink
    from app.security import authz
    from app.services import contract_signing

    can_decide = user is not None and authz.project_role(db, user.id, project_id) == "owner"
    rows = []
    for neg in contract_signing.needing_signature(db, project_id):
        link = db.get(ProjectLink, neg.link_id)
        src, dst = db.get(Project, link.from_project_id), db.get(Project, link.to_project_id)
        rows.append({
            "id": neg.id, "kind": "contract_signature",
            "title": f"Sign the contract between {src.name if src else link.from_project_id}"
                     f" and {dst.name if dst else link.to_project_id}",
            "age_seconds": _age(neg.updated_at, now),
            "by": "", "reason": "Both sides agreed the clauses; an owner of each project signs",
            "paths": [], "link_id": link.id,
            "from": {"id": link.from_project_id, "name": src.name if src else None},
            "to": {"id": link.to_project_id, "name": dst.name if dst else None},
            "can_decide": can_decide,
            "view": "needs_you", "group": "other", "rank_reason": "a contract to sign",
            "next_step": "You sign the contract or send it back with a note",
            "issue": "A contract needs your signature",
            "work": "not_filed", "prd": None, "affects": [], "holds_up": [],
            "outpost": None, "agent": None,
        })
    return rows


def _negotiation_question_rows(db: Session, project_id: str, now) -> list[dict]:
    """The clause question a contract negotiation asked in the linking project, shown here
    when this project is the linked one (GRPH-3671). The linking project's own Triage lists
    the same item as a question, so there is one question and one row in each project."""
    from app.models import Project
    from app.services import negotiation_questions as nq

    rows = []
    for item in nq.for_project(db, project_id):
        info = item.decision["negotiation"]
        if info["from_project_id"] == project_id:
            continue
        src = db.get(Project, info["from_project_id"])
        failed = info.get("cause") == "agent_failed"
        rows.append({
            "id": item.key, "kind": "negotiation_question",
            "title": item.title, "age_seconds": _age(item.created_at, now),
            "by": "", "reason": item.description or "", "paths": [],
            "question": item.decision.get("question"),
            "options": list(item.decision.get("options") or []),
            "link_id": info.get("link_id"),
            "negotiation_id": info["id"], "clause_id": info["clause_id"],
            "cause": info["cause"], "action": info.get("action"), "prd_conflict": info.get("prd"),
            "from": {"id": info["from_project_id"], "name": src.name if src else None},
            "to": {"id": project_id},
            "can_decide": False,
            "view": "needs_you", "group": "other",
            "rank_reason": ("a negotiation turn to retry" if failed
                            else "a contract clause to decide"),
            "next_step": ("An owner of either project answers Try again on the link"
                          if failed else
                          "A person answers the question in the linking project"),
            "issue": item.title, "work": "not_filed", "prd": None,
            "affects": [], "holds_up": [], "outpost": None, "agent": None,
        })
    return rows


def _pending_signing_count(db: Session, project_id: str) -> int:
    from app.services import contract_signing

    return len(contract_signing.needing_signature(db, project_id))


def _pending_project_link_count(db: Session, project_id: str) -> int:
    """The Triage row count for pending project-link requests, as one COUNT (GRPH-3496)."""
    from app.models import ProjectLink

    return db.scalar(select(func.count()).select_from(ProjectLink).where(
        _pending_on(project_id),
        ProjectLink.consent == "requested",
        ProjectLink.removed_at.is_(None))) or 0


def _row_order(r: dict) -> tuple:
    """The approved design's order (GRPH-3344): Needs you first, grouped HOLDING UP A DRAIN,
    HOLDING UP OTHER WORK (most tickets first), OTHER QUESTIONS, EVERYTHING ELSE FOR YOU,
    oldest first within a group; then Waiting on other work (longest blocked first), then
    No reason recorded (oldest first); answered receipts last, newest first."""
    view = r.get("view")
    if view == "needs_you":
        g = _GROUP_ORDER.get(r.get("group"), len(NEEDS_YOU_GROUPS))
        return (0, g, -len(r.get("holds_up") or []) if g == 1 else 0, -r["age_seconds"])
    if view == "waiting":
        return (1, 0, 0, -r.get("blocked_seconds", r["age_seconds"]))
    if view == "no_reason":
        return (2, 0, 0, -r["age_seconds"])
    return (3, 0, 0, r["age_seconds"])


def _blocked_by_log(events: list):
    """When the audit log says the ticket last moved INTO `blocked`, or None.

    `mcp_server._audit_tool` stamps `meta.status` on every item write whose result carries
    evidence, so an edit of a blocked ticket logs another `blocked` row. Only the first
    `blocked` row after the latest row with another status is the change. A `meta.status`
    that is no item status (a refusal's HTTP code) says nothing about the ticket."""
    entered = None
    for e in sorted((e for e in events if e.ts), key=lambda e: (_aware(e.ts), e.id or 0)):
        status = (e.meta or {}).get("status")
        if status not in items_svc.STATUSES:
            continue
        if status != "blocked":
            entered = None
        elif entered is None:
            entered = _aware(e.ts)
    return entered


def _waiting_since(item: Item, events: list, entered=None):
    """When the ticket began waiting: the time its open question was asked, else the time of
    the status change that put it in `blocked`. None when neither is recorded. Never
    `updated_at`, and never the newest audit row that names `blocked`: an edit of the
    description must not move it (GRPH-3442).

    `entered` is the start of the ticket's open `blocked` stage (`flow_stages`), the one
    record every status write goes through. The audit log is read only when the ticket has
    no such row."""
    d = item.decision or {}
    if d.get("question") and not d.get("answer") and item.created_at is not None:
        return _aware(item.created_at)
    if item.status == "blocked":
        return _aware(entered) if entered is not None else _blocked_by_log(events)
    return None


def _blocked_stage_starts(db: Session, project_id: str) -> dict[str, object]:
    """Item id -> when its open `blocked` stage began, for the whole project in one read."""
    from app.services import flow_stages

    return dict(db.execute(
        select(FlowStage.item_id, func.max(FlowStage.started_at))
        .where(FlowStage.project_id == project_id, FlowStage.stage == flow_stages.BLOCKED,
               FlowStage.ended_at.is_(None))
        .group_by(FlowStage.item_id)).all())


def sync_facts(db: Session, project_id: str, items: list[Item],
               events: dict[str, list] | None = None) -> dict[str, dict]:
    """The `triage` facts the team sync sends for each open item, keyed by item id (GRPH-3442).

    `view` and `next_step` are the Triage feed's own, read from `_blocker_rows` (which uses
    `_blocker_facts`, `_chain_end`, `_work_of` and `_affects_many`) once for the whole call. A
    ticket Triage does not list has no `view`. No `next_step` where Triage says "Not recorded".
    `work` and `holds_up` go for every open ticket; `holds_up` is `[]` only after looking.
    `since` is a datetime, left out when not recorded. The number of reads does not depend on
    how many items are passed."""
    listed = {r["id"]: r for r in _blocker_rows(db, project_id, utcnow())}
    open_items = [it for it in items if it.status != "done"]
    rest = [it for it in open_items if it.key not in listed]
    held = _blocks_many(db, rest)[0] if rest else {}
    entered = _blocked_stage_starts(db, project_id)
    out: dict[str, dict] = {}
    for it in open_items:
        row = listed.get(it.key)
        if row is not None:
            facts = {"view": row["view"], "work": row["work"],
                     "holds_up": list(row.get("holds_up") or [])}
            if row.get("next_step") and row["next_step"] != NOT_RECORDED:
                facts["next_step"] = row["next_step"]
        else:
            facts = {"work": _work_of(it),
                     "holds_up": list((held.get(it.id) or {}).get("holds_up") or [])}
        evs = [e for ident in {it.id, it.key} for e in (events or {}).get(ident, [])]
        since = _waiting_since(it, evs, entered.get(it.id))
        if since is not None:
            facts["since"] = since
        out[it.id] = facts
    return out


def feed(db: Session, project_id: str, user: User | None = None) -> dict:
    """Every source's rows, merged. `user` is the viewer, read only for what they may decide."""
    now = utcnow()
    rows: list[dict] = []
    failed: list[str] = []
    for name, fn in (("requests", _request_rows), ("blockers", _blocker_rows),
                     ("collisions", _collision_rows), ("prd_links", partial(_prd_link_rows, user=user)),
                     ("project_links", partial(_project_link_rows, user=user)),
                     ("contract_signatures", partial(_signing_rows, user=user)),
                     ("negotiation_questions", _negotiation_question_rows),
                     ("answered", _answered_rows)):
        try:
            rows.extend(fn(db, project_id, now))
        except Exception:  # noqa: BLE001 — one source failing must not hide the others
            logger.warning("triage source %s failed", name, exc_info=True)
            db.rollback()
            failed.append(name)
    rows.sort(key=_row_order)
    counts = {v: 0 for v in VIEWS}
    for r in rows:
        view = r.get("view")
        if view == "receipt":
            continue  # a receipt, listed under All but counted in no view
        counts[view] += 1
        counts["all"] += 1
    # Only Response Needed is waiting on a person; Checking context is an agent still looking.
    on_person = sum(r.get("question_state") == waits_svc.RESPONSE_NEEDED for r in rows)
    # GRPH-3433: why no recommendation is coming while the arbiter is on for the project.
    # A failed read is named in `failed_sources`: `None` is also the value when the arbiter
    # is off or a machine is running, so a silent null would look as if a recommendation
    # were coming.
    try:
        from app.models import Project
        from app.services import arbiter_status

        no_arbiter = arbiter_status.not_coming(db, db.get(Project, project_id), now)
    except Exception:  # noqa: BLE001 — named in failed_sources; the rows still return
        logger.warning("triage arbiter state failed", exc_info=True)
        db.rollback()
        failed.append("arbiter")
        no_arbiter = None
    return {"rows": rows, "counts": counts, "failed_sources": failed,
            "waiting_on_person": on_person, "arbiter_not_coming": no_arbiter}


def _needs_you_count(db: Session, project_id: str, now) -> int:
    """The Needs-you count: every untriaged request, collision and pending link request (each
    one is a person's to act on), plus the blocked rows that are — a question handed to a
    person or a `wait:` gate naming a person's step. A ticket blocked on other work or with
    only a written reason is not (GRPH-3344, the approved design)."""
    return (req_svc.untriaged_count(db, project_id)
            + sum(1 for r in _blocker_rows(db, project_id, now) if r["view"] == "needs_you")
            + len(_collision_rows(db, project_id, now))
            + _pending_link_count(db, project_id)
            + _pending_project_link_count(db, project_id))


def waiting_count(db: Session, project_id: str) -> int | None:
    """The Triage page's "waiting" number without building its rows (GRPH-2143, GRPH-3344).

    The same set `feed` counts under `needs_you` — the rows a person can act on now. The page,
    Home's tile and the sidebar badge all read this one number. None when a source fails: a
    number that left one source out would read as a smaller queue, not as an unread one.
    """
    now = utcnow()
    try:
        return _needs_you_count(db, project_id, now)
    except Exception:  # noqa: BLE001 — unknown, never a short count
        logger.warning("triage waiting count failed", exc_info=True)
        db.rollback()
        return None


# ---- The held waiting count (GRPH-2352) ----
#
# The sidebar's Triage badge shows the Triage page's "waiting" number, and the shell reads
# `/counts` on every route. The request part of that number is one COUNT and is always read
# fresh; the blocker and collision part runs the page's reads, which grow with the item count.
# So that part is held per project, keyed on a one-statement fingerprint of what it is computed
# from — the items (count and newest `updated_at`), the dependency links and the live collision
# decisions — and dropped after `WAITING_HOLD_SECONDS` whatever the fingerprint says, which
# bounds what the fingerprint cannot see (a snooze running out, a predicted area moving).
# An edit on the Triage page changes an item, a link or a decision, so the next read misses.

#: How long a held blocker + collision count is served: the shell's polling interval.
WAITING_HOLD_SECONDS = 30.0

_held: dict[str, tuple[tuple, float, int]] = {}
_held_lock = threading.Lock()


def _monotonic() -> float:
    return time.monotonic()


def _waiting_fingerprint(db: Session, project_id: str) -> tuple:
    """What the blocker, collision and pending-link rows are computed from, in one statement."""
    from app.models import (
        CollisionDecision, ContractNegotiation, ContractSignature, Link, PrdLink, ProjectLink)

    def sub(*cols, model, where=()):
        return select(*cols).select_from(model).where(model.project_id == project_id, *where)

    row = db.execute(select(
        sub(func.count(), model=Item).scalar_subquery(),
        sub(func.max(Item.updated_at), model=Item).scalar_subquery(),
        sub(func.count(), model=Link).scalar_subquery(),
        sub(func.max(Link.created_at), model=Link).scalar_subquery(),
        sub(func.count(), model=CollisionDecision,
            where=(CollisionDecision.undone_at.is_(None),
                   CollisionDecision.expired_at.is_(None))).scalar_subquery(),
        sub(func.max(CollisionDecision.created_at), model=CollisionDecision).scalar_subquery(),
        # Pending links only, so a request, a decision or a reopen each move the fingerprint
        # (GRPH-2668). PrdLink has no `project_id`; the receiving side is project_b_id.
        select(func.count()).select_from(PrdLink).where(
            PrdLink.project_b_id == project_id, PrdLink.status == "pending").scalar_subquery(),
        # Pending project-link requests on this project (GRPH-3496): a request, a
        # decision or a removal each move the fingerprint.
        select(func.count()).select_from(ProjectLink).where(
            _pending_on(project_id),
            ProjectLink.consent == "requested",
            ProjectLink.removed_at.is_(None)).scalar_subquery(),
        # Contracts ready to sign and standing signatures (GRPH-3673): a change moves both.
        select(func.count()).select_from(ContractNegotiation).where(
            ContractNegotiation.state == "ready_to_sign").scalar_subquery(),
        select(func.count()).select_from(ContractSignature).where(
            ContractSignature.project_id == project_id,
            ContractSignature.cleared_at.is_(None)).scalar_subquery(),
    )).one()
    return tuple(str(v) for v in row)


def held_waiting_count(db: Session, project_id: str) -> int | None:
    """`waiting_count` for a read made on every route: the same number, with the blocker,
    collision and pending-link part held while its fingerprint is unchanged and for at most
    `WAITING_HOLD_SECONDS`. A hit costs two statements whatever the project holds. None when
    a source fails, as `waiting_count`; a failure is never held."""
    try:
        requests = req_svc.untriaged_count(db, project_id)
        key = _waiting_fingerprint(db, project_id)
    except Exception:  # noqa: BLE001 — unknown, never a short count
        logger.warning("triage waiting count failed", exc_info=True)
        db.rollback()
        return None
    at = _monotonic()
    with _held_lock:
        held = _held.get(project_id)
    if held is not None and held[0] == key and at - held[1] < WAITING_HOLD_SECONDS:
        return requests + held[2]
    now = utcnow()
    try:
        rest = (sum(1 for r in _blocker_rows(db, project_id, now) if r["view"] == "needs_you")
                + len(_collision_rows(db, project_id, now))
                + _pending_link_count(db, project_id)
                + _pending_project_link_count(db, project_id)
                + _pending_signing_count(db, project_id))
    except Exception:  # noqa: BLE001
        logger.warning("triage waiting count failed", exc_info=True)
        db.rollback()
        return None
    with _held_lock:
        _held[project_id] = (key, at, rest)
    return requests + rest


def forget_held_waiting(project_id: str | None = None) -> None:
    """Drop the held counts (one project's, or all). Tests use it; nothing else needs to."""
    with _held_lock:
        if project_id is None:
            _held.clear()
        else:
            _held.pop(project_id, None)


# ---- Console team-triage decisions (GRPH-1679) ----
#
# A manager decides in the console; the box that owns the item reads the decision on each sync,
# applies it through the same service functions the box's own triage UI calls, and reports
# `applied` or `refused` back. The box initiates both calls.
#
# The wire is the CONSOLE'S, not one this module invented (graphban-control
# `server/src/triage-routes.ts` and `docs/contract.md`, GBC-173). A served decision is
# `{id, target, decision, note, decided_at}`; `target` is an OBJECT — `{kind: "item", item_id}`
# naming a row this box published in its digest, or `{kind: "request", request_id, title, body}`
# for a public request routed here, which lands as a new item; and each result is reported by its
# own `POST .../applied` carrying ONE `{decision_id, outcome, reason}`.

DECISIONS_FEATURE_PATH = "/api/sync/triage-decisions"
# The console serves `accept` | `decline` | `defer` | `duplicate` | `assign` (GBC-277).
# `duplicate_of`, `park` and `assign_team` are the box's own older names, still applied.
# `duplicate` carries `duplicate_of: {item_id}`; `assign` carries `assignee: {id, name}`, a PERSON
# from the list `push_assignable_people` sent — not the team tag `assign_team` writes.
DECISION_TYPES = ("accept", "decline", "defer", "duplicate", "assign", "moved",
                  "duplicate_of", "park", "assign_team", "answer")
PEOPLE_FEATURE_PATH = "/api/sync/assignable-people"
APPLIED_ACTION = "triage_decision_applied"
_TIMEOUT = 30.0


class DecisionRefused(Exception):
    def __init__(self, reason: str, detail: str = "", answer: str | None = None):
        super().__init__(detail or reason)
        self.reason = reason
        self.detail = detail or reason
        #: The recorded answer's text, carried by `already_answered` only.
        self.answer = answer


def _author_label(decision: dict) -> str:
    a = decision.get("author")
    if isinstance(a, dict):
        return str(a.get("name") or a.get("email") or a.get("id") or "console")
    return str(a or "console")


def _applied_event(db: Session, decision_id: str):
    from sqlalchemy import select
    from app.models import Event

    for e in db.scalars(select(Event).where(Event.action == APPLIED_ACTION)):
        if (e.meta or {}).get("decision_id") == decision_id:
            return e
    return None


def _find_target(db: Session, key: str):
    rid = keys.resolve_request(db, key)
    req = db.get(Request, rid or key)
    if req is not None:
        return req
    iid = keys.resolve_item(db, key)
    return db.get(Item, iid or key)


def _target_of(decision: dict) -> tuple[str, object]:
    """Read the console's `target` OBJECT: `("item", item_id)` or `("request", the target)`.

    `("", None)` for anything else. A target that is not the console's object names nothing on
    this box: stringifying it and looking that up is what made every console decision read
    `not_found`, so an unrecognised target is refused as malformed instead.
    """
    target = decision.get("target")
    if not isinstance(target, dict):
        return "", None
    kind = str(target.get("kind") or "")
    if kind == "item":
        item_id = str(target.get("item_id") or "")
        return ("item", item_id) if item_id else ("", None)
    if kind == "request":
        return "request", target
    return "", None


def _check_unmoved(target, decision: dict) -> None:
    """The decision was made against the status the console saw. If the item moved since,
    the manager decided about something that no longer exists in that form.

    The console's decision payload carries no status — it serves `{id, target, decision, note,
    decided_at}` — so there is nothing to compare and refusing here would leave every console
    decision unapplied, which is the guarantee's opposite, not its defence. A payload that does
    carry one is still checked, which is what keeps `item_moved` meaning something.
    """
    seen = decision.get("status")
    if not seen:
        return
    if seen != target.status:
        raise DecisionRefused("item_moved", f"{target.key} is now {target.status}, was {seen}")


def _apply_one(db: Session, target, decision: dict) -> dict:
    kind = decision.get("decision")
    # The console's free text is `note`; `reason` is the box's older name for the same field.
    reason = str(decision.get("note") or decision.get("reason") or "")
    if kind not in DECISION_TYPES:
        raise DecisionRefused("unknown_decision", f"unknown decision {kind!r}")
    if kind == "answer":
        return _apply_answer(db, target, decision)
    _check_unmoved(target, decision)
    is_req = isinstance(target, Request)
    try:
        if kind in ("accept", "park", "defer"):
            # `defer` is the console's name for the box's `park`: off the queue, not declined.
            status = "next" if kind == "accept" else "backlog"
            if is_req:
                req_svc.accept_request(db, target.id, status=status)
            else:
                items_svc.update_item(db, target.id, status=status)
        elif kind == "decline":
            if not is_req:
                raise DecisionRefused("unsupported_target", "an item cannot be declined")
            req_svc.decline_request(db, target.id, reason=reason)
        elif kind == "assign_team":
            team = str(decision.get("team") or "").strip()
            if not team:
                raise DecisionRefused("bad_decision", "assign_team needs a team")
            if is_req:
                target.meta = {**(target.meta or {}), "team": team}
                db.commit()
            else:
                tags = [t for t in (target.tags or []) if not str(t).startswith("team:")]
                items_svc.update_item(db, target.id, tags=tags + [f"team:{team}"])
        elif kind == "duplicate":
            _apply_console_duplicate(db, target, decision)
        elif kind == "assign":
            _apply_assign(db, target, decision)
        elif kind == "moved":
            _apply_moved(db, target, decision)
        else:  # duplicate_of
            _apply_duplicate(db, target, decision)
    except req_svc.ActionRefused as e:
        db.rollback()
        raise DecisionRefused("refused", str(e))
    except items_svc.ResolutionRefused as e:
        db.rollback()
        # `item_moved` is a different code (the status changed); a move's own refusals pass through.
        code = e.reason if e.reason in ("already_done", "typed_wait", "claimed") else "refused"
        raise DecisionRefused(code, str(e))
    except items_svc.MissingKind as e:
        db.rollback()
        # GRPH-3485. The console shows the person only the reason it is sent, and `refused`
        # would not say what to do: an accept of an untyped task reports the sentence, which
        # names the missing type and the choices. No type is guessed to let it through.
        raise DecisionRefused(str(e), str(e))
    except ValueError as e:
        db.rollback()
        raise DecisionRefused("refused", str(e))
    return {"decision": kind}


def _answer_text(item: Item) -> str:
    """The recorded answer as the pushed record says it (`question.answer`, the wait record's
    `answer`): the one function both use, so `already_answered` never tells the console a text
    that differs from the record it holds. A choice with a text is "choice: text"; an answer
    stored as a plain string is that string."""
    from app.services import project_sync_payload

    return project_sync_payload._answer_text(
        item.decision if isinstance(item.decision, dict) else {})


def _apply_answer(db: Session, target, decision: dict) -> dict:
    """An answer a person gave on the console (GRPH-3447), applied through `waits.answer_wait`.

    The payload (`choice`, `text`, `accept`, `question_version`, `answered_by`) is read flat or
    under `answer`. The report's `already_answered` carries the recorded text; a different
    question version, or an item that asks nothing now, is `question_changed`; anything else
    `answer_wait` refuses is `other`. The applied event is written in the answer's transaction.
    """
    from app.models import Event
    from app.services import rulings as rulings_svc
    from app.services import waits as waits_svc

    if isinstance(target, Request):
        raise DecisionRefused("unsupported_target", "an answer is an item decision")
    body = decision.get("answer") if isinstance(decision.get("answer"), dict) else decision

    def field(name):
        v = body.get(name, decision.get(name))
        return v if isinstance(v, str) else ""

    version = field("question_version")
    if not version:
        raise DecisionRefused("other", "an answer carries the question_version it was given for")
    if isinstance(target.decision, dict) and target.decision.get("answer"):
        raise DecisionRefused("already_answered", "already answered", _answer_text(target))
    if not waits_svc.is_decision_wait(target):
        raise DecisionRefused("question_changed", f"{target.key} asks nothing now")
    by = decision.get("answered_by")
    if isinstance(by, dict):
        by = by.get("name") or by.get("email") or by.get("id")
    did = str(decision.get("id") or "")

    # A label only: the name the console gave, never an account id here.
    who = str(by or "").strip() or _author_label(decision)

    def record_delivery(session: Session) -> None:
        session.add(Event(
            actor_type="console", actor_label=who, surface="rest",
            action=APPLIED_ACTION, target_type="item", target_id=target.key,
            project_id=target.project_id,
            meta={"decision_id": did, "decision": "answer", "author": who}))

    key = target.key
    try:
        waits_svc.answer_wait(
            db, target.id, choice=field("choice") or None, text=field("text") or None,
            surface="sync", defer=None,
            console={"by": str(by or ""), "version": version,
                     "accept": bool(body.get("accept", decision.get("accept"))),
                     "in_transaction": record_delivery})
    except rulings_svc.QuestionChanged as e:
        db.rollback()
        raise DecisionRefused("question_changed", str(e))
    except waits_svc.ActionRefused as e:
        db.rollback()
        fresh = db.get(Item, target.id)
        if fresh is not None and isinstance(fresh.decision, dict) and fresh.decision.get("answer"):
            raise DecisionRefused("already_answered", str(e), _answer_text(fresh))
        # Closed with no answer on it (`answer_wait` calls that answered): there is no text to
        # report, and the item asks nothing now.
        if fresh is None or not waits_svc.is_decision_wait(fresh) or fresh.status == "done":
            raise DecisionRefused("question_changed", f"{key} asks nothing now")
        raise DecisionRefused("other", str(e))
    except ValueError as e:
        db.rollback()
        raise DecisionRefused("other", str(e))
    return {"decision": "answer", "recorded": True, "key": key}


def _apply_duplicate(db: Session, target, decision: dict) -> None:
    ref = decision.get("duplicate_of")
    remote = isinstance(ref, dict) and ref.get("deployment")
    from app.models import Link

    if remote:
        # The other item lives on another deployment: record where, not a local link.
        note = {"deployment": str(ref["deployment"]), "id": str(ref.get("id") or "")}
        if isinstance(target, Request):
            target.meta = {**(target.meta or {}), "duplicate_of": note}
            db.commit()
            req_svc.decline_request(db, target.id, reason=f"duplicate of {note['deployment']}:{note['id']}")
        else:
            db.add(Link(project_id=target.project_id, a=target.key,
                        b=f"{note['deployment']}:{note['id']}", type="semantic",
                        reason="duplicate_of (remote deployment)"))
            db.commit()
        return
    key = str(ref.get("id") if isinstance(ref, dict) else ref or "")
    other = _find_target(db, key) if key else None
    if other is None or other.project_id != target.project_id:
        raise DecisionRefused("bad_decision", f"duplicate target {key!r} not found")
    if isinstance(target, Request):
        req_svc.merge_request(db, target.id, other.id)
    else:
        db.add(Link(project_id=target.project_id, a=target.key, b=other.key,
                    type="semantic", reason="duplicate_of"))
        db.commit()


def _apply_console_duplicate(db: Session, target, decision: dict) -> None:
    """The console's `duplicate`: `duplicate_of: {item_id}` names another item THIS box holds in
    the same project. The target is linked as its duplicate; nothing else about it changes."""
    from sqlalchemy import select
    from app.models import Link

    if not isinstance(target, Item):
        raise DecisionRefused("unsupported_target", "duplicate is an item decision")
    ref = decision.get("duplicate_of")
    key = str(ref.get("item_id") or "").strip() if isinstance(ref, dict) else ""
    if not key:
        raise DecisionRefused("bad_decision", "duplicate needs duplicate_of: {item_id}")
    iid = keys.resolve_item(db, key)
    other = db.get(Item, iid or key)
    if other is None:
        raise DecisionRefused("not_found", f"duplicate_of {key!r} is not an item on this box")
    if other.project_id != target.project_id:
        raise DecisionRefused("wrong_project", f"duplicate_of {key!r} is in another project")
    if other.id == target.id:
        raise DecisionRefused("bad_decision", "an item cannot duplicate itself")
    exists = db.scalar(select(Link).where(
        Link.project_id == target.project_id, Link.a == target.key, Link.b == other.key,
        Link.reason == "duplicate_of"))
    if exists is None:
        db.add(Link(project_id=target.project_id, a=target.key, b=other.key,
                    type="semantic", reason="duplicate_of"))
        db.commit()


def assignable_people(db: Session, project_id: str) -> list:
    """The people an item on this project can be assigned to: every user who can WRITE it.

    The same rule `authz.can_write` applies to the user, so the list pushed to the console and
    the check an `assign` decision meets on the way back can never disagree.
    """
    from sqlalchemy import select
    from app.models import Membership, User
    from app.security import authz

    users = db.scalars(select(User).join(Membership, Membership.user_id == User.id).where(
        Membership.project_id == project_id, Membership.access == "write"
    ).order_by(User.name, User.id)).all()
    return [u for u in users if authz.can_write(db, u.id, project_id)]


def _apply_moved(db: Session, target, decision: dict) -> None:
    """The console's `moved`: `to: {box_label, item_id}`, the target box's `created_item_id`.
    The item closes as done (never delivered) through the `moved` resolution."""
    if not isinstance(target, Item):
        raise DecisionRefused("unsupported_target", "moved is an item decision")
    to = decision.get("to")
    if not isinstance(to, dict) or not str(to.get("box_label") or "").strip() \
            or not str(to.get("item_id") or "").strip():
        raise DecisionRefused("bad_decision", "moved needs to: {box_label, item_id}")
    items_svc.resolve_item(db, target.id, kind="moved", to=to, actor=_author_label(decision))


def _assignable_user(db: Session, decision: dict, project_id: str, *, need: str):
    """The person `assignee: {id}` names, when they can be assigned on the project. Shared by
    `assign` and a routed accept carrying an assignee."""
    from app.models import User
    from app.security import authz

    who = decision.get("assignee")
    uid = str(who.get("id") or "").strip() if isinstance(who, dict) else ""
    if not uid:
        raise DecisionRefused("bad_decision", need)
    user = db.get(User, uid)
    if user is None or not authz.can_write(db, user.id, project_id):
        raise DecisionRefused("not_assignable",
                              f"{uid!r} cannot be assigned on this project")
    return user


def _apply_assign(db: Session, target, decision: dict) -> None:
    """The console's `assign`: `assignee: {id, name}`, the id one this box listed. The item's
    assignee becomes that person's handle on the project; refused, and the item untouched, when
    they cannot be assigned here (unknown, or no write access any more)."""
    from app.services import handles

    if not isinstance(target, Item):
        raise DecisionRefused("unsupported_target", "assign is an item decision")
    user = _assignable_user(db, decision, target.project_id,
                            need="assign needs assignee: {id, name}")
    items_svc.update_item(db, target.id,
                          assignee=handles.project_handle(db, user, target.project_id))


def push_assignable_people(db: Session, *, cloud_url: str, api_key: str) -> dict | None:
    """BOX: push each project's assignable people, `{"people": [{id, name}]}` and nothing else.

    The console replaces the whole set per project, and refuses (422) any field but `id` and
    `name` — so no email ever leaves here. A project nobody can be assigned on pushes
    `people: []`, which the console reads as "listed, nobody", not "never pushed". None when the
    console does not serve the route (404 on the first project): nothing is reported.
    """
    import httpx
    from sqlalchemy import select
    from app.models import Project

    from app.services import box_push

    url, headers = cloud_url.rstrip("/") + PEOPLE_FEATURE_PATH, {"X-API-Key": api_key}
    out: dict = {"pushed": [], "errors": []}
    # GBC-P23: `self` only once a box-push receipt has listed `assignable_self`.
    mark_self = box_push.assignable_self_seen()
    own_email = _linked_email(db) if mark_self else ""
    served = False
    for project in list(db.scalars(select(Project).order_by(Project.name, Project.id))):
        name = (project.name or "").strip()
        if not name:
            continue
        users = assignable_people(db, project.id)
        people = [{"id": u.id, "name": u.name or u.id} for u in users]
        if mark_self:
            _mark_self(people, users, own_email)
        try:
            resp = httpx.post(url, params={"project": name}, headers=headers,
                              timeout=_TIMEOUT, json={"people": people})
            if resp.status_code == 404 and not served:
                return None
            if resp.status_code in (403, 422):
                _record_people_refusal(db, project.id, resp)
            resp.raise_for_status()
            served = True
            out["pushed"].append(name)
        except Exception as e:  # noqa: BLE001 — retried on the next sync
            out["errors"].append({"project": name, "error": f"{type(e).__name__}: {e}"})
    return out


def _linked_email(db: Session) -> str:
    """The linked engineer's address (`SyncLink.linked_email`), lowercased; "" when none."""
    from app.models import SyncLink

    link = db.get(SyncLink, "instance")
    return ((link.linked_email if link is not None else "") or "").strip().lower()


def _mark_self(people: list[dict], users: list, own_email: str) -> None:
    """`self: true` on the one person whose email is the linked engineer's, else on none.

    The email decides on the box and never goes out: the entry stays `{id, name, self}`.
    """
    if not own_email:
        return
    for entry, user in zip(people, users):
        if (user.email or "").strip().lower() == own_email:
            entry["self"] = True
            return


def _record_people_refusal(db: Session, project_id: str, resp) -> None:
    from app.models import SyncProject
    from app.services import project_sync_lifecycle as lifecycle

    try:
        data = resp.json()
    except Exception:  # noqa: BLE001
        data = None
    data = data if isinstance(data, dict) else {}
    lifecycle.record_refusal(
        db, db.get(SyncProject, project_id), f"assignable-people {resp.status_code}",
        reason=str(data.get("detail") or f"http_{resp.status_code}"),
        field=data.get("field") if isinstance(data.get("field"), str) else None)


def _route_request(db: Session, target: dict, decision: dict, project_id: str | None) -> Item:
    """A public request the console routed here becomes a NEW item on the pulled project.

    The console delivers an accepted request to the box it was routed to (`route_to`) carrying
    the request's own title and body, and it applies a request `decline`/`defer` itself without
    ever serving it — so `accept` is the only decision that can arrive on this target.
    """
    if str(decision.get("decision") or "") != "accept":
        raise DecisionRefused("unsupported_target",
                              "a routed request is only ever served as accept")
    if not project_id:
        raise DecisionRefused("no_project", "a routed request needs the project it was pulled for")
    title = str(target.get("title") or "").strip()
    if not title:
        raise DecisionRefused("bad_decision", "a routed request carries no title")
    user = None
    if decision.get("assignee") is not None:
        # Checked BEFORE anything is created: a refusal leaves no item behind.
        user = _assignable_user(db, decision, project_id,
                                need="a routed accept's assignee is {id}")
    try:
        # GRPH-3485. A request typed `feature` is a feature; any other is filed with no type
        # and waits in backlog for a person to set one, never in `next` on a guess.
        kind = "feature" if target.get("type") == "feature" else None
        item = items_svc.create_item(db, title=title, description=str(target.get("body") or ""),
                                     project_id=project_id, commit=False, kind=kind,
                                     status=items_svc.backlog_if_untyped("next", kind))
        if user is not None:
            from app.services import handles
            item.assignee = handles.project_handle(db, user, project_id)
        db.commit()
        db.refresh(item)
        return item
    except ValueError as e:
        db.rollback()
        raise DecisionRefused("refused", str(e))


def _check_move(decision: dict, kind: str) -> None:
    """A move arrives at the TARGET box as a routed accept carrying
    `move: {from: {box_label, item_id}}` (GBC-291). The `from` names an item on the SOURCE box,
    so a move is only ever applied as a new item from a request-kind target: an item-kind target
    on a move would resolve its key locally and write to an unrelated item that happens to share
    it. Refused `bad_decision` before anything is read or created, as is a malformed `move`."""
    if decision.get("move") is None:
        return
    move = decision["move"]
    src = move.get("from") if isinstance(move, dict) else None
    if not isinstance(src, dict) or not all(
            isinstance(src.get(f), str) and src[f].strip() for f in ("box_label", "item_id")):
        raise DecisionRefused("bad_decision", "move needs from: {box_label, item_id}")
    if kind != "request":
        raise DecisionRefused(
            "bad_decision",
            f"a move from {src['box_label']}:{src['item_id']} is applied only to a routed "
            f"request, never to a local item by key")


#: The codes an `answer` refusal reports (GRPH-3447). Every other reason is `other`.
ANSWER_CODES = ("already_answered", "question_changed")


def _answer_refusal(did: str, reason: str, detail: str = "", answer: str | None = None) -> dict:
    """The report row of a refused `answer`: always a `code`, and for `other` the reason in words.

    `already_answered` carries the recorded answer's text. A refusal that is neither that nor
    `question_changed` (another project, no such item, a choice that is not an option) is
    `other`; `detail` says why, and the bare reason stands in when nothing longer was given.
    """
    if reason in ANSWER_CODES:
        res = {"id": did, "result": "refused", "code": reason, "reason": reason}
        if reason == "already_answered" and answer is not None:
            res["answer"] = answer
        return res
    words = detail if detail and detail != reason else reason.replace("_", " ")
    return {"id": did, "result": "refused", "code": "other", "reason": words}


def apply_decision(db: Session, decision: dict, project_id: str | None = None) -> dict:
    """Apply one console decision. Returns the report row: `{id, result, reason?}`. A refused
    `answer` also carries `code` (and `answer` when it is `already_answered`).

    `target` is the console's object (see `_target_of`); `project_id` is the project the decision
    was pulled for, which is where a routed request's new item lands and outside which an item
    target is refused `wrong_project` and left untouched.

    Idempotent on the decision id: a retried sync that delivers it again reports `applied`
    without touching the item a second time — or, for a routed request, without creating a
    second item.
    """
    from app.services import events as events_svc

    did = str(decision.get("id") or "")

    def refused(reason: str, detail: str = "", answer: str | None = None) -> dict:
        if decision.get("decision") != "answer":
            return {"id": did, "result": "refused", "reason": reason}
        return _answer_refusal(did, reason, detail, answer)

    if not did:
        return refused("bad_decision", "a decision carries its id")
    prior = _applied_event(db, did)
    if prior is not None:
        res = {"id": did, "result": "applied"}
        created = (prior.meta or {}).get("created_item_id")
        if created:
            res["created_item_id"] = created
        return res
    kind, payload = _target_of(decision)
    if not kind:
        return refused("bad_decision", "the decision names no item this server can read")
    try:
        _check_move(decision, kind)
        if kind == "request":
            target = _route_request(db, payload, decision, project_id)
            out = {"decision": str(decision.get("decision"))}
        else:
            target = _find_target(db, payload)
            if target is None:
                return refused("not_found", f"there is no item {payload} on this server")
            if project_id is not None and target.project_id != project_id:
                return refused("wrong_project",
                               f"{payload} is not in the project the decision was made for")
            out = _apply_one(db, target, decision)
    except DecisionRefused as e:
        return refused(e.reason, e.detail, e.answer)
    if out.get("recorded"):
        return {"id": did, "result": "applied"}
    events_svc.record(
        db, actor_type="console", actor_label=_author_label(decision), surface="rest",
        action=APPLIED_ACTION, target_type="request" if isinstance(target, Request) else "item",
        target_id=target.key, project_id=target.project_id,
        meta={"decision_id": did, "decision": out["decision"], "author": _author_label(decision),
              **({"created_item_id": target.key} if kind == "request" else {})})
    res = {"id": did, "result": "applied"}
    if kind == "request":
        res["created_item_id"] = target.key
    return res


def pull_decisions(db: Session, *, cloud_url: str, api_key: str) -> dict:
    """BOX: read pending decisions per project, apply each, report the results."""
    import httpx
    from sqlalchemy import select
    from app.models import Project

    base, headers = cloud_url.rstrip("/") + DECISIONS_FEATURE_PATH, {"X-API-Key": api_key}
    out = {"applied": 0, "refused": 0, "errors": []}
    served = False
    for project in list(db.scalars(select(Project).order_by(Project.name, Project.id))):
        name = (project.name or "").strip()
        if not name:
            continue
        resp = httpx.get(base, params={"project": name}, headers=headers, timeout=_TIMEOUT)
        if resp.status_code == 404:
            if not served:
                # The first GET answers whether the console serves the feature at all.
                return {"pulled": False, "reason": "console does not serve triage decisions"}
            out["errors"].append({"project": name, "error": "404"})
            continue
        served = True
        resp.raise_for_status()
        body = resp.json()
        rows = body.get("decisions") if isinstance(body, dict) else None
        for d in (rows or []):
            if not isinstance(d, dict):
                continue
            r = apply_decision(db, d, project.id)
            outcome = "applied" if r["result"] == "applied" else "refused"
            reason = str(r.get("reason") or "").strip()
            if outcome == "refused" and not reason:
                reason = "refused"  # the console 422s a refusal that carries no reason
            # ONE decision per call: the console answers a batch `{project, results: [...]}` with
            # 422 `decision_id is required`, so a refusal it never hears about stays pending.
            report = {"decision_id": r["id"], "outcome": outcome,
                      "reason": reason if outcome == "refused" else ""}
            if outcome == "refused" and r.get("code"):
                report["code"] = r["code"]
                if r.get("answer") is not None:
                    report["answer"] = r["answer"]
            if outcome == "applied" and r.get("created_item_id"):
                report["created_item_id"] = r["created_item_id"]
            try:
                httpx.post(f"{base}/applied", params={"project": name}, headers=headers,
                           timeout=_TIMEOUT, json=report).raise_for_status()
            except Exception as e:  # noqa: BLE001 — still pending on the console; retried next sync
                out["errors"].append({"project": name, "decision_id": r["id"],
                                      "error": f"{type(e).__name__}: {e}"})
            out["applied" if outcome == "applied" else "refused"] += 1
    return out
