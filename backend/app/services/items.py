"""Item (tracker) service — shared by REST routers and the MCP server."""
# area: core
from __future__ import annotations

import base64
import contextvars
import functools
import hashlib
import json
import logging
import re  # nosec B404 — argv lists only, never shell=True
import time
import zlib

from contextlib import contextmanager
from datetime import datetime, timedelta, timezone

from sqlalchemy import delete, func, inspect as sa_inspect, or_, select, text as sql_text, update
from sqlalchemy.orm import Session, defer, load_only, selectinload

from app import tagging
from app.config import settings
from app.errors import Refused
from app.models import (
    BACKPORT_STATES, BACKPORT_TAG, LINK_WITHDRAWN_TAG, Agent, Enrolment, Item,
    Link, Prd, Project, utcnow,
)
from app.services import flow_stages as flow_stages_svc
from app.services import keys
from app.services import routing as routing_svc

logger = logging.getLogger(__name__)

#: GRPH-3139. A caller timing `create_item` by part sets this to `(part, seconds)`; the
#: parts are `insert`, `duplicate_check`, `citations`, `related_links` and `activity`.
#: Unset, nothing is timed.
_CREATE_TIMER: contextvars.ContextVar = contextvars.ContextVar("create_timer", default=None)
#: GRPH-3139. Set by `defer_code_links`: `create_item` appends the item here instead of
#: reading the whole project for its `code` links, and the caller links the batch once.
_CODE_LINK_BATCH: contextvars.ContextVar = contextvars.ContextVar("code_link_batch", default=None)


@contextmanager
def _timed(part: str):
    timer = _CREATE_TIMER.get()
    if timer is None:
        yield
        return
    started = time.perf_counter()
    try:
        yield
    finally:
        timer(part, time.perf_counter() - started)


@contextmanager
def defer_code_links():
    """Collect the items `create_item` files inside the block, instead of linking each.

    Yields the list. The caller links it with `clustering.sync_code_links_many` before it
    commits (GRPH-3139): one read of the project for the whole batch, not one per item.
    """
    batch: list[Item] = []
    token = _CODE_LINK_BATCH.set(batch)
    try:
        yield batch
    finally:
        _CODE_LINK_BATCH.reset(token)


class HeldCommitRollback(RuntimeError):
    """`db.rollback()` was called while `hold_commits` held the session's commits.

    Outside the hold, the services a caller reaches have each committed, so a rollback
    undoes only the caller's own pending write. Inside it nothing has been committed, so
    the same rollback drops every write of the block. A decompose lost the tasks it had
    filed this way and still reported them as created (GRPH-3139). Raising fails the
    block, which is the answer a caller can act on.
    """


@contextmanager
def hold_commits(db: Session):
    """Turn ``db.commit`` into ``flush`` for the block; the caller commits once after it.

    For a caller that files several items through services that commit on their own, and
    must not let another session see any of them before the last is linked (GRPH-3139).

    ``db.rollback()`` inside the block raises `HeldCommitRollback`. A service that must
    undo one write uses a savepoint (``db.begin_nested()``), which still works here. The
    caller rolls back after the block, when a failure has left it.
    """
    real_commit, real_rollback = db.commit, db.rollback

    def refuse_rollback() -> None:
        raise HeldCommitRollback(
            "db.rollback() while commits are held would drop every write the block has "
            "made, not only the caller's own; guard one write with db.begin_nested(), "
            "or let the block fail")

    db.commit = db.flush  # type: ignore[method-assign]
    db.rollback = refuse_rollback  # type: ignore[method-assign]
    try:
        yield
    finally:
        db.commit = real_commit  # type: ignore[method-assign]
        db.rollback = real_rollback  # type: ignore[method-assign]

STATUSES = ["backlog", "next", "in_progress", "review", "done", "blocked"]
FIDELITIES = ["low", "high"]  # low = specifiable now; high = needs a prototype (AL-68)
#: What kind of change an item is (GRPH-1358). Empty string = not recorded, which is a third
#: answer and not a synonym for any of these: an old row must not read as "not a feature".
KINDS = ["feature", "fix", "performance", "chore"]


#: Tests switch this off for the files that predate the check (tests/conftest.py). A test
#: marked `kind_gate` runs with it on, as production does.
_KIND_GATE = True


class MissingKind(ValueError):
    """An untyped task was sent to `next` (GRPH-3485). A `ValueError`, so every surface
    that reports one reports this; its own class so a caller that only passes a short
    code on (the triage console report) can send the sentence instead."""


def missing_kind_message() -> str:
    return ("a task needs a type before it moves to next: set kind to one of "
            f"{', '.join(KINDS)}")


def check_kind_for_next(status: str, kind: str | None) -> None:
    """A new task needs a type to be in `next` (GRPH-3485). Empty is never guessed."""
    if _KIND_GATE and status == "next" and not kind:
        raise MissingKind(missing_kind_message())


#: Statuses a task has not started from. A move from one of these to `next` is the move the
#: type rule reads; a return from `in_progress` or `review` (a release, a bounce) is not.
NOT_STARTED_STATUSES = ("backlog", "blocked")


def held_for_kind(item: Item, kind: str | None = None) -> bool:
    """Whether `item` may not move to `next` yet: it has not started, it has no type, and it
    was not past `backlog` when the rule shipped (`Item.kind_exempt`). `kind` is the type the
    same write sets, when it sets one."""
    kind = item.kind if kind is None else kind
    return bool(_KIND_GATE and item.status in NOT_STARTED_STATUSES and not kind
                and not item.kind_exempt)


def next_or_held(item: Item) -> str:
    """The status a release writes in place of `next` when nobody is there to name a type:
    `backlog` for a task `held_for_kind`, else `next`. Call it BEFORE writing the status."""
    return "backlog" if held_for_kind(item) else "next"


def held_note() -> dict:
    """The evidence note a release leaves on a task it put in `backlog` for want of a type."""
    return {"kind": "note",
            "detail": f"left in backlog, not next: {missing_kind_message()}"}


def backlog_if_untyped(status: str, kind: str | None) -> str:
    """For an internal path that files a task and may not know its type: leave an
    untyped task in `backlog` rather than fail the `next` check (GRPH-3485)."""
    return "backlog" if status == "next" and not kind else status

#: Who may not add or remove `backport: stable` (GRPH-2622). A person, a planner,
#: and an all-in-one caller may. The progress column is a different write: the
#: merger records it, and the merger may be a worker.
_BACKPORT_BUILDERS = frozenset({"worker", "unidentified", "expired"})
BACKPORT_MARK_REFUSAL = (
    "backport: stable is set by a person or a planner, never a builder"
)


def _check_kind(kind: str) -> None:
    if kind not in KINDS and kind != "":
        raise ValueError(
            f"invalid kind: {kind!r} — one of {', '.join(KINDS)}, or empty for not recorded")


def _tags_carry_backport(tags) -> bool:
    return any(isinstance(t, str) and t.strip() == BACKPORT_TAG for t in (tags or []))


def _backport_role(db: Session, submitted_by: str | None,
                   actor_role: str | None) -> str | None:
    """The role that may not mark a backport, or None when this caller may.

    An explicit role wins. Otherwise a registered agent is read from
    `submitted_by`, so a handler that forgets `actor_role` still refuses a
    worker. No agent — a person, a bare key, an internal call — may mark.
    """
    if actor_role is not None and str(actor_role).strip():
        role = str(actor_role).strip()
        if role in ("*", "all-in-one", "person"):
            return None
        return role
    who = (submitted_by or "").strip()
    if not who or who.startswith("key:"):
        return None
    agent = db.get(Agent, who)
    if agent is None:
        return None
    role = agent.active_role or "worker"
    if role in ("*", "all-in-one"):
        return None
    return role


def _refuse_backport_mark(db: Session, submitted_by: str | None,
                          actor_role: str | None) -> None:
    if _backport_role(db, submitted_by, actor_role) in _BACKPORT_BUILDERS:
        raise ValueError(BACKPORT_MARK_REFUSAL)


def marked_backport_column() -> dict:
    return {
        "target": "stable",
        "state": "marked",
        "pr": "",
        "main_commit": "",
        "stable_commit": "",
        "branch": "",
        "needs_signoff": False,
    }


def normalize_backport(value) -> dict:
    """The progress object the merger writes. A worker may write this; it is
    not the tag."""
    if not isinstance(value, dict):
        raise ValueError("backport must be an object")
    state = str(value.get("state") or "marked")
    if state not in BACKPORT_STATES:
        raise ValueError(f"invalid backport state: {state}")

    def _text(key: str) -> str:
        raw = value.get(key)
        return "" if raw is None else str(raw)

    stable_commit = _text("stable_commit").strip()
    # A worker may record on_stable (the merger is a worker). The commit is
    # what makes that claim checkable; an empty one reads as landed.
    if state == "on_stable" and not stable_commit:
        raise ValueError("on_stable requires the stable commit")

    return {
        "target": "stable",
        "state": state,
        "pr": _text("pr"),
        "main_commit": _text("main_commit"),
        "stable_commit": stable_commit,
        "branch": _text("branch"),
        "needs_signoff": bool(value.get("needs_signoff")),
    }


# GRPH-3485. `performance` is treated like `feature` here: only a `fix` carries a line, and
# a performance task filed through a link names a PRD. It is not a chore.
def check_line(line_id: str | None, prd_id: str | None, kind: str | None, *,
               allow_chore: bool = False) -> None:
    """A line item is a `fix` and has no PRD (GRPH-1681). Empty `kind` is not a fix.

    `allow_chore` is for a chore filed through a project link (GRPH-2577), which
    lands on the linked project's maintenance line: the filing itself, and a later
    update that leaves it on that line (GRPH-3359). It does not relax the rule for
    an ordinary create or for moving a chore onto a line.
    """
    if not line_id:
        return
    if prd_id:
        raise ValueError("an item cannot have both prd_id and line_id")
    if kind == "fix" or (allow_chore and kind == "chore"):
        return
    raise ValueError(
        f"only a fix can carry line_id (kind is {kind or 'empty'!r}); "
        "a feature or chore belongs to a PRD")


def _place_through_link(db: Session, *, project_id: str, kind: str | None,
                        prd_id: str | None, line_id: str | None,
                        ) -> tuple[str | None, str | None, bool]:
    """Where an item filed through a project link lands (GRPH-2577).

    An open approved PRD of this project wins. A fix or a chore with no PRD lands
    on this project's maintenance line. A feature with no PRD is refused, and so is
    a `performance` task (GRPH-3485): it is planned work, like a feature. Both a
    PRD and a line is refused. A PRD that is missing, in another project, or not
    `approved` is refused by name — it does not fall through onto the line.
    """
    if prd_id and line_id:
        raise ValueError("an item filed through a link cannot have both prd_id and line_id")
    if prd_id:
        stored = _stored_prd_id(db, prd_id, project_id)
        prd = db.get(Prd, stored) if stored else None
        if prd is None or prd.project_id != project_id or prd.status != "approved":
            if prd is not None and prd.project_id == project_id:
                raise ValueError(
                    f"{prd_id} is {prd.status!r}, not an open approved PRD of {project_id}")
            raise ValueError(f"{prd_id} is not an open approved PRD of {project_id}")
        return stored, None, False
    if kind in ("fix", "chore"):
        from app.services import lines as lines_svc
        if line_id:
            return None, lines_svc.resolve_for_item(db, line_id, project_id), False
        line = lines_svc.get_line(db, project_id)
        if line is None:
            raise ValueError(lines_svc.NO_LINE)
        return None, line.id, True
    raise ValueError(
        "a feature filed through a link names an open, approved PRD; "
        "a fix or chore lands on the maintenance line")

#: What `severity` may hold (GRPH-1683). Empty = not recorded.
SEVERITIES = ["security"]

#: The dependency reason and the blocker text filing a blocking fix writes (GRPH-1696).
#: `release_when_blocking_fix_done` reads both. A manual blocker does not end with the suffix.
BLOCKING_FIX_REASON = "blocking fix"
BLOCKING_FIX_BLOCKER_SUFFIX = ": blocking fix filed on this item"

#: Dependency reason written when a blocker text names the items it waits on (GRPH-1530).
#: A manual note, a typed wait, and a blocking-fix filing do not use it. The fleet drain
#: matches the same key grammar and the same person/decision words; keep them together.
BLOCKER_DEP_REASON = "blocker"
_BLOCKER_KEY = re.compile(
    r"(?<![\w/.-])([A-Za-z][A-Za-z0-9]{1,3}-[RrPpAaLl]?\d+)(?![\w/.-])"
)
#: "owner" covers "the owner" and "the project owner" (GRPH-3410).
_PERSON_OR_DECISION = re.compile(r"\b(?:person|human|owner|decision)\b", re.IGNORECASE)

#: A request supplies its own verb. Keep the actor and the request in the same
#: sentence so that a subsequent "Deploy failed" cannot supply a step (GRPH-3352).
_BLOCKER_REQUEST = re.compile(
    r"\b(?:person|human|owner)\b(?:\s*/\s*\w+|\s+owner)?\s+(?:to|(?:has|needs)\s+to)\s+"
    r"|\b(?:person|human|owner)\b[^.!?;\n]*?\b(?:must|should|will|can)\s+"
    r"|\bplease\s+|\b(?:person|human|owner)\s*:\s*",
    re.IGNORECASE,
)
#: A state ("be available"), a placeholder ("do something") or a report
#: ("review is pending") does not name an action. A colon needs a target too.
_BLOCKER_ACTION = re.compile(
    r"(?!be\b|do\b|wait\b|act\b|help\b)[a-z]+(?:-[a-z]+)*"
    r"(?:\s+(?!is\b|was\b|has\b|failed\b|pending\b|something\b|anything\b)(?P<target>[\w`])"
    r"|(?=[,.!?;]|$))",
    re.IGNORECASE,
)
#: A subject followed by a present-tense action and its object, as in
#: "a person installs 2026.12.88".
_BLOCKER_ACTOR_ACTION = re.compile(
    r"\b(?:person|human|owner),?\s+(?!is\b|has\b|was\b|needs\b|waits\b|this\b)"
    r"[a-z]+s\s+[\w`]"
    # "a decision by <name or role>: <name> reads the spec" (GRPH-3410)
    r"|\bdecision\s+by\s+[^:.;\n]{1,80}:\s+[\w<>'-]+(?:\s+[\w<>'-]+)?\s+[a-z]+s\s+[\w`]",
    re.IGNORECASE,
)


#: A decision can name its subject instead of using a verb. "On Friday" supplies
#: a deadline, whereas "on the approach" supplies the question to settle.
_BLOCKER_DECISION = re.compile(
    r"\b(?:product|rollout|schema|release|design|deployment|pricing|scope)\s+decision\b"
    r"|\bdecision\s+(?:by\s+[^:.;\n]{1,80}:\s+(?:whether|which)\s+\w+|"
    r"between\s+\S+\s+and\s+\S+|"
    r"(?:(?:about|on)\s+)?(?:whether|which)\s+\w+|"
    r"(?:about|on)\s+(?:the|a|an|our)\s+\w+)",
    re.IGNORECASE,
)


def _blocker_states_a_step(text: str) -> bool:
    """A requested action or the subject of a decision, even alongside time or place."""
    if _BLOCKER_DECISION.search(text) or _BLOCKER_ACTOR_ACTION.search(text):
        return True
    for request in _BLOCKER_REQUEST.finditer(text):
        action = _BLOCKER_ACTION.match(text, request.end())
        if action and (action.group("target") or ":" not in request.group()):
            return True
    return False


#: The three exits an agent that finds a defect has. Every fix refusal quotes them.
FIX_EXITS = (
    "a defect has three exits: fix it on the item you hold (only when build.found_bug is "
    "fix_in_build); file a blocking fix on a PRD — create_item(kind=fix, prd_id=<the PRD>, "
    "blocks=<an item on that PRD>, description with ## Acceptance, touchpoints); or file it on "
    "the maintenance line — create_item(kind=fix, line_id=<get_context.maintenance_line.id>, "
    "description with ## Acceptance, touchpoints)")


def _check_severity(severity: str, kind: str | None) -> None:
    if severity not in SEVERITIES and severity != "":
        raise ValueError(
            f"invalid severity: {severity!r} — {', '.join(SEVERITIES)}, or empty for not recorded")
    if severity and kind != "fix":
        raise ValueError(
            f"severity={severity} is only for a fix (kind is {kind or 'empty'!r}); "
            "set kind=fix, or drop severity")


def is_filed_fix(db: Session, item) -> bool:
    """A fix filed under the GRPH-1683 rules: on the line, or a blocking fix on a PRD.

    A blocking fix is a `fix` on a PRD with no section and an item on that PRD depending on
    it. A historical fix with a section, or with nothing waiting on it, is neither, and keeps
    today's sign-off rule.
    """
    if item.kind != "fix":
        return False
    if item.line_id:
        return True
    return bool(item.prd_id) and not item.prd_section and has_blocking_dependency(db, item)


def check_fix_scope(*, kind: str | None, line_id: str | None, prd_id: str | None,
                    prd_section: str) -> None:
    """A fix must say where it lives (GRPH-1683).

    `create_item` may already have filled `line_id` from the project's maintenance line
    (GRPH-1798). This check does not look the line up itself: a fix that still has
    neither scope is refused, which is the behaviour when the project has no line.
    """
    if kind != "fix":
        return
    if not line_id and not prd_id:
        raise ValueError(f"a fix needs a scope: it has neither prd_id nor line_id. {FIX_EXITS}")
    if prd_id and not line_id and prd_section:
        raise ValueError(
            f"a blocking fix on a PRD carries no prd_section (got {prd_section!r}): it is not "
            "a section's work. Drop prd_section; to put it on a section, file a feature")


def check_fix_shape(*, description: str, touchpoints) -> None:
    """Acceptance and touchpoints a filed fix must carry; the refusal names which is missing."""
    from app.services.fleet import parse_acceptance
    missing = []
    if not parse_acceptance(description or "")[0]:
        missing.append("an acceptance clause (a list item under `## Acceptance` in the "
                       "description)")
    if not [t for t in (touchpoints or []) if isinstance(t, str) and t.strip()]:
        missing.append("a touchpoint (touchpoints=[...] naming the files the fix changes)")
    if missing:
        raise ValueError("a fix needs " + " and ".join(missing) + " before it can be filed")


#: The one maintenance item CI files when main's unweighted shard-weight count passes 25
#: (GRPH-2771). The title plus the `shard-weight` tag is how a call is recognised; the
#: stored row always carries the canonical tags, body and touchpoints below.
SHARD_WEIGHT_TITLE = "Refresh backend shard weights"
SHARD_WEIGHT_TAGS = ("bug", "maintenance", "shard-weight")
#: Anything except `done`. A refresh that landed does not block the next time main passes 25;
#: a `done` one still waiting to merge does (`landing_shard_weight_item`).
SHARD_WEIGHT_OPEN = ("backlog", "next", "in_progress", "review", "blocked")
#: How long a `done` refresh whose merge is not recorded holds off the next filing. Merges
#: follow sign-off within hours. A merge nobody records (by hand, on a box with no GitHub
#: link) would otherwise stop every later refresh, with nothing saying so.
SHARD_WEIGHT_LANDING_WAIT = timedelta(days=7)
SHARD_WEIGHT_TOUCHPOINTS = [
    "backend/tests/shard_weights.json",
    "backend/tests/sharding.py",
]
SHARD_WEIGHT_DESCRIPTION = (
    "Main has more than 25 backend test files with no measured shard weight "
    "(no entry, or an entry equal to the table median). That count is main's, "
    "so CI no longer fails a pull request for it. Measure the files as REFRESHING "
    "in backend/tests/sharding.py describes and write them into "
    "backend/tests/shard_weights.json.\n\n"
    "## Acceptance\n"
    "- The unweighted count of backend test files on main is 25 or fewer, "
    "and each file that was missing a weight has a measured entry in "
    "backend/tests/shard_weights.json.\n"
)


def shard_weight_request(args) -> bool:
    """True when this `create_item` call is asking for the shard-weight refresh item.

    Exact title, and the `shard-weight` tag. The server then ignores the caller's
    description, tags and touchpoints and writes the canonical item.
    """
    if not isinstance(args, dict):
        return False
    title = str(args.get("title") or "").strip()
    tags = {str(t).strip().lower() for t in (args.get("tags") or []) if isinstance(t, str)}
    return title == SHARD_WEIGHT_TITLE and "shard-weight" in tags


def _shard_weight_items(db: Session, project_id: str, *where) -> list[Item]:
    """The refresh items on this project's maintenance line that match `where`.

    `search_items` matches tags as an OR, so this filters the line in Python for all
    three tags and the canonical title.
    """
    from app.services import lines as lines_svc

    line = lines_svc.get_line(db, project_id)
    if line is None:
        return []
    rows = db.scalars(select(Item).where(
        Item.project_id == project_id,
        Item.line_id == line.id,
        Item.title == SHARD_WEIGHT_TITLE,
        *where,
    )).all()
    want = set(SHARD_WEIGHT_TAGS)
    return [it for it in rows
            if want <= {str(t).strip().lower() for t in (it.tags or [])}]


def open_shard_weight_item(db: Session, project_id: str) -> Item | None:
    """The open refresh item on this project's maintenance line, or None.

    A `done` item is not open. No line means there is nothing open, not that the
    count is fine.
    """
    rows = _shard_weight_items(db, project_id, Item.status.in_(SHARD_WEIGHT_OPEN))
    return rows[0] if rows else None


def landing_shard_weight_item(db: Session, project_id: str) -> Item | None:
    """A `done` refresh item whose pull request has not landed yet, or None (GRPH-3086).

    `done` is written at sign-off, before the merge. Until the merge, main is still over
    the limit although the refresh is finished, and filing then asks for the same work
    twice. "Not landed" is the stage record's `waiting_to_merge`: a pull request is on the
    record, with no merge receipt and no word from GitHub that it merged or closed. An
    item closed as a duplicate delivers nothing, so it is not waited for.
    """
    rows = _shard_weight_items(
        db, project_id, Item.status == "done",
        Item.done_at >= utcnow() - SHARD_WEIGHT_LANDING_WAIT)
    for it in rows:
        if it.delivered and flow_stages_svc.stage_for(db, it) == flow_stages_svc.WAITING_TO_MERGE:
            return it
    return None


def ensure_shard_weight_refresh(db: Session, project_id: str) -> dict:
    """Find the open refresh item, or file one on the project's maintenance line.

    Status `next`, tags bug and maintenance (plus `shard-weight`, so it is not confused
    with every other line bug), kind fix, no deadline. A second call while one is open,
    or is done and waiting to land on main, returns that row with `created` false.

    `agent_create` is false on purpose. CI holds no item, and `check_duplicates` would
    refuse the filing whenever any other open line item already touches
    `sharding.py` or `shard_weights.json` — which is most of the time — leaving main
    over the limit with nothing filed. The scope check still runs, because `kind` is
    explicitly `fix` and `line_id` is the project's line.
    """
    from app.services import lines as lines_svc

    line = lines_svc.get_line(db, project_id)
    if line is None:
        raise ValueError(lines_svc.NO_LINE)
    existing = (open_shard_weight_item(db, project_id)
                or landing_shard_weight_item(db, project_id))
    if existing is not None:
        return {"item": existing, "created": False}
    item = create_item(
        db,
        title=SHARD_WEIGHT_TITLE,
        description=SHARD_WEIGHT_DESCRIPTION,
        tags=list(SHARD_WEIGHT_TAGS),
        status="next",
        kind="fix",
        line_id=line.id,
        project_id=project_id,
        touchpoints=list(SHARD_WEIGHT_TOUCHPOINTS),
        agent_create=False,
        reporter={"name": "CI", "handle": "gate", "avatar": ""},
    )
    return {"item": item, "created": True}


def _blocked_item(db: Session, blocks: str | None, prd_id: str | None) -> Item:
    """The item on `prd_id` that a blocking fix holds up (the dependency's source)."""
    if not blocks:
        raise ValueError(
            "a blocking fix needs `blocks`: an item on the same PRD that depends on it, so the "
            f"fix is not filed with nothing waiting on it. {FIX_EXITS}")
    blocked = db.get(Item, keys.resolve_item(db, blocks) or blocks)
    if blocked is None:
        raise ValueError(f"blocks: unknown item {blocks!r}")
    if blocked.prd_id != prd_id:
        raise ValueError(
            f"blocks: {blocked.key} is not on the PRD this fix is filed on; name an item on "
            "that PRD (it may differ from the PRD you are building)")
    return blocked


def has_blocking_dependency(db: Session, item: Item) -> bool:
    """True if an item on `item`'s PRD depends on it."""
    from app.models import Link
    srcs = db.scalars(select(Link.a).where(Link.b == item.id, Link.type == "dependency")).all()
    return any((o := db.get(Item, a)) is not None and o.prd_id == item.prd_id for a in srcs)


def lines_svc_resolve(db: Session, line_id: str, project_id: str) -> str:
    from app.services import lines as lines_svc
    return lines_svc.resolve_for_item(db, line_id, project_id)


def _open_overlaps(db: Session, *, line_id: str | None, prd_id: str | None,
                   touchpoints, exclude=()) -> list[Item]:
    """Open items on the same scope (the line, else the PRD) sharing a touchpoint (GRPH-1695).

    `exclude` are ids that are not candidate duplicates: the item a blocking fix holds and
    the item the fix was found during — a fix usually touches exactly their files."""
    from app.services.clustering import shared_touchpoints
    scope = Item.line_id == line_id if line_id else Item.prd_id == prd_id
    rows = db.scalars(select(Item).where(scope, Item.status != "done")).all()
    return [o for o in rows if o.id not in set(exclude)
            and shared_touchpoints(o.touchpoints or [], touchpoints or [])]


def check_duplicates(db: Session, *, line_id: str | None, prd_id: str | None,
                     touchpoints, distinct_from, exclude=(),
                     describe: bool = False) -> list[tuple[Item, str]]:
    """Refuse a fix overlapping an open item on its scope unless every overlap is named in
    `distinct_from` with a reason. Returns the (item, reason) pairs to link.

    `describe` (GRPH-2896): the filer came through a project link and may not be able to
    read the items it is told to distinguish, so the refusal carries each one's title and
    touchpoints — enough to write the reason without a read the link does not allow."""
    named: list[tuple[Item, str]] = []
    for entry in distinct_from or []:
        ref = entry.get("id") if isinstance(entry, dict) else None
        reason = entry.get("reason") if isinstance(entry, dict) else None
        if not isinstance(ref, str) or not isinstance(reason, str) or not reason.strip():
            raise ValueError("distinct_from entries are {id, reason}, and the reason says in "
                             f"what way the fix is not a duplicate; got {entry!r}")
        other = db.get(Item, keys.resolve_item(db, ref) or ref)
        if other is None:
            raise ValueError(f"distinct_from: unknown item {ref!r}")
        named.append((other, reason.strip()))
    overlaps = _open_overlaps(db, line_id=line_id, prd_id=prd_id, touchpoints=touchpoints,
                              exclude=exclude)
    left = [o for o in overlaps if o.id not in {n.id for n, _ in named}]
    if left:
        if describe:
            named_list = "; ".join(
                f"{o.key} {o.title!r} (touchpoints: {', '.join(o.touchpoints or []) or 'none'})"
                for o in left)
        else:
            named_list = ", ".join(o.key for o in left)
        raise ValueError(
            "possible duplicate: open items on this scope already touch the same files: "
            + named_list
            + ". Resubmit with distinct_from=[{id, reason}] naming each, with why the fix is "
            "not the same work")
    return named


def resolve_found_during(db: Session, *, found_during: str | None,
                         held: list[Item]) -> Item | None:
    """The item a fix was found on: named, else the one item the caller holds (GRPH-1695)."""
    if found_during:
        item = db.get(Item, keys.resolve_item(db, found_during) or found_during)
        if item is None:
            raise ValueError(f"found_during: unknown item {found_during!r}")
        return item
    if len(held) > 1:
        raise ValueError("you hold more than one item, so say which one this fix was found "
                         "during: found_during=<one of " + ", ".join(h.key for h in held) + ">")
    return held[0] if held else None


def found_during_of(db: Session, item: Item) -> str | None:
    """Key of the item `item` was found on, or None (not recorded)."""
    from app.models import Link
    b = db.scalar(select(Link.b).where(Link.a == item.id, Link.type == "found_during"))
    other = db.get(Item, b) if b else None
    return other.key if other is not None else None


def refuse_overlap_with_held(db: Session, *, touchpoints, held: list[Item],
                             project_id: str) -> None:
    """`build.found_bug` under `fix_in_build`: a new fix over the files of an item the caller
    holds is fixed on that item, not filed (GRPH-1682). `file_ticket` does not refuse."""
    from app.services import rule_toggles
    from app.services.clustering import shared_touchpoints
    if rule_toggles.found_bug_mode(db, project_id) != "fix_in_build":
        return
    hit = [h for h in held if shared_touchpoints(h.touchpoints or [], touchpoints or [])]
    if hit:
        raise Refused(
            409, f"{rule_toggles.FOUND_BUG_RULE} is fix_in_build: this fix touches the files of "
            f"{hit[0].key}, which you hold. Fix the bug on {hit[0].key} instead of filing a "
            "ticket for it", rule_id=rule_toggles.FOUND_BUG_RULE)


def refuse_review_over_open_fix(db: Session, item: Item) -> None:
    """`build.found_bug` under `file_ticket`: the held item does not reach review while its
    diff touches a path on an open fix found during it (GRPH-1682)."""
    from app.models import Link
    from app.services import rule_toggles
    from app.services.clustering import shared_touchpoints
    if rule_toggles.found_bug_mode(db, item.project_id) != "file_ticket":
        return
    ids = db.scalars(select(Link.a).where(Link.b == item.id, Link.type == "found_during")).all()
    for fid in ids:
        fix = db.get(Item, fid)
        if (fix is not None and fix.kind == "fix" and fix.status != "done"
                and shared_touchpoints(item.touchpoints or [], fix.touchpoints or [])):
            raise Refused(
                409, f"{rule_toggles.FOUND_BUG_RULE} is file_ticket: {item.key} cannot move to "
                f"review while its diff touches a path on open fix {fix.key}. Finish {fix.key}, "
                "or take those paths out of this item's diff",
                rule_id=rule_toggles.FOUND_BUG_RULE)


def _default_kind(tags) -> str:
    """The kind an item gets when its creator does not say: `fix` for a `bug`-tagged item,
    otherwise empty (not recorded). Never `feature` — that is only ever declared."""
    if any(isinstance(t, str) and t.strip().lower() == "bug" for t in (tags or [])):
        return "fix"
    return ""
DEFAULT_LEASE_SECONDS = 600  # a claim with no heartbeat within this window is reclaimable


def _stored_prd_id(db: Session, prd_id: str | None, project_id: str | None = None) -> str | None:
    """The frozen id a caller's PRD key means, for storing in `Item.prd_id`.

    `keys` resolves the entity a call *addresses*; this covers the entity a call
    *references*. Without it a caller who passes a live rendering (`GRPH-P12`) freezes
    that rendering into the row, and `coverage` — the one place that joins on the raw
    string — stops seeing the item. Reads hide it: `_key_of` renders a dangling
    reference back as itself, so the item looks correctly linked from every surface.

    Unresolvable values are stored as given rather than dropped, matching how the rest
    of the resolve path degrades: a dangling reference is recoverable, a silently
    discarded link is not.

    **A key that resolves into ANOTHER project is refused** (GRPH-457). `resolve_prd` is
    global, so `create_item(project_id="gliphy-board", prd_id="GRPH-P22")` resolved cleanly
    against a PRD in `agentledger` and froze it into the row. That is worse than the dangling
    case the paragraph above describes, because the reference resolves — so it looks *more*
    correct, while `prd_coverage` is project-scoped and never counts the item under the PRD
    it names. An item that reads as linked on every surface and contributes to no PRD's
    coverage anywhere is an absence reading as clean, in the traceability surface PRD-12
    exists to make trustworthy.

    Loud rather than normalised, for the reason the store-as-given branch is loud in the
    other direction: there is no supported meaning for a cross-project reference — numbering
    and identity are per-project — so quietly dropping it would hide a caller's mistake
    instead of correcting it.

    A stored id is unique per project, not per box (GRPH-2537). Console ids such as
    ``PRD-2`` exist in more than one project. With ``project_id`` given, the reference is
    resolved by ``keys.resolve_prd_in``: a display key is read first, and a key that names
    another project's PRD returns None instead of the bare stored id. Looking that bare id
    up in this project would find this project's different document and store it
    (GRPH-2741). The call is refused only when that resolve returns None and some other
    project holds the resolved id. A bare id this project holds is this project's row.
    The owner is the project of the row the key names, not of an arbitrary row holding
    the stored id (GRPH-2723); only a legacy key whose mapped id is shared names no row,
    and its id is asked of this project first.

    ``resolve_prd`` itself stays global on purpose. It also resolves the entity a call
    *addresses*, and ``prd_coverage("GRPH-P22")`` legitimately crosses projects because the
    caller may not hold that project as their key's default. It is not used to decide
    which row a project-scoped write stores.
    """
    if not prd_id:
        return prd_id
    if not project_id:
        resolved = keys.resolve_prd(db, prd_id)
        return resolved if resolved is not None else prd_id
    owned = keys.resolve_prd_in(db, prd_id, project_id)
    if owned is not None:
        return owned
    # None is either a dangling reference or a key that names another project's PRD.
    # Do not db.get(Prd, (project_id, resolve_prd(...))) for a key that names a row:
    # resolve_prd drops the project, and this project may hold the same stored id as a
    # different document. The owner is the project of the row the key names (GRPH-2723).
    row = keys.find(db, prd_id, "prd")
    if row is not None and row.project_id == project_id:
        # A legacy key naming this project's unique row without being the stored id.
        return row.id
    if row is None:
        # Only a legacy key whose mapped id is shared (or gone) names no row. Its id is
        # asked of the caller's own project first, which is not a guess (the get_prd rule,
        # GRPH-2674); an id held only elsewhere still falls to the refusal below.
        resolved = keys.resolve_prd(db, prd_id)
        if resolved is not None:
            here = db.get(Prd, (project_id, resolved))
            if here is not None:
                return here.id
    other = _prd_held_by_another_project(db, prd_id, project_id)
    if other:
        raise ValueError(
            f"{prd_id} belongs to project {other!r}, not {project_id!r} — an item "
            "cannot reference a PRD in another project. PRD numbering is per-project, "
            "so this key means a different document here or nothing at all."
        )
    return prd_id


def _prd_held_by_another_project(db: Session, ref: str, project_id: str) -> str | None:
    """A project other than ``project_id`` that holds the PRD ``ref`` names, or None.

    A display key names one row even when its stored id is shared, so the owner is that
    row's project. A bare id that ``find`` will not guess (two rows) still counts when
    some other project holds the id string.
    """
    row = keys.find(db, ref, "prd")
    if row is not None and row.project_id != project_id:
        return row.project_id
    resolved = keys.resolve_prd(db, ref)
    candidate = resolved if resolved is not None else ref
    return db.scalar(
        select(Prd.project_id).where(Prd.id == candidate, Prd.project_id != project_id)
    )


def list_items(db: Session, project_id: str | None = None, status: str | None = None,
               *, open_only: bool = False, light: bool = False) -> list[Item]:
    """`open_only` leaves done items out in the query. A caller that keeps only open work paid
    for every finished item's body and evidence first (GRPH-2970).

    `light` leaves the bodies (evidence, description, bounce reason) unloaded (GRPH-3206), for
    a caller that reads none of them. One that reads a body on some rows after all should
    `load_whole` those rows first: reading it row by row is one select per row."""
    stmt = select(Item)
    if light:
        stmt = stmt.options(
            defer(Item.evidence), defer(Item.description), defer(Item.bounce_reason))
    if project_id:
        stmt = stmt.where(Item.project_id == project_id)
    if status:
        stmt = stmt.where(Item.status == status)
    if open_only:
        stmt = stmt.where(Item.status != "done")
    stmt = stmt.order_by(Item.sort_order.asc(), Item.created_at.desc())
    return list(db.scalars(stmt).all())


def load_whole(db: Session, items: list[Item]) -> None:
    """Fill the bodies `items` were read without, in one statement per chunk rather than one
    per row and body. A select fills what is unloaded on an instance the session holds."""
    bodies = {"evidence", "description", "bounce_reason"}
    ids = [i.id for i in items if bodies & sa_inspect(i).unloaded]
    for start in range(0, len(ids), _VERSION_CHUNK):
        db.scalars(select(Item).where(Item.id.in_(ids[start:start + _VERSION_CHUNK]))).all()


def list_items_done_light(db: Session, project_id: str | None = None) -> list[Item]:
    """`list_items`, same rows and order, without the bodies of the done ones (GRPH-2970).

    For a reader that needs a done item's status, links or touchpoints but not its text. Nearly
    every item of a long-lived project is done, and their evidence was most of what such a read
    cost. Open items are loaded whole first, and the second select then returns those same
    instances. A body that is read on a done item after all is fetched when it is read."""
    whole = list_items(db, project_id=project_id, open_only=True)
    stmt = select(Item).options(
        defer(Item.evidence), defer(Item.description), defer(Item.bounce_reason))
    if project_id:
        stmt = stmt.where(Item.project_id == project_id)
    items = list(db.scalars(stmt.order_by(Item.sort_order.asc(), Item.created_at.desc())))
    del whole  # held until here: the identity map keeps its objects weakly
    return items


#: What a `claims=true` search row carries (GRPH-3628): what gbfleet's `item_status` reads of
#: the whole project. None of it is evidence or a description, which were most of the cost.
CLAIM_FIELDS = (
    "id", "status", "claimed_by", "claimed_at", "touchpoints", "branch", "bounce_reason",
    "backport",
)


def load_claims(db: Session, items: list[Item]) -> None:
    """Fill `bounce_reason` on rows read without it, one statement per chunk. Evidence and
    description stay unloaded."""
    ids = [i.id for i in items if "bounce_reason" in sa_inspect(i).unloaded]
    for start in range(0, len(ids), _VERSION_CHUNK):
        db.scalars(select(Item).options(defer(Item.evidence), defer(Item.description))
                   .where(Item.id.in_(ids[start:start + _VERSION_CHUNK]))).all()


def claim_dict(item: Item) -> dict:
    """`CLAIM_FIELDS` of one item, each rendered as `item_dict` renders it, and omitted where
    `item_dict` omits it."""
    out = {
        "id": item.key,
        "status": item.status,
        "claimed_by": item.claimed_by,
        "claimed_at": int(item.claimed_at.timestamp()) if item.claimed_at else "",
        "touchpoints": item.touchpoints or [],
    }
    if (item.branch or "").strip():
        out["branch"] = item.branch
    if item.bounce_reason:
        out["bounce_reason"] = item.bounce_reason
    if item.backport_public:
        out["backport"] = item.backport_public
    return out


@contextmanager
def batched_row_lookups(db: Session, items: list[Item]):
    """Hold what a rendered row looks up, for the length of the render (GRPH-1898).

    A list row renders `prd_id` as the PRD's key, `question_state` from the row's
    dependency waits, and a decision wait's ruling identity. Read a row at a time, each
    costs statements of its own: a 400-row project measured 135 of them for one page —
    80 PRD lookups and 51 link queries — against the 7 a flat read needs.

    Yields the referenced PRDs, and holding them IS the fix rather than a formality: the
    identity map keeps objects weakly, so a PRD nothing else references is collected the
    moment its key is rendered and the next row queries it again.

    The select takes EVERY row holding these ids, across all projects, and registers that
    completeness on the session: a stored PRD id can be shared by two projects (GRPH-2537),
    so `LedgerSession.get` answers a string id from the identity map only while this
    registration says the map holds the whole set — one row is the row, two are the
    ambiguity it must refuse. Without it the get queries per rendered row and the page is
    N+1 again.
    """
    from app.services import harness as harness_svc
    from app.services import waits as waits_svc

    prd_ids = {i.prd_id for i in items if i.prd_id}
    held = list(db.scalars(select(Prd).where(Prd.id.in_(prd_ids)))) if prd_ids else []
    # By id, so a lookup does not walk every object the session holds: on a page of thousands
    # of rows that walk, once per row, cost more than the statements it saved (GRPH-2972).
    rows: dict[str, list[Prd]] = {prd_id: [] for prd_id in prd_ids}
    for prd in held:
        rows[prd.id].append(prd)
    db.info.setdefault("gb_complete_ids", {})[Prd] = rows
    try:
        with waits_svc.batched(db, items), flow_stages_svc.batched_review_since(db, items), \
                batched_holders(db, items), harness_svc.batched_publish_pending(db, items):
            yield held
    finally:
        db.info.get("gb_complete_ids", {}).pop(Prd, None)


_HOLDERS_KEY = "gb_item_holders"


@contextmanager
def batched_holders(db: Session, items: list[Item]):
    """Every holder's Agent row for a page of items, in ONE statement (GRPH-2942).

    `holder_identity` reads this map while it is set, so a list of claimed rows does not
    look an agent up per row. Nested use keeps the outer map.
    """
    if _HOLDERS_KEY in db.info:
        yield
        return
    ids = {i.claimed_by for i in items if i.claimed_by}
    agents = {a.id: a for a in db.scalars(select(Agent).where(Agent.id.in_(ids)))} if ids else {}
    db.info[_HOLDERS_KEY] = agents
    try:
        yield
    finally:
        db.info.pop(_HOLDERS_KEY, None)


def holder_identity(db: Session | None, item: Item) -> dict | None:
    """Who holds the item, with the vendor and model they declared (GRPH-2942, PRD-144).

    `{agent, vendor, model}`, or None when nobody holds it. The holder is `claimed_by`,
    the builder's lease, which stays the builder's through review. A vendor or model the
    agent never declared is `undeclared` — the same word the Live roster uses — so a face
    is still drawn for a claimed row, never a guess at a family.
    """
    holder = item.claimed_by
    if not holder:
        return None
    from app.services.live_stage import agent_identity  # local: live_stage imports this module

    cache = db.info.get(_HOLDERS_KEY) if db is not None else None
    if cache is not None and holder in cache:
        row = cache[holder]
    elif cache is not None:
        row = None
    else:
        row = db.get(Agent, holder) if db is not None else None
    return {"agent": holder, **agent_identity(row)}


def get_item(db: Session, item_id: str) -> Item | None:
    return db.get(Item, keys.resolve_item(db, item_id) or item_id)


def default_maintenance_line(db: Session, *, kind: str | None, explicit_kind: bool,
                             agent_create: bool, prd_id: str | None,
                             line_id: str | None, project_id: str) -> tuple[str | None, bool]:
    """GRPH-1798. A filed fix with neither scope lands on the project's maintenance line.

    An explicit `prd_id` or `line_id` is returned unchanged. A project with no line
    returns the caller's `line_id` and False, so the scope refusal is unchanged.

    Only a filed fix takes the default: an explicit `kind=fix`, or any fix an agent
    files (a `bug` tag defaults kind there too). A non-agent bug-tagged default is
    the historical path that predates the filing rules and stays unscoped.
    """
    if kind != "fix" or not (explicit_kind or agent_create) or prd_id or line_id:
        return line_id, False
    from app.services import lines as lines_svc
    line = lines_svc.get_line(db, project_id)
    if line is None:
        return line_id, False
    return line.id, True


def normalize_item_repo(raw: str | None) -> str | None:
    """The repository an item names, in `Project.repo_url`'s spelling (GRPH-2690).

    None or blank is "the project's first repository" and stores NULL. Anything else must
    look like `host/owner/name`; a malformed value raises ValueError naming it.
    """
    from app.services.projects import normalize_repo_url

    return normalize_repo_url(raw)


def project_repos(db: Session, items: list[Item]) -> dict[str, str | None]:
    """`{project id: repo_url}` for the projects `items` belong to, in one statement
    (GRPH-3206). Hand it to `builds_in` when asking for many items: without it each item
    with no `repo` of its own reads its project row."""
    from app.models import Project

    ids = {it.project_id for it in items}
    if not ids:
        return {}
    return {pid: url for pid, url in db.execute(
        select(Project.id, Project.repo_url).where(Project.id.in_(ids)))}


def item_repo(db: Session, item: Item,
              project_repos: dict[str, str | None] | None = None) -> str | None:
    """The repository `item` builds in: its own, else its project's first (GRPH-2690).

    None when neither says: the item names none and the project never set `repo_url`.
    That is "unknown", not "no repository" — `builds_in` lets every drain take it.
    `project_repos` is `project_repos(...)`'s answer when the caller has read it.
    """
    if item.repo:
        return item.repo
    if project_repos is not None:
        return project_repos.get(item.project_id) or None
    from app.models import Project

    project = db.get(Project, item.project_id)
    return (project.repo_url or None) if project is not None else None


def builds_in(db: Session, item: Item, repo: str | None,
              project_repos: dict[str, str | None] | None = None) -> bool:
    """Is `item` for the repository `repo`? The rule a drain pinned to `repo` claims by.

    No `repo` (an unpinned drain) takes every item, as before GRPH-2690. An item whose
    repository cannot be told (`item_repo` is None) is taken too: "cannot tell" must not
    strand work that only one repository ever existed for.
    """
    if not repo:
        return True
    want = normalize_item_repo(repo)
    have = item_repo(db, item, project_repos)
    return have is None or have == want


def rendered_keys(db: Session, ids: list[str]) -> dict[str, str]:
    """`{stored id: rendered key}` for items, one narrow statement per chunk (GRPH-3206).

    A key renders from its project's CURRENT tag (PRD-13), so the tag is joined in. An id
    that is no item is absent. For a boundary that renders many keys: `db.get(Item, id).key`
    per id is a whole-row select each, body and evidence included, and a project read."""
    from app import tagging
    from app.models import Project

    out: dict[str, str] = {}
    wanted = list(dict.fromkeys(ids))
    for start in range(0, len(wanted), _VERSION_CHUNK):
        for stored, number, tag in db.execute(
                select(Item.id, Item.number, Project.tag)
                .join(Project, Project.id == Item.project_id)
                .where(Item.id.in_(wanted[start:start + _VERSION_CHUNK]))):
            out[stored] = tagging.render(tag, "item", number)
    return out


def create_item(
    db: Session,
    *,
    title: str,
    description: str = "",
    tags: list[str] | None = None,
    effort: int = 0,
    status: str = "backlog",
    project_id: str = "core",
    reporter: dict | None = None,
    date: str = "",
    touchpoints: list[str] | None = None,
    prd_id: str | None = None,
    prd_section: str = "",
    fidelity: str = "low",
    commit: bool = True,
    question: str | None = None,
    options: list[str] | None = None,
    issue: str | None = None,
    recommended: str | None = None,
    recommended_text: str | None = None,
    recommended_reason: str | None = None,
    kind: str | None = None,
    line_id: str | None = None,
    severity: str = "",
    blocks: str | None = None,
    agent_create: bool = False,
    question_kind: str | None = None,
    subject: str | None = None,
    distinct_from: list | None = None,
    found_during: str | None = None,
    held: list[Item] | None = None,
    through_link: dict | None = None,
    waiting_item_id: str | None = None,
    actor_role: str | None = None,
    submitted_by: str | None = None,
    repo: str | None = None,
    idempotency_key: str | None = None,
) -> Item:
    """Create a tracked item.

    `repo` is the repository it builds in (GRPH-2690); None or blank is the project's first.

    `kind` unset (None) takes `_default_kind(tags)`; an explicit `""` records "not recorded".

    `question`/`options` file it as a structured decision wait (`waits.set_decision`).
    `question_kind` and `subject` describe that question (GRPH-3108): an unknown kind is refused,
    and a subject with a question open on it in this project is refused (`waits.SubjectOpen`).
    The last answered question on the subject is left in `db.info["subject_answered_before"]`
    for the reply; it is not a column.

    ``commit=False`` leaves the row flushed but uncommitted so a caller can make the item
    and something that references it one transaction — `accept_request` needs the item and
    its link to land together, because an item that exists while its request still sits in
    the triage queue reads as untriaged work that is already on the board.

    ``idempotency_key``, when set, is written into that same transaction (GRPH-2788).
    A decision wait keeps ``commit=False``; `attach_to_claim` commits the item and the
    key together. Remembering the key after this returns is too late: link inference
    runs after the commit, and a retry in that window is refused as a duplicate of the
    row this call just made.
    """
    if status not in STATUSES:
        raise ValueError(f"invalid status: {status}")
    if status == "done":
        # Constructor used to assign `done` with empty evidence (GRPH-543 bounce). Completing
        # is a transition, not a birth status — create as backlog/next and go through
        # update_item or sign_off.
        raise MissingAttestation(
            "cannot create an item as done: `done` needs an `attestation` receipt naming "
            "the adapter, the commit it binds to, and at least one predicate that passed — "
            "written by a key with the `gate` scope (CI, or a reviewer via sign_off). "
            "Create as backlog or next, then complete it"
        )
    if fidelity not in FIDELITIES:
        raise ValueError(f"invalid fidelity: {fidelity}")
    explicit_kind = kind is not None
    kind = _default_kind(tags) if kind is None else kind
    _check_kind(kind)
    check_kind_for_next(status, kind)
    severity = severity or ""
    _check_severity(severity, kind)
    if db.get(Project, project_id) is None:
        raise ValueError(f"unknown project: {project_id!r}")
    answered_before: Item | None = None
    if question_kind is not None or subject is not None:
        from app.services import waits as waits_svc
        waits_svc.check_question_kind(question_kind)
        subject = waits_svc.normalize_subject(subject)
        if subject:
            if not (question or "").strip():
                raise ValueError(
                    "`question_kind` and `subject` describe a question: send `question`")
            open_q, answered_before = waits_svc.subject_questions(db, project_id, subject)
            if open_q is not None:
                raise waits_svc.SubjectOpen(subject, open_q)
    if through_link is not None:
        prd_id, line_id, line_defaulted = _place_through_link(
            db, project_id=project_id, kind=kind, prd_id=prd_id, line_id=line_id)
    else:
        line_id, line_defaulted = default_maintenance_line(
            db, kind=kind, explicit_kind=explicit_kind, agent_create=agent_create,
            prd_id=prd_id, line_id=line_id, project_id=project_id)
    check_line(line_id, prd_id, kind, allow_chore=through_link is not None)
    home = (through_link or {}).get("project_id")
    waiter: Item | None = None
    if waiting_item_id:
        if through_link is None:
            raise ValueError(
                "waiting_item_id is only for an item filed through a project link")
        waiter = db.get(Item, keys.resolve_item(db, waiting_item_id) or waiting_item_id)
        if waiter is None or waiter.project_id != home:
            raise ValueError(
                f"{waiting_item_id} is not an item of the linking project {home}")
    blocked = None
    distinct: list[tuple[Item, str]] = []
    origin: Item | None = None
    # An explicit `fix`, or any `fix` an agent files (a bug tag defaults it there too), is a
    # filed fix (GRPH-1683). Only a non-agent caller's bug-tagged default predates the rules.
    # A fix filed through a link onto an approved PRD is that PRD's work, not a blocking fix:
    # it does not need `blocks` and it may name a section (GRPH-2577).
    if kind == "fix" and (explicit_kind or agent_create):
        if through_link is None:
            check_fix_scope(kind=kind, line_id=line_id, prd_id=prd_id, prd_section=prd_section)
        if agent_create:
            check_fix_shape(description=description, touchpoints=touchpoints)
        if through_link is None and prd_id and not line_id:
            blocked = _blocked_item(db, blocks, _stored_prd_id(db, prd_id, project_id))
        if agent_create:
            origin = resolve_found_during(db, found_during=found_during, held=held or [])
            refuse_overlap_with_held(db, touchpoints=touchpoints, held=held or [],
                                     project_id=project_id)
            with _timed("duplicate_check"):
                distinct = check_duplicates(
                    db, line_id=lines_svc_resolve(db, line_id, project_id) if line_id else None,
                    prd_id=_stored_prd_id(db, prd_id, project_id), touchpoints=touchpoints,
                    distinct_from=distinct_from,
                    exclude=[x.id for x in (blocked, origin) if x is not None],
                    describe=through_link is not None)
    elif blocks:
        raise ValueError("blocks is only for a blocking fix (kind=fix with prd_id)")
    if line_id:
        line_id = lines_svc_resolve(db, line_id, project_id)
    if _tags_carry_backport(tags):
        _refuse_backport_mark(db, submitted_by, actor_role)
    effort_val = int(effort or 0)
    if effort_val < 0:
        raise ValueError(f"negative effort: {effort_val}")
    insert_started = time.perf_counter()
    max_order = db.scalar(select(func.max(Item.sort_order))) or 0
    # The id is frozen identity; `number` is what the key renders from (PRD-13).
    item_id, number = keys.mint(db, project_id, "item")
    item = Item(
        id=item_id,
        number=number,
        project_id=project_id,
        title=title,
        description=description or "",
        tags=tags or [],
        touchpoints=touchpoints or [],
        effort=effort_val,
        status=status,  # done refused above via MissingAttestation
        sort_order=max_order + 1,
        reporter=reporter or {},
        date=date,
        prd_id=_stored_prd_id(db, prd_id, project_id),
        line_id=line_id or None,
        prd_linked_at=utcnow() if prd_id else None,
        prd_section=prd_section or "",
        fidelity=fidelity,
        kind=kind,
        severity=severity,
        repo=normalize_item_repo(repo),
        filed_from_project_id=home if through_link is not None else None,
        filed_by_agent_id=(through_link or {}).get("agent_id") if through_link else None,
        filed_by_key_id=(through_link or {}).get("key_id") if through_link else None,
        filed_waiting_item_id=waiter.id if waiter is not None else None,
    )
    if _tags_carry_backport(item.tags):
        item.backport = marked_backport_column()
    from app.services import areas as areas_svc
    areas_svc.refresh_item(db, item)
    if question or options or question_kind or subject:
        from app.services.fleet import is_credential
        from app.services.waits import asker_facts, set_decision
        # GRPH-3109. Who asked, when an agent did: a bare credential (`key:<name>`) is no agent.
        asker = submitted_by if submitted_by and not is_credential(submitted_by) else None
        # GRPH-3347. Snapshot what the asker ran on, as known at filing; "" when not declared.
        facts = asker_facts(db, asker)
        set_decision(item, question, options, question_kind=question_kind, subject=subject,
                     asked_by=asker, asker_model=facts["model"], asker_harness=facts["harness"],
                     issue=issue, recommended=recommended, recommended_text=recommended_text,
                     recommended_reason=recommended_reason)
    db.add(item)
    if blocked is not None or waiter is not None:
        from app.models import Link
        db.flush()
        # In the same transaction as the fix: a blocking fix with nothing waiting on it is
        # the state this refuses.
        if blocked is not None:
            db.add(Link(project_id=blocked.project_id, a=blocked.id, b=item.id, type="dependency",
                        reason=BLOCKING_FIX_REASON, confidence=1.0))
        if waiter is not None:
            db.add(Link(project_id=waiter.project_id, a=waiter.id, b=item.id, type="dependency",
                        reason="filed through a project link", confidence=1.0))
    if distinct or origin is not None:
        from app.models import Link
        db.flush()
        for other, reason in distinct:
            db.add(Link(project_id=item.project_id, a=item.id, b=other.id, type="semantic",
                        reason=reason, confidence=1.0))
        if origin is not None:
            db.add(Link(project_id=item.project_id, a=item.id, b=origin.id,
                        type="found_during", reason="found during", confidence=1.0))
    if through_link is not None:
        # The filed item starts against the contract on this link, if there is
        # one. A later version holds it. No contract leaves the stamp null.
        from app.services import project_links as project_links_svc
        project_links_svc.stamp_started(db, item)
    # GRPH-2788. In this commit, before link inference. `sync_code_links` runs
    # after the commit and can outlast a client timeout; a retry in that window
    # must find the key rather than this row.
    if idempotency_key:
        from app.services.idempotency import remember as remember_idem
        remember_idem(db, idempotency_key, "create_item", item.id, commit=False)
    timer = _CREATE_TIMER.get()
    if timer is not None:
        timer("insert", time.perf_counter() - insert_started)
    if item.description:
        from app.services import citations as citations_svc
        with _timed("citations"):
            db.flush()
            # GRPH-3007: in the same transaction; a failure here never refuses the item.
            citations_svc.record(db, project_id=item.project_id, source_kind="item",
                                 source_id=item.id, body=item.description)
    with _timed("insert"):
        if commit:
            db.commit()
            db.refresh(item)
        else:
            db.flush()  # assigns the row without ending the caller's transaction
    # GRPH-1696: the holder stops when they are the blocked item. A dependency written after
    # the fact does not retract a lease; filing the blocking fix does. A held item is one the
    # caller holds (`held` is built from the caller's own claims), so another agent's lease on
    # the blocked item is never touched.
    if blocked is not None and agent_create and any(h.id == blocked.id for h in held or []):
        holder = blocked.claimed_by
        if holder and release_item(db, blocked.id, holder, to_status="blocked",
                                   reason=f"blocked by the fix {item.key} it filed") is not None:
            blocked.blocker = f"{item.key}{BLOCKING_FIX_BLOCKER_SUFFIX}"
            if commit:
                db.commit()
                db.refresh(item)
            else:
                db.flush()
    if item.touchpoints:
        batch = _CODE_LINK_BATCH.get()
        if batch is not None:
            batch.append(item)
        else:
            from app.services.clustering import sync_code_links
            with _timed("related_links"):
                # GRPH-3139. `commit=False` keeps the caller's one transaction: these
                # links used to commit it, one link at a time.
                sync_code_links(db, item, commit=commit)
    if any(isinstance(t, str) and t.strip().lower() == "bug" for t in (item.tags or [])):
        from app.services import harness as harness_svc
        with _timed("activity"):
            harness_svc.on_bug_filed(db, item)
            if commit:
                db.commit()
    if answered_before is not None:
        # Reply-only, like line_defaulted (GRPH-3108): the earlier question and its answer.
        from app.services.waits import earlier_answer
        db.info.setdefault("subject_answered_before", {})[item.id] = earlier_answer(answered_before)
    if line_defaulted:
        # Reply-only. Not a column: a later read of the row must not say the line was
        # defaulted, and a refresh must not drop the flag before the caller serializes.
        db.info.setdefault("line_defaulted", set()).add(item.id)
    if commit:
        from app.services import negotiations
        negotiations.recheck_project(db, item.project_id)
    return item


_EVIDENCE_KINDS = {"test", "url", "screenshot", "health", "note", "sabotage", "attestation", "lesson",
                   "recheck"}

#: The `recheck` receipt (GRPH-2843, P143 "Re-review of conflicted hunks"). After a rebase
#: that conflicted, the drain records which hunks the resolution changed: the head they are
#: read against and a list of `{path, start_line, end_line}` on that head. The entry is the
#: contract between the drain, the reviewer's brief and the sign-off.
RECHECK_KIND = "recheck"
_RECHECK_FIELDS = ("commit", "hunks")


def _normalize_hunks(raw) -> list[dict] | None:
    """A `recheck` receipt's hunks as `[{path, start_line, end_line}]`, or None when malformed.

    An EMPTY list is a valid answer: the resolved head is exactly what git replays, so
    nothing is left to recheck. A missing list, or one entry that is not a path with two
    line numbers, is not that answer and makes the whole receipt a note. Line 0 names a
    file with no line to point at (removed, or binary).
    """
    if not isinstance(raw, list):
        return None
    out: list[dict] = []
    for h in raw:
        if not isinstance(h, dict):
            return None
        path = str(h.get("path") or "").strip()
        start, end = h.get("start_line"), h.get("end_line")
        if not path or any(not isinstance(n, int) or isinstance(n, bool) for n in (start, end)):
            return None
        if start < 0 or end < start:
            return None
        row = {"path": path, "start_line": start, "end_line": end}
        if row not in out:
            out.append(row)
    return out


def hunk_label(hunk: dict) -> str:
    """How a recheck hunk is named in prose and in a sign-off: `path:start-end`."""
    return f"{hunk.get('path')}:{hunk.get('start_line')}-{hunk.get('end_line')}"

# What a `sabotage` receipt must carry to be one (GRPH-321). Without these it is a `note`
# wearing a stronger name, and a gate that counted it would be satisfied by prose.
_SABOTAGE_FIELDS = ("claim", "mutation", "tests_failed")

# The run a `test` receipt may describe as fields (GRPH-1271). `scope` is the full suite or
# not; `passed` / `failed` / `skipped` are pytest's summary counts.
_TEST_SCOPES = ("full", "partial")
_TEST_COUNTS = ("passed", "failed", "skipped")


def _test_run_fields(e: dict) -> dict:
    """The valid structured run fields of a `test` receipt; an invalid one is left out."""
    out: dict = {}
    engine = e.get("engine")
    if isinstance(engine, str) and engine.strip():
        out["engine"] = engine.strip().lower()
    scope = e.get("scope")
    if isinstance(scope, str) and scope.strip().lower() in _TEST_SCOPES:
        out["scope"] = scope.strip().lower()
    for k in _TEST_COUNTS:
        n = e.get(k)
        if isinstance(n, int) and not isinstance(n, bool) and n >= 0:
            out[k] = n
    return out


# What an `attestation` receipt must carry to be one (GRPH-542). Same bargain as `sabotage`
# above: a structured kind that accepts unstructured input is the free-text field with a
# stronger name, and the completion gate would then be checking a label rather than a fact.
_ATTESTATION_FIELDS = ("adapter", "commit", "predicates")


def _normalize_predicates(raw) -> list[dict]:
    """Coerce an attestation's predicate list to `[{name, passed, detail}]`.

    **Structure is validated; vocabulary is not.** An adapter must stay free to check more
    than Graphban knows about, or every adapter improvement becomes a breaking change to the
    core. So an unrecognised predicate name is recorded, not rejected.

    `passed` must be a real bool. This is the fiddly part and it is load-bearing: a JSON
    client that sends `"passed": "false"` would otherwise store a truthy string, and the gate
    — which asks `all(p["passed"])` — would read a failure as a pass. Rejecting the row is
    right rather than coercing it, because there is no reading of `"false"` that is safe to
    guess at.

    `compared` and `waived` are carried through because the gate reads them (GRPH-1007): a
    predicate whose check could not run reports `passed: False, compared: False`, and a
    reviewer's `waived` reason is what admits it. This function REBUILDS each row from named
    fields rather than copying it, so anything not named here is silently dropped — which is
    how the pair would have survived every in-memory test and been inert the moment an
    attestation was stored and read back. Add a field the gate consults, add it here.
    """
    out: list[dict] = []
    for p in raw or []:
        if not isinstance(p, dict):
            continue
        name = str(p.get("name") or "").strip()
        passed = p.get("passed")
        if not name or not isinstance(passed, bool):
            continue
        row = {"name": name, "passed": passed,
               "detail": str(p.get("detail") or "").strip()}
        # Only when actually present: absent is "this adapter does not report it", which is
        # not the same claim as `compared: False` ("the check did not run").
        if isinstance(p.get("compared"), bool):
            row["compared"] = p["compared"]
        if str(p.get("waived") or "").strip():
            row["waived"] = str(p["waived"]).strip()
        out.append(row)
    return out


def normalize_evidence(raw) -> list[dict]:
    """Coerce evidence receipts to {kind, detail, url}; drop empties (AL-53).

    `kind` is advisory (test | url | screenshot | health | note) and falls back to `note`; a
    receipt with neither detail nor url is dropped. A `url` keeps a `commit` it names
    (GRPH-846) — the one advisory field that survives, see the branch below for why.

    **A bare string is the degenerate note, not a malformed receipt (GRPH-839).** It used to
    hit the non-dict `continue` below and vanish, while `update_item` returned the item with
    no error and the status move it was asked for — so an agent that sent
    `evidence=["fleet suite: 1072 passed", ...]` reached `review` with its proof discarded and
    nothing anywhere saying so. Since `kind` already falls back to `note`, the only thing a
    string is missing is the wrapper, and inventing it loses nothing. What could NOT be
    repaired — a number, a list, a receipt with neither detail nor url — is still refused, and
    `evidence_intake` is what makes that refusal visible instead of an array that quietly did
    not grow.

    **`sabotage`, `attestation`, and `lesson` are not advisory.** A structured kind that
    accepts unstructured input is the free-text field with a new name, and anything gating
    on it would be checking a label rather than a fact. `sabotage` needs claim / mutation /
    tests_failed (GRPH-321); `attestation` needs adapter / commit / predicates; `lesson`
    needs `shard_id` of a published shard this item's project can already search; `recheck`
    needs the head commit and the hunk list (GRPH-2843). Missing structure demotes to
    `note`, never drops.

    Graphban owns the RECEIPT, not the run. It cannot verify the mutation happened; what it
    can do is make the claim falsifiable and queryable, which is the same trade PRD-12 already
    accepts for citations.
    """
    rows, _ = normalize_evidence_report(raw)
    return rows


def _evidence_payload(raw) -> list:
    """The receipts as SENT, so `sent` and the loop below always count the same things.

    A bare string or a lone dict is ONE receipt sent unwrapped, never a sequence of them.
    Iterating a string would make a note out of every character and a dict out of every key —
    and since GRPH-839 both of those are now storable, so what used to be an obvious drop
    would have become quiet corruption. `union_touchpoints` extends the same courtesy to a
    bare path for the same reason.
    """
    if not raw:
        return []
    if isinstance(raw, (str, dict)):
        return [raw]
    return list(raw)


def evidence_kind(receipt: dict) -> str:
    """Use the same kind for authorization and storage, before checking receipt fields."""
    kind = str(receipt.get("kind") or "note").lower()
    return kind if kind in _EVIDENCE_KINDS else "note"


def normalize_evidence_report(raw) -> tuple[list[dict], list[dict]]:
    """`normalize_evidence`, and one `{index, reason}` for each receipt it refused.

    The reasons exist so a caller can be TOLD. Every writer of `evidence` runs the payload
    through here, and until GRPH-839 a refusal showed only as an array that did not grow —
    which is indistinguishable from having sent nothing, and reads as the reassuring one. The
    normalising itself is unchanged; this returns what it discarded on the way.

    `index` is into the payload as sent, so the caller can name the entry it has in hand
    rather than being handed a count and asked to guess which.
    """
    out: list[dict] = []
    dropped: list[dict] = []
    for index, e in enumerate(_evidence_payload(raw)):
        if isinstance(e, str):
            e = {"kind": "note", "detail": e}
        if not isinstance(e, dict):
            # Nothing to repair: there is no reading of `42` or `["a", "b"]` that says what
            # the agent meant, and guessing one would store a receipt it never wrote.
            dropped.append({"index": index,
                            "reason": f"{type(e).__name__} is not a receipt — send an "
                                      "object, or a string for a plain note"})
            continue
        kind = evidence_kind(e)
        detail = str(e.get("detail") or "").strip()
        url = str(e.get("url") or "").strip()
        row = {"kind": kind, "detail": detail, "url": url}
        try:
            schema_version = int(e.get("schema_version") or 1)
        except (TypeError, ValueError):
            schema_version = 1
        if kind == "sabotage":
            claim = str(e.get("claim") or "").strip()
            mutation = str(e.get("mutation") or "").strip()
            failed = e.get("tests_failed")
            if claim and mutation and isinstance(failed, int) and not isinstance(failed, bool) \
                    and failed >= 0:
                row.update({"claim": claim, "mutation": mutation, "tests_failed": failed})
                # A summary so the receipt reads as prose too — the ledger and the item view
                # render `detail`, and a sabotage that showed there as an empty string would
                # be invisible to every human surface.
                if not detail:
                    row["detail"] = (f"broke {claim!r} via {mutation!r} — {failed} test(s) failed"
                                     if failed else
                                     f"broke {claim!r} via {mutation!r} — NOTHING failed")
            else:
                # Demoted, but never DISAPPEARED. An incomplete receipt with no `detail` would
                # otherwise hit the empty-receipt drop below and vanish — the agent recorded a
                # finding, the server silently discarded it, and nothing anywhere says so.
                # Whatever it did manage to say is preserved as prose.
                row["kind"] = "note"
                if not row["detail"]:
                    said = [f"{k}={e.get(k)!r}" for k in _SABOTAGE_FIELDS if e.get(k) is not None]
                    row["detail"] = ("incomplete sabotage receipt (" + ", ".join(said) + ")"
                                     if said else "")
        elif kind == "attestation":
            adapter = str(e.get("adapter") or "").strip()
            commit = str(e.get("commit") or "").strip()
            preds = _normalize_predicates(e.get("predicates"))
            if adapter and commit and preds:
                row.update({
                    "adapter": adapter,
                    "commit": commit,
                    "predicates": preds,
                    # Opaque, deliberately. Graphban never resolves it on a critical path —
                    # that is what keeps the core independent and offline-capable.
                    "run_ref": str(e.get("run_ref") or "").strip(),
                    # GRPH-983 / GRPH-992. This row is rebuilt from a CLOSED SET, so a key the
                    # adapter sends and this does not name is silently discarded — which is
                    # what happened to `branch` for two weeks: attest_ci started sending it,
                    # the receipts on GRPH-983 for 33b193be and dc7e24a3 carry no `branch`,
                    # and the test only asserted the dict CI builds rather than what the
                    # server stores. So the fix shipped green and did nothing.
                    #
                    # `branch` is the ref CI ran on, which is how `_already_in_base` tells this
                    # item's own attestation from a sibling PR's. `matched` is how the id was
                    # found — `explicit` or `prose` — so a reader can weigh a scanned match.
                    # Empty when absent: an older receipt names neither, and an empty string is
                    # "not recorded" rather than a claim about either.
                    "branch": str(e.get("branch") or "").strip(),
                    "matched": str(e.get("matched") or "").strip(),
                    # GRPH-1411: every commit the run covered (`git rev-list base..head`).
                    # Empty for a push run, and for older receipts.
                    "range": _normalize_range(e.get("range")),
                    "schema_version": schema_version,
                })
                if not detail:
                    # "all passed" must not be printable while a predicate never ran. The
                    # summary is what a human reads, and it said "all passed" over receipts
                    # carrying two unperformed checks (GRPH-1007).
                    failed = [q["name"] for q in preds
                              if not q["passed"] and q.get("compared") is not False]
                    waived = [q["name"] for q in preds
                              if q.get("compared") is False and q.get("waived")]
                    uncompared = [q["name"] for q in preds
                                  if q.get("compared") is False and not q.get("waived")]
                    parts = []
                    if failed:
                        parts.append("FAILED: " + ", ".join(failed))
                    if uncompared:
                        parts.append("NOT COMPARED: " + ", ".join(uncompared))
                    if waived:
                        parts.append("WAIVED: " + ", ".join(waived))
                    row["detail"] = (
                        f"{adapter} attested {commit[:12]} — {len(preds)} predicate(s), "
                        + ("; ".join(parts) if parts else "all passed"))
            else:
                # Demoted, never DISAPPEARED — same reasoning as the sabotage branch above.
                row["kind"] = "note"
                if not row["detail"]:
                    said = [f"{k}={e.get(k)!r}" for k in _ATTESTATION_FIELDS
                            if e.get(k) is not None]
                    row["detail"] = ("incomplete attestation receipt (" + ", ".join(said) + ")"
                                     if said else "")
        elif kind == "test":
            # A `test` receipt may say WHAT ran as fields (GRPH-1271, PRD-63 D2): the engine,
            # whether it was the full suite, and the pytest counts. Each is kept only when it
            # validates, so a gate reading them reads a fact and never a malformed guess; the
            # receipt itself stays advisory and is never demoted for a bad field.
            row.update(_test_run_fields(e))
        elif kind == "note":
            # The one structured fact a note can carry (PRD-63 D2): `done: false` marks work
            # the builder says was NOT done. A bool and nothing else, so the observation
            # ledger counts a flag and never reads the prose beside it. `done: true` is kept
            # too: with the same detail it is the record that a noted gap was closed later
            # (GRPH-3180, `open_gap_notes`).
            if isinstance(e.get("done"), bool):
                row["done"] = e["done"]
        elif kind == "url":
            # A `url` may name the COMMIT it points at (GRPH-846). The fleet's merge receipt
            # is the reason: after `gh pr merge --squash` the reviewed commit is not an
            # ancestor of the trunk and the squash SHA is the only one that is, so a
            # dependency check that reads "every commit this item was attested at"
            # (`gbfleet.deps._commits`) held every dependant forever until the merge commit
            # was on the item too. The supervisor holds no `gate` scope, so an attestation
            # is refused to it — and would be the wrong kind anyway: nobody ran tests at the
            # squash SHA, it was merely observed to land.
            #
            # No authority escalates through this field. `attestation_receipts` reads
            # `kind`, so a url naming a commit satisfies no completion gate; the only reader
            # asks git whether the commit reaches the base, which a receipt cannot fake.
            # Kept on `url` alone: `note` and `test` rows have no thing they point at.
            commit = str(e.get("commit") or "").strip()
            if commit:
                row["commit"] = commit
        elif kind == RECHECK_KIND:
            # GRPH-2843. The head the line ranges are read against, and the ranges. Both are
            # the structure; without them this is prose about a rebase, kept as a note.
            commit = str(e.get("commit") or "").strip().lower()
            hunks = _normalize_hunks(e.get("hunks"))
            if _COMMIT.match(commit) and hunks is not None:
                row.update({"commit": commit, "hunks": hunks})
                # The head the rebase started from. Optional: what the server can say about
                # an earlier sign-off depends on it, and absent is "not recorded".
                was = str(e.get("from_commit") or "").strip().lower()
                if _COMMIT.match(was):
                    row["from_commit"] = was
                if not detail:
                    row["detail"] = (
                        f"recheck at {commit[:12]}: "
                        + (", ".join(hunk_label(h) for h in hunks) if hunks
                           else "no hunk differs from what git replays"))
            else:
                row["kind"] = "note"
                if not row["detail"]:
                    said = [f"{k}={e.get(k)!r}" for k in _RECHECK_FIELDS
                            if e.get(k) is not None]
                    row["detail"] = ("incomplete recheck receipt (" + ", ".join(said) + ")"
                                     if said else "")
        elif kind == "lesson":
            # shard_id is the structure. Visibility of the shard is checked in update_item
            # after persist (needs the item's project); missing id demotes here so a
            # structured kind never stores unstructured input.
            shard_id = str(e.get("shard_id") or "").strip()
            if shard_id:
                row["shard_id"] = shard_id
                if not detail:
                    row["detail"] = f"applied lesson {shard_id}"
            else:
                row["kind"] = "note"
                if not row["detail"]:
                    row["detail"] = "incomplete lesson receipt (no shard_id)"
        if not row["detail"] and not row["url"]:
            dropped.append({"index": index,
                            "reason": "receipt has neither detail nor url"})
            continue
        out.append(row)
    return out, dropped


def evidence_intake(raw) -> dict:
    """What the server DID with an evidence payload: sent, accepted, and why the rest were not.

    The receipt for the receipts (GRPH-839). `update_item` returns the item, and the item's
    `evidence` array shows the truth — but only to a caller that counts it against what it
    sent, and an agent that got a success back has no reason to. Stating both numbers in the
    same reply makes the mismatch impossible to miss without asking anyone to go looking.

    **`added` counts what is ON THE RECORD because of this call, not how much the array
    grew.** `append_evidence` treats an identical resend as the retry it is, so a receipt that
    was already there is added, not dropped — reporting a retry as a refusal would send an
    agent to re-run work that is already recorded.

    Report it only where evidence was actually SENT. `dropped: []` on a call that carried none
    says "nothing was discarded" when the truth is that nobody looked, which is the reading
    this whole field exists to prevent.

    One block rather than three sibling fields, because it describes THIS CALL where the rest
    of the reply describes the item — and because the manifest is measured: three declared
    properties cost 36 tokens of a surface with 12 to spare, where one opaque object costs 8
    and says the same thing at the moment it is read.
    """
    accepted, dropped = normalize_evidence_report(raw)
    return {"evidence_intake": {"sent": len(_evidence_payload(raw)),
                                "added": len(accepted), "dropped": dropped}}


def _prepare_lesson_evidence(db: Session, item: Item, old_len: int) -> list[str]:
    """Demote non-visible kind=lesson receipts on the newly appended rows.

    Gate preview uses append_evidence alone and must not write outcomes, so
    visibility lives here — after the merge, only on rows this call added.
    """
    from sqlalchemy.orm.attributes import flag_modified

    from app.models import MemoryShard
    from app.services import memory as mem_svc

    pending: list[str] = []
    new_rows = list(item.evidence or [])[old_len:]
    dirty = False
    for row in new_rows:
        if not isinstance(row, dict) or row.get("kind") != "lesson":
            continue
        sid = row.get("shard_id")
        shard = db.get(MemoryShard, sid) if sid else None
        if shard is None or not mem_svc.lesson_visible_from(db, shard, item.project_id):
            row["kind"] = "note"
            if not row.get("detail"):
                row["detail"] = "lesson is not visible to this project"
            dirty = True
            continue
        pending.append(sid)
    if dirty:
        flag_modified(item, "evidence")
    return pending


def _record_applied_lessons(db: Session, item: Item, shard_ids: list[str]) -> None:
    """After a successful persist. Incoming well-formed lesson rows only."""
    from app.services import memory as mem_svc

    for sid in shard_ids:
        mem_svc.record_outcome(
            db, sid, kind="applied", source="evidence",
            related_item_id=item.id,
            detail=f"cited from {item.key}",
        )


def touchpoint_intake(existing, incoming) -> dict:
    """What the server DID with a touchpoints payload: sent, added, and what it KEPT (GRPH-985).

    The same receipt `evidence_intake` gives, for the same reason and a worse silence.
    `union_touchpoints` cannot remove a path — deliberately, because a write that dropped a
    declared area would read as "this item collides with nothing" — but a narrowing write is
    ACCEPTED and then ignored, with nothing in the reply to say so. `update_item` returns the
    item, so the truth is there; a caller that got a success back has no reason to diff it.

    That cost a wave. Widening two items' touchpoints to stop an `UNDECLARED` refusal collapsed
    three independent clusters into one — 34 points of effort behind a single child — and the
    narrowing write sent to undo it was accepted and discarded:

        sent:   [projecthome/, SyncLinkPanel.tsx, project-home.test.tsx, sync-link.test.tsx]
        stored: [...those four..., web/src/lib/api.ts, queries.ts, types.ts]

    No error, no warning, no diff. The item had to be re-filed as GRPH-986 to get a correct
    list, which lost its history — the same unrecoverable shape as GRPH-955's false attestation.

    `retained` is the load-bearing field: stored paths this call did NOT name. Non-empty means
    the caller tried to narrow and did not. `added` counts what this call put on the record,
    and an identical resend is a retry rather than a refusal, exactly as in `evidence_intake`.

    Report it only where touchpoints were actually SENT. `retained: []` on a call that carried
    none would say "nothing was kept back" when the truth is that nobody looked.
    """
    incoming = [incoming] if isinstance(incoming, str) else list(incoming or [])
    sent = [q.strip() for q in incoming if isinstance(q, str) and q.strip()]
    before = [q for q in (existing or []) if isinstance(q, str) and q.strip()]
    after = union_touchpoints(existing, incoming)
    return {"touchpoint_intake": {
        "sent": len(sent),
        "added": len([q for q in after if q not in before]),
        "retained": [q for q in before if q not in sent],
    }}


def remove_touchpoints(db: Session, item: Item, remove, *, by: str | None,
                       planner: bool = False, literal: bool = False) -> list[str]:
    """Take paths off an item's touchpoints (GRPH-1398). Returns the paths actually removed.

    `touchpoints` only ever unions, so a broad glob filed to unblock a PR stayed on the item
    and made every later claim collide with unrelated work. Removal is its own, explicit
    field so the safe default is unchanged: a plain write still cannot shrink the list.

    Refused while the item is `in_progress` and held by ANOTHER agent (a planner may), so a
    live claim's reservations cannot shrink under it. Recorded as a `note` receipt, and any
    area reservation on a removed path is released. Does not commit.
    """
    if isinstance(remove, str):
        remove = [remove]
    wanted = [q if literal else q.strip() for q in (remove or []) if isinstance(q, str)]
    wanted = [q for q in wanted if q]
    if not wanted:
        return []
    holder = item.claimed_by
    if (item.status == "in_progress" and holder and not planner
            and by and holder != by):
        raise ValueError(
            f"{item.key} is in_progress and held by {holder}; only the holder or a planner "
            "may remove its touchpoints"
        )
    stored = list(item.touchpoints or [])
    removed = [q for q in dict.fromkeys(wanted) if q in stored]
    if not removed:
        return []
    item.touchpoints = [q for q in stored if q not in removed]
    from app.models import AreaReservation
    db.execute(delete(AreaReservation).where(
        AreaReservation.item_id == item.id, AreaReservation.area.in_(removed)))
    item.evidence = append_evidence(item.evidence, [{
        "kind": "note",
        "detail": f"touchpoints removed by {by or 'unknown'}: {', '.join(removed)}",
    }])
    return removed


def union_touchpoints(existing, incoming, *, literal: bool = False) -> list[str]:
    """Add measured paths without removing declared ones (GRPH-611 / P30 D10).

    `update_item(touchpoints=[...])` used to assign the incoming list straight over the
    stored one. An empty write then read as "this item collides with nothing", which is
    the absence that looks like a clean partition — predicted/declared paths gone, the
    next `claim_cluster` treating the item as unconstrained. The client sends **this
    reap's measured paths only**; the server keeps what was already there.

    Same reason as `append_evidence`: there is no way to remove a path through this
    verb. A wrong one is corrected by adding the real one, which leaves both readable.
    An identical path is a retry, not a second entry.

    Empty incoming is a no-op on the list itself — callers should skip the write, and
    `update_item` does.
    """
    if isinstance(incoming, str):
        incoming = [incoming]
    out: list[str] = []
    seen: set[str] = set()
    for path in list(existing or []) + list(incoming or []):
        if not isinstance(path, str):
            continue
        cleaned = path if literal else path.strip()
        if not cleaned or cleaned in seen:
            continue
        seen.add(cleaned)
        out.append(cleaned)
    return out


def append_evidence(existing, incoming, *, review_wait: dict | None = None,
                    review_invalidated: bool = False) -> list[dict]:
    """Add receipts to an item's record without removing any already there (GRPH-494).

    **The record only grows.** `update_item(evidence=[...])` used to assign the incoming list
    straight over the stored one, while `sign_off` and the superseded-intent receipt both
    appended — one field, three writers, two meanings. The destructive one was the widest:
    every agent has it. Recording an independent review verdict on GRPH-487 silently deleted
    the author's test summary and 7-mutation sabotage receipt, and the item still read as
    fully evidenced afterwards, because a populated array says nothing about what used to be
    in it.

    That is not merely a lost note. `fleet.sign_off` gates on `has_effective_sabotage` over
    the STORED array, so deleting a builder's receipts can leave an item unsignable by its
    own proof — and asks them to re-run sabotages to replace evidence nobody can see was
    removed. There is no audit trail: `evidence` has no history.

    So there is no way to remove a receipt through this path, deliberately. A wrong one is
    corrected by adding a correcting receipt, which is what this repo already does in prose
    (the GRPH-437 attribution notes, GRPH-340 keeping superseded counts in view) and which
    leaves both the error and the correction readable. The acceptance gate honours that
    correction: the latest block per clause is the verdict, so a later `{kind: test}`
    that names the clause and does not deny it supersedes an earlier denial without
    anyone deleting the line. A denial on the next line of that same receipt, naming
    no other clause, is still a denial (GRPH-1054). Deleting
    a receipt is still not this path. If a genuine need to delete ever turns up, it wants
    an explicit destructive operation that says so — not the default behaviour of the verb
    every agent calls to add a note.

    **An identical receipt is a retry, not a second receipt.** `update_item` has no
    idempotency key, so a call that times out after committing gets sent again; appending
    blindly would double every receipt on a flaky link. Equality is on the normalised dict,
    so two genuinely different receipts of the same kind both survive. The one exception is a
    note that flips a gap's `done` flag back: noted, closed, noted again is three statements,
    and the last is only a retry of the first if nothing contradicted it (GRPH-3180).
    """
    out = list(existing or [])
    rows = normalize_evidence(incoming)
    if review_wait is not None or review_invalidated:
        # Only the server's review transitions supply these keyword arguments. Normalize the
        # note first so no client payload can supply a pass, an invalidation or its position.
        if (len(rows) != 1 or rows[0]["kind"] != "note"
                or review_wait is not None and review_invalidated):
            raise ValueError("a review transition needs one note and one decision")
        # A fresh pass after a bounce can have identical evidence on the very same head.
        # Its place in the locked, append-only record distinguishes it from the previous pass.
        rows[0]["review_sequence"] = len(out)
        if review_wait is not None:
            rows[0]["review_wait"] = review_wait
        else:
            rows[0]["review_invalidated"] = True
    # GRPH-3142: an attestation records WHEN it was stored, so the auditor export can order
    # it against the merge (GRPH-P97 §4). The time is the server's: `normalize_evidence`
    # rebuilds an attestation from a closed key set, so a client-sent `recorded_at` never
    # reaches here, and the stamp is set after that. A retry is still a retry — equality
    # ignores the stamp, so the same receipt sent twice keeps its first time and stays one
    # row. Older receipts with no stamp stay as they are; the export reports them as
    # `data_missing` rather than guessing.
    seen = [_without_recorded_at(e) for e in out]
    stamp = None
    for row in rows:
        if row["kind"] == "attestation":
            if row in seen:
                continue
            if stamp is None:
                stamp = utcnow().isoformat()
            seen.append(dict(row))
            out.append({**row, "recorded_at": stamp})
        elif row not in out or _reverses_gap(out, row):
            out.append(row)
    return out


def _without_recorded_at(receipt):
    """`receipt` with the server's `recorded_at` stamp taken off, for retry comparison."""
    if isinstance(receipt, dict) and receipt.get("kind") == "attestation" \
            and "recorded_at" in receipt:
        return {k: v for k, v in receipt.items() if k != "recorded_at"}
    return receipt


def gap_key(note: dict) -> str:
    """What a `done`-flagged note is ABOUT: its detail, or its url when it has no detail.

    The record only grows, so a gap is answered by a later note about the same gap, and the
    words are the only identity a note has.
    """
    return " ".join(str(note.get("detail") or note.get("url") or "").split())


def _done_notes(evidence) -> list[dict]:
    return [e for e in (evidence or [])
            if isinstance(e, dict) and e.get("kind") == "note"
            and isinstance(e.get("done"), bool)]


def _reverses_gap(existing: list, row: dict) -> bool:
    """Whether `row` says the opposite of the latest `done`-flagged note about its gap."""
    if not _done_notes([row]):
        return False
    latest = next((e for e in reversed(_done_notes(existing))
                   if gap_key(e) == gap_key(row)), None)
    return latest is not None and latest["done"] is not row["done"]


def open_gap_notes(evidence) -> list[dict]:
    """The `done: false` notes no LATER `done: true` note about the same gap has closed.

    Order matters: a gap noted after it was called closed is open again (GRPH-3180).
    """
    still: list[dict] = []
    for e in _done_notes(evidence):
        if e["done"]:
            still = [g for g in still if gap_key(g) != gap_key(e)]
        else:
            still.append(e)
    return still


def sabotage_receipts(evidence) -> list[dict]:
    """Every well-formed sabotage receipt on an item."""
    return [e for e in (evidence or [])
            if isinstance(e, dict) and e.get("kind") == "sabotage"]


def vacuous_sabotages(evidence) -> list[dict]:
    """Sabotages where the mutation broke NOTHING.

    **These are findings, not failures to record.** A mutation that removes the behaviour and
    leaves every test green has proved the test cannot fail — which is more valuable than a
    passing sabotage and must never be mistaken for one. It happened twice in the session that
    motivated this item: once because the mutation string did not match the real source, and
    once because the test was pointed at a seam adjacent to the claim it named.
    """
    return [e for e in sabotage_receipts(evidence) if not e.get("tests_failed")]


def has_effective_sabotage(evidence) -> bool:
    """Whether any claim on this item was broken on purpose and something failed.

    The question a gate asks. `tests_failed >= 1` is the whole of it: a sabotage nothing
    failed under is evidence the guard is absent, so counting it would let exactly the
    condition it detects satisfy the check that exists to detect it.

    A probe attestation with `sabotage_observed` passed is the same measurement from a
    different adapter — the observation, not a self-report (GRPH-623). `attested_predicates`
    reads only from `valid_attestations`, so a name appearing here passed on a sound receipt
    (every predicate on it true); a failing probe cannot satisfy this.
    """
    if any(e.get("tests_failed") for e in sabotage_receipts(evidence)):
        return True
    return "sabotage_observed" in attested_predicates(evidence)


def _normalize_range(value) -> list[str]:
    """The commits a CI receipt covered: a list of hex strings, deduplicated, else []."""
    if not isinstance(value, (list, tuple)):
        return []
    out: list[str] = []
    for c in value:
        c = str(c or "").strip().lower()
        if _COMMIT.match(c) and c not in out:
            out.append(c)
    return out


#: GRPH-1416. The predicate CI's run-start marker carries (scripts/attest_ci.py `--mode started`).
CI_RUNNING_PREDICATE = "ci_in_progress"


def _is_run_marker(e: dict) -> bool:
    """A run-start announcement: every predicate on it is `ci_in_progress`.

    Stored as `kind: attestation` because CI writes with the `gate` scope, but it is NOT a
    verdict and must never be read as one. Its predicate is `passed: True`, so a reader that
    saw it would take "a run began" for "the work was checked": the gate would pass a PR
    whose CI is still running, or has since gone red (the GRPH-1416 bounce).
    """
    names = [q.get("name") for q in (e.get("predicates") or []) if isinstance(q, dict)]
    return bool(names) and all(n == CI_RUNNING_PREDICATE for n in names)


def attestation_receipts(evidence) -> list[dict]:
    """Every well-formed attestation on an item (GRPH-542).

    Run-start markers (GRPH-1416) are excluded here, so no verdict reader — the completion
    gate, required predicates, head staleness, sign-off, metrics — ever sees one. They
    announce a run; they attest nothing. `_ci_run_records` is the one reader that wants them.
    """
    return [e for e in (evidence or [])
            if isinstance(e, dict) and e.get("kind") == "attestation"
            and not _is_run_marker(e)]


def open_recheck(evidence) -> dict | None:
    """The `recheck` receipt a review still has to answer, or None (GRPH-2843).

    The latest one on the item, unless a `fleet.sign_off` attestation was stored after it:
    that verdict answered it, and a later conflict writes its own entry. Evidence only
    grows and is kept in order, so "after" is position in the list.
    """
    found: dict | None = None
    for e in evidence or []:
        if not isinstance(e, dict):
            continue
        if e.get("kind") == RECHECK_KIND and isinstance(e.get("hunks"), list):
            found = e
        elif e.get("kind") == "attestation" and e.get("adapter") == SIGN_OFF_ADAPTER:
            found = None
    return found


def _ci_run_records(evidence) -> list[dict]:
    """Attestations INCLUDING run-start markers, in evidence order (for `ci_run_in_progress`)."""
    return [e for e in (evidence or [])
            if isinstance(e, dict) and e.get("kind") == "attestation"]


WORKTREE_ADAPTER = "fleet.worktree"

#: The owner-close adapter (GRPH-1030). Distinct from `fleet.sign_off` on purpose: a
#: signed-in project owner closing hand-merged work is not a reviewer, and a receipt
#: that reused the sign-off adapter would impersonate one. Metrics that key on
#: `reviewed_by` / `fleet.sign_off` therefore do not count it.
OWNER_CLOSE_ADAPTER = "owner.close"

#: A merge commit the owner names. Same floor as `same_commit` — shorter than 7 hex
#: chars is a collision, not an identity.
_COMMIT = re.compile(r"^[0-9a-f]{7,40}$", re.IGNORECASE)

#: How a supervisor says which commit it cut a branch from, in a `note`'s prose (GRPH-970).
#:
#: A note, and not the attestation it wants to be, because writing `kind: attestation`
#: needs the `gate` scope (mcp_server, GRPH-544) and a supervisor runs on whatever
#: `GBFLEET_API_KEY` holds — `["read", "write"]` on every wave measured. An attestation
#: receipt would have been REFUSED, the supervisor's `except` would have logged a wave
#: failure nobody reads, and the gate below would have found no base and reported "not
#: compared" for ever: a guard that does nothing, which is the defect it exists to fix.
#:
#: Prose is a worse carrier than a field and is used anyway, because `normalize_evidence`
#: keeps only `kind`/`detail`/`url` on a note and inventing a field for this would change
#: the evidence schema for one caller. It is written in exactly one place
#: (`fleet.record_observation`, the supervisor observations route — GRPH-975) and read in
#: exactly one place (below), and the pair is pinned by test_fleet_base_commit_gate.
#: The supervisor posts the facts; it does not compose this sentence, because its client
#: may not call `update_item`.
CUT_FROM_MARKER = "gbfleet: branch cut from "

#: The end of a cut-from note for a branch whose head IS the base. `cut_without_work` reads it.
CUT_EMPTY = "carries none of this item's work"

_SHA = re.compile(r"\b([0-9a-f]{7,40})\b")


def cut_from_commits(evidence) -> list[str]:
    """Every commit a supervisor recorded as the base a branch was CUT FROM (GRPH-970).

    The one fact about a child that the child is the worst possible source for, so it comes
    from the supervisor that cut the tree. Two carriers are read: the `fleet.worktree`
    attestation a `gate`-scoped supervisor can post, and the `CUT_FROM_MARKER` note any
    supervisor can. Neither is a verdict — the attestation form carries no predicates, so
    `valid_attestations` will not let it satisfy completion.

    Measured on the p47-ui wave, 2026-09-27: GRPH-954 reached `done` on a `fleet.sign_off`
    naming the base commit of its own branch, with three fabricated sabotage receipts and no
    commit for the item anywhere on any ref. Every predicate passed. This is the fact that
    was missing.

    Why evidence rather than a column: evidence APPENDS and never removes
    (`append_evidence`), so a child cannot delete the receipt that convicts it. A child CAN
    add one, and that buys it nothing — another recorded base only narrows which commits it
    may attest, and it can never remove the real one.
    """
    out = []
    for e in (evidence or []):
        if not isinstance(e, dict):
            continue
        if e.get("kind") == "attestation" and e.get("adapter") == WORKTREE_ADAPTER:
            sha = str(e.get("commit") or "").strip()
            if sha:
                out.append(sha)
            continue
        detail = str(e.get("detail") or "")
        if CUT_FROM_MARKER in detail:
            found = _SHA.search(detail[detail.index(CUT_FROM_MARKER) + len(CUT_FROM_MARKER):])
            if found:
                out.append(found.group(1))
    return out


#: How a supervisor says a child committed on the branch it cut (GRPH-1116).
#:
#: A git commit does not touch the item row, so `updated_at <= claimed_at` still
#: reads "wrote nothing" after the sha landed. `release_item` would then clear
#: `built_by`, and the next agent to move the item to review — often the planner —
#: would be stamped as the author. The supervisor may not call `update_item`, so the
#: fact rides this note, written by `fleet.record_observation` and read only here.
COMMITTED_MARKER = "gbfleet: committed "


#: How the observations route names the branch head a supervisor fact left behind
#: (GRPH-2429). A `merged_trunk` merge commit and a `build_outcome: committed` reap both
#: move the branch to a commit no lease beat may ever see: a child that merges main and
#: moves to review inside one beat interval, or the supervisor's own merge before it
#: proposes. Without this the commit CI attests and the reviewer reads is not a known head,
#: and `sign_off` at it is refused. Written only by `fleet._observation_receipt`, read only
#: by `recorded_heads`.
HEAD_MARKER = "gbfleet: head is "


def recorded_heads(evidence) -> list[str]:
    """Every commit a supervisor note names as the branch head (GRPH-2429), in order."""
    out: list[str] = []
    for e in (evidence or []):
        if not isinstance(e, dict):
            continue
        detail = str(e.get("detail") or "")
        if HEAD_MARKER not in detail:
            continue
        m = _SHA.search(detail[detail.index(HEAD_MARKER) + len(HEAD_MARKER):])
        if m:
            out.append(m.group(1))
    return out


#: The three supervisor notes that name a branch AND the commit an attempt left on it.
_BRANCH_HEAD_NOTES = (
    re.compile(r"^gbfleet: committed (?P<sha>[0-9a-f]{7,40}) on `(?P<branch>[^`\s]+)`"),
    re.compile(r"^gbfleet: build outcome: (?:committed|stranded)\b[^`]*`(?P<branch>[^`\s]+)`"
               r"(?: `(?P<sha>[0-9a-f]{7,40})`)?"),
    re.compile(r"^gbfleet: branch moved to `(?P<branch>[^`\s]+)`(?P<sha>)"),
)


def branch_heads(evidence) -> list[tuple[int, str, str]]:
    """`(row index, branch, sha)` of each head an attempt left, oldest first (GRPH-2959).

    The fleet's `warm.heads_in` reads the same notes for the spawn; keep the two in step.
    """
    out: list[tuple[int, str, str]] = []
    for i, e in enumerate(evidence or []):
        if not isinstance(e, dict) or e.get("kind") != "note":
            continue
        detail = str(e.get("detail") or "").strip()
        for pattern in _BRANCH_HEAD_NOTES:
            m = pattern.match(detail)
            if not m:
                continue
            sha = (recorded_heads([e]) or [m.group("sha")])[0]
            if sha:
                out.append((i, m.group("branch"), sha))
            break
    return out


def cut_without_work(evidence, branch: str) -> bool:
    """Whether `branch` was cut from the base and nothing since says it got a commit.

    Reads the newest cut-from note for `branch` (GRPH-2959). False when there is none, when
    it says the branch already held commits, or when any later row names the branch: that
    row may be its commit, its PR or its CI run, and only silence is read as empty.
    """
    rows = [e for e in (evidence or []) if isinstance(e, dict)]
    named = re.compile(rf"(?<![\w/-]){re.escape(branch)}(?![\w/-])")
    for i in range(len(rows) - 1, -1, -1):
        detail = str(rows[i].get("detail") or "")
        said = bool(named.search(detail))
        if CUT_FROM_MARKER in detail and said:
            return CUT_EMPTY in detail
        if said or named.search(str(rows[i].get("url") or "")) or rows[i].get("branch") == branch:
            return False
    return False


def committed_commits(evidence) -> list[str]:
    """Every sha a `gbfleet: committed` note names, in order (GRPH-2429)."""
    out: list[str] = []
    for e in (evidence or []):
        if not isinstance(e, dict):
            continue
        detail = str(e.get("detail") or "")
        if COMMITTED_MARKER not in detail:
            continue
        m = _SHA.search(detail[detail.index(COMMITTED_MARKER) + len(COMMITTED_MARKER):])
        if m:
            out.append(m.group(1))
    return out


def committed_by(evidence, agent_id: str) -> bool:
    """Whether `agent_id` is the agent named on a supervisor commit note (GRPH-1116).

    The sentence is "gbfleet: committed <sha> on `<branch>` by <agent>". A note that
    names somebody else does not keep this holder's authorship: the agent who is
    leaving is the one the sentence has to name. A marker with no sha is not a commit.
    """
    who = (agent_id or "").strip()
    if not who:
        return False
    for e in (evidence or []):
        if not isinstance(e, dict):
            continue
        detail = str(e.get("detail") or "")
        if COMMITTED_MARKER not in detail:
            continue
        named = detail.rsplit(" by ", 1)[-1].strip() if " by " in detail else ""
        if named != who:
            continue
        tail = detail[detail.index(COMMITTED_MARKER) + len(COMMITTED_MARKER):]
        if _SHA.search(tail):
            return True
    return False


#: The tail `divert_branch` appends: `--<item>--late` or `--<item>--late-<sha>`.
_LATE_DIVERT_BRANCH = re.compile(
    r"--[A-Za-z0-9]+(?:-[A-Za-z0-9]+)*--late(?:-[0-9a-f]{8,40})?$")


def _late_divert_outcome(detail: str, item_branch: str) -> bool:
    """Whether `detail` is a build outcome naming a `--late` branch other than the item's.

    GRPH-3713. A salvage diverted onto `<branch>--<item>--late` is a side ref, not the
    branch under review. Its note still names that branch and commit, but its
    `gbfleet: head is` must not become the item branch's newest pushed head after a later
    push names the branch's own green head.
    """
    from app.services.fleet import BUILD_OUTCOME_MARKER
    text = (detail or "").strip()
    if not text.startswith(BUILD_OUTCOME_MARKER):
        return False
    named = _outcome_branch(text)
    if not named or named == item_branch:
        return False
    return bool(_LATE_DIVERT_BRANCH.search(named))


def newest_pushed_head(item) -> str:
    """The last supervisor-observed push that is not the branch's cut-from base (GRPH-2637).

    A lease writes `COMMITTED_MARKER` and a reap writes `HEAD_MARKER`. Neither is the
    column CI last stored. The newest of those shas, skipping a cut-from base, is the
    commit the builder actually pushed. A build outcome naming a `--late` divert of the
    item's branch (GRPH-3713) is a side ref, not a push of the branch under review.
    """
    evidence = getattr(item, "evidence", None)
    bases = cut_from_commits(evidence)
    branch = (getattr(item, "branch", None) or "").strip()
    found = ""
    for e in evidence or []:
        if not isinstance(e, dict):
            continue
        detail = str(e.get("detail") or "")
        if _late_divert_outcome(detail, branch):
            continue
        sha = _detail_push_sha(detail)
        if sha and not any(same_commit(sha, base) for base in bases):
            found = sha
    return found


def superseded_head(item, sha: str | None) -> bool:
    """Whether `sha` is a push the supervisor recorded before the newest one (GRPH-2827).

    A commit no push note names (a merge CI made, a hand-opened PR's head) is not this case,
    and neither is the newest push itself. A force-push back to an older commit writes a new
    note naming it, which makes it the newest again.
    """
    named = (sha or "").strip()
    pushed = newest_pushed_head(item)
    if not named or not pushed or same_commit(named, pushed):
        return False
    bases = cut_from_commits(getattr(item, "evidence", None))
    for e in getattr(item, "evidence", None) or []:
        if not isinstance(e, dict):
            continue
        got = _detail_push_sha(str(e.get("detail") or ""))
        if got and same_commit(got, named) and not any(same_commit(got, b) for b in bases):
            return True
    return False


def _detail_push_sha(detail: str) -> str:
    """The last commit marker in one note, or "" when the note names none."""
    found = ""
    for marker in (COMMITTED_MARKER, HEAD_MARKER):
        start = 0
        while True:
            idx = detail.find(marker, start)
            if idx < 0:
                break
            m = _SHA.search(detail[idx + len(marker):])
            if m:
                found = m.group(1)
            start = idx + len(marker)
    return found


def suite_reported(evidence, commit: str) -> bool:
    """Whether any `suite_green` predicate, passed or failed, is bound to `commit`.

    Exact commit equality, the same match `attested_predicates` uses. A run-start
    marker is not a verdict. A failure counts as reported: CI has answered, and a
    new child may rebuild. Absence is the wait.
    """
    if not commit:
        return False
    for a in attestation_receipts(evidence):
        if a.get("commit") != commit:
            continue
        for q in a.get("predicates") or []:
            if isinstance(q, dict) and q.get("name") == CI_PREDICATE:
                return True
    return False


def review_commit(item, declared: str | None = None) -> str:
    """The commit `build.engine_evidence` binds `suite_green` to (GRPH-2637).

    A declared head the boundary already checked wins. Otherwise the column is the
    adapter's last observation, and a later supervisor push replaces it when that
    column is not already a passing `suite_green`. A passing column is kept when the
    push note is older than that attestation, so a stale note cannot point the gate
    at a commit CI has moved past. A note written after that green attestation is a
    newer push: the gate waits on that head, and the old green one does not open it.
    """
    named = declared.strip() if isinstance(declared, str) else ""
    if named:
        return named
    recorded = (getattr(item, "head_commit", None) or "").strip()
    pushed = newest_pushed_head(item)
    if not pushed or same_commit(pushed, recorded):
        return recorded
    evidence = getattr(item, "evidence", None)
    if recorded and CI_PREDICATE in attested_predicates(evidence, commit=recorded):
        if not _pushed_after_green(evidence, pushed, recorded):
            return recorded
    return pushed


def _pushed_after_green(evidence, pushed: str, recorded: str) -> bool:
    """Whether the newest note naming `pushed` sits after a passing `suite_green` at `recorded`."""
    last_push = -1
    last_green = -1
    for i, e in enumerate(evidence or []):
        if not isinstance(e, dict):
            continue
        sha = _detail_push_sha(str(e.get("detail") or ""))
        if sha and same_commit(sha, pushed):
            last_push = i
        if (e.get("kind") == "attestation" and e.get("commit") == recorded
                and any(isinstance(q, dict) and q.get("name") == CI_PREDICATE
                        and q.get("passed") is True
                        for q in (e.get("predicates") or []))):
            last_green = i
    return last_push > last_green


#: GRPH-3581. Written by the fleet supervisor (`gbfleet.supervisor.CI_WAIT_MARKER`) when a
#: child exited before CI answered for its push.
CI_WAIT_MARKER = "gbfleet: waiting on CI for head "
_CI_WAIT_RE = re.compile(
    re.escape(CI_WAIT_MARKER) + r"([0-9a-f]{7,40}) until (\d+), held by (\S+?)[;.]")


def _ci_wait_fields(item) -> tuple[str, int, list, str]:
    """`(head, until, suite_green flags, holder)` of the newest CI-wait note. `head` is ""
    when there is none, or when the item has left that wait since.

    A wait belongs to one claim. A handback (`RELEASED`) or a review transition written
    after the note ends it: whoever holds the item next is building, not waiting. Without
    that, a head that passed would keep a later builder's lapsed claim for good.
    """
    head, until, holder = "", 0, ""
    evidence = getattr(item, "evidence", None)
    bases = cut_from_commits(evidence)
    for e in evidence or []:
        if not isinstance(e, dict):
            continue
        detail = str(e.get("detail") or "")
        got = _CI_WAIT_RE.search(detail)
        if got:
            head, until, holder = got.group(1), int(got.group(2)), got.group(3)
        elif head:
            if "review_sequence" in e or detail.startswith("RELEASED ("):
                head, until, holder = "", 0, ""
                continue
            sha = _detail_push_sha(detail)
            if sha and not any(same_commit(sha, base) for base in bases):
                head = sha
    flags: list = []
    if head:
        flags = [q.get("passed") for a in attestation_receipts(evidence)
                 if same_commit(str(a.get("commit") or ""), head)
                 for q in a.get("predicates") or []
                 if isinstance(q, dict) and q.get("name") == CI_PREDICATE]
    return head, until, flags, holder


def _failed_suite_detail(evidence, head: str) -> str:
    """What the newest failed `suite_green` at `head` says failed."""
    for a in reversed(attestation_receipts(evidence)):
        if not same_commit(str(a.get("commit") or ""), head):
            continue
        for q in a.get("predicates") or []:
            if (isinstance(q, dict) and q.get("name") == CI_PREDICATE
                    and q.get("passed") is False):
                return str(q.get("detail") or a.get("detail") or "no job named") or "no job named"
    return "no job named"


def ci_wait_open(item, now: datetime | None = None) -> bool:
    """Whether an exited builder's item is still held for CI, lease or no lease.

    Only for the claim the note names: an item somebody else holds now is not in this wait.

    - `suite_green` passed at the waited head: held, also past the note's deadline. The
      drain moves it to review, and a drain that was down across the deadline must still
      find it. Requeueing it starts a second builder on finished, green work.
    - `suite_green` failed there: not held. It is offered for rework.
    - No verdict: held until the deadline. The limit is for a head CI never reports.
    """
    head, until, flags, holder = _ci_wait_fields(item)
    if not head or holder != str(getattr(item, "claimed_by", None) or ""):
        return False
    if True in flags:
        return True
    if flags:
        return False
    return (now or datetime.now(timezone.utc)).timestamp() < until


def ci_wait_end_reason(item, now: datetime | None = None) -> str:
    """Why an exited builder's CI wait is over, or "" while it still holds.

    A red `suite_green` names the failing job. A deadline with no verdict names the wait.
    A pass is "": the drain moves it to review, and a deadline must not call that a timeout.
    The sentence is what `requeue_offline_items` passes to `release_item`, and what the
    drain passes when it settles the child first — the same words on both paths (GRPH-3581).
    "" as well when another agent holds the item now: its lapse is not this wait's ending.
    """
    head, until, flags, holder = _ci_wait_fields(item)
    if not head or str(getattr(item, "claimed_by", None) or "") not in ("", holder):
        return ""
    passed = True in flags
    failed = any(flag is False for flag in flags)
    if failed and not passed:
        return (f"gbfleet: CI red: suite_green failed at {head[:12]}: "
                f"{_failed_suite_detail(getattr(item, 'evidence', None), head)}")
    if passed:
        return ""
    if (now or datetime.now(timezone.utc)).timestamp() >= until:
        return (f"gbfleet: waiting on CI at {head[:12]} passed its limit with no verdict")
    return ""


def ci_wait_release_reason(text: str) -> bool:
    """Whether `text` is the rework sentence `ci_wait_end_reason` writes."""
    reason = (text or "").strip()
    return (reason.startswith("gbfleet: CI red: suite_green failed at ")
            or (reason.startswith("gbfleet: waiting on CI at ")
                and "passed its limit" in reason))


def awaiting_own_ci(item) -> bool:
    """Whether a builder's own push is still waiting on CI (GRPH-2637).

    True only when the newest push has no `suite_green` verdict yet and some other
    commit already has one (or the recorded column does, and it is not that push).
    A first push with no CI history anywhere is not this wait: a repo with no CI
    must not hold the item forever. A pass or a fail at the pushed head has been
    reported, so the hold ends.
    """
    pushed = newest_pushed_head(item)
    evidence = getattr(item, "evidence", None)
    if not pushed or suite_reported(evidence, pushed):
        return False
    for a in attestation_receipts(evidence):
        commit = str(a.get("commit") or "")
        if not commit or same_commit(commit, pushed):
            continue
        for q in a.get("predicates") or []:
            if isinstance(q, dict) and q.get("name") == CI_PREDICATE:
                return True
    recorded = (getattr(item, "head_commit", None) or "").strip()
    if (recorded and not same_commit(recorded, pushed)
            and suite_reported(evidence, recorded)):
        return True
    return False


def declared_head_on_branch(item, sha: str) -> bool:
    """Whether `sha` is the newest push the supervisor already observed on this item.

    A fact, not an authority. The boundary decides who may ask. The server does not
    read the agent's worktree: that path is on the agent's machine, so a server on
    another host cannot see it, and on a shared host the agent can point it at a
    repo it built for the purpose. A `gbfleet: committed` or `gbfleet: head is`
    note is the observation. The declared sha has to be the newest of those, and
    not the cut-from base. Anything else is not on the branch.
    """
    declared = (sha or "").strip()
    if not _COMMIT.fullmatch(declared) or item is None:
        return False
    if any(same_commit(declared, base) for base in cut_from_commits(getattr(item, "evidence", None))):
        return False
    pushed = newest_pushed_head(item)
    return bool(pushed) and same_commit(pushed, declared)


def same_commit(a: str | None, b: str | None) -> bool:
    """Do two revisions name the same commit, allowing for abbreviation?

    Git abbreviates, and the two sides of this comparison come from different places: the
    supervisor records what `rev-parse` gave it, a reviewer types or pastes whatever it has.
    Comparing full strings would let `7ea90ebe` slip past a recorded `7ea90ebebe2b...` — the
    exact pair from the wave this guard was written for. Prefix comparison in the shorter
    direction, with a floor, because a 4-character "match" is a collision, not an identity.
    """
    x = (a or "").strip().lower()
    y = (b or "").strip().lower()
    if len(x) < 7 or len(y) < 7:
        return bool(x) and x == y
    return x.startswith(y) or y.startswith(x)


def _predicate_admits(q) -> bool:
    """Whether one predicate lets its attestation through the completion gate.

    `passed is True` is the ordinary answer, and `passed` must be a real bool: a JSON client
    sending `"false"` would otherwise store a truthy string (GRPH-542).

    The exception is a predicate whose check COULD NOT RUN — no base recorded, no `built_by`.
    Those report `passed: False, compared: False` rather than claiming a comparison nobody
    made (GRPH-1007), which would otherwise block a hand-built item forever. A reviewer may
    record a `waived` reason to admit one, and only one of those: a predicate that ran and
    FAILED (`compared: True, passed: False`) is a real refusal and no waiver reaches it.
    """
    if not isinstance(q, dict):
        return False
    if q.get("passed") is True:
        return True
    return q.get("compared") is False and bool(str(q.get("waived") or "").strip())


def valid_attestations(evidence, *, commit: str | None = None) -> list[dict]:
    """Attestations that actually attest something: at least one predicate, all passed.

    **The empty-predicate check is the load-bearing half.** `all([])` is True, so an
    attestation carrying `predicates: []` would satisfy "nothing failed" vacuously and the
    completion gate would pass an item nobody checked. That is GRPH-466's shape exactly — a
    guard that held because it had nothing to hold against — and it is the failure this
    receipt exists to prevent, so it must not be reintroduced by the receipt itself.

    `commit` narrows to attestations bound to one revision. Passing None asks the weaker
    question "was this ever attested" rather than "is this attested AS IT STANDS"; see
    `has_valid_attestation` for why the caller has to supply it.
    """
    out = []
    for a in attestation_receipts(evidence):
        preds = a.get("predicates") or []
        # `passed` must be a real bool here too, not only at normalize. Stored rows
        # predate that check (and other writers skip it); `all(q.get("passed"))` is
        # True for the JSON-client string `"false"` — the exact case GRPH-542 exists
        # to stop, and the empty-predicate stored-row hole wearing different clothes.
        if not preds or not all(_predicate_admits(q) for q in preds):
            continue
        if commit is not None and a.get("commit") != commit:
            continue
        out.append(a)
    return out


def has_valid_attestation(evidence, *, commit: str | None = None) -> bool:
    """The question the completion gate asks (GRPH-543).

    Graphban cannot observe the working tree, so it cannot tell on its own whether an
    attestation is CURRENT — only whether one exists. Staleness is therefore the caller's
    to assert, by naming the commit it is completing at. That is a real limit and it is
    stated here rather than in a comment on the gate, because this is the function anyone
    reaching for the guarantee will read first.
    """
    return bool(valid_attestations(evidence, commit=commit))


def attested_predicates(evidence, *, commit: str | None = None) -> set[str]:
    """Every predicate name that PASSED on a valid attestation (GRPH-569).

    Unioned ACROSS attestations, because adapters are separate and each answers what it can:
    CI attests `suite_green`, a reviewer attests `conformance`, a probe attests
    `sabotage_observed`. Requiring one adapter to carry them all would mean an install could
    only ever require what its most capable adapter emits.

    **`valid_attestations` is what makes a failing predicate not count, and it is the only
    thing that does.** It admits a receipt only when EVERY predicate on it passed, so a name
    riding on an attestation with another failing predicate has not been attested, it has
    been contradicted — and by the time the names are read here, no failing one can remain.

    There is deliberately no `if q.get("passed")` filter below. It reads like a safety net and
    is dead code against that precondition: it can never exclude anything, so it would pass
    every test while carrying none of the property, and the first person to change
    `valid_attestations` would trust a guard that had never once fired. The mechanism is
    named here instead, and `test_predicates_are_read_only_from_sound_receipts` sabotages the
    real one.
    """
    # PASSED, not merely present. A waived predicate rides on an admitted receipt
    # (GRPH-1007) and its name would otherwise satisfy `missing_predicates`, so a reason
    # string would stand in for a check that never ran — the laundering path the waiver is
    # explicitly not meant to open. A waiver admits ONE item past completion; it does not
    # make a required guarantee true for anything that asks whether it holds.
    return {str(q.get("name") or "")
            for a in valid_attestations(evidence, commit=commit)
            for q in (a.get("predicates") or [])
            if q.get("passed") is True} - {""}


def missing_predicates(evidence, required, *, commit: str | None = None) -> list[str]:
    """Required predicate names that nothing has attested, in a stable order.

    **Absent is not failing, and the two call for opposite actions.** A missing predicate
    means nothing ran that checks it — go and run the adapter. A failing one means something
    ran and found a problem — go and read it. The completion gate reports them separately for
    that reason; collapsing them would send half its readers to the wrong place, which is the
    defect GRPH-543 already fixed once for stale-versus-missing.

    This helper answers only the absent half. `failing_predicates` answers the other; the
    CALL in `update_item` splits the two so a required name that ran and failed is not
    reported as never run (GRPH-569 bounce).
    """
    return sorted(set(required or []) - attested_predicates(evidence, commit=commit))


def failing_predicates(evidence, *, commit: str | None = None) -> set[str]:
    """Predicate names that something RAN and reported as failing (GRPH-569).

    Distinct from `missing_predicates`: those are names nobody attested as passing. A
    name can sit in both — required, never passed, but DID fail — and that is a third
    answer, not "nobody looked". `valid_attestations` drops the whole receipt, so
    reading names only from there would make every failure look like an absence.

    `commit` narrows the same way the rest of the gate does: a failure at another
    revision is not a failure of the head being completed.
    """
    names: set[str] = set()
    for a in attestation_receipts(evidence):
        if commit is not None and a.get("commit") != commit:
            continue
        for q in a.get("predicates") or []:
            if not isinstance(q, dict):
                continue
            name = str(q.get("name") or "")
            if name and q.get("passed") is False:
                names.add(name)
    return names


#: Refusal kinds that are an expected wait rather than a lesson: the evidence note is
#: written, a memory shard is not. `pr_cooldown` resolves itself, and a shard saying "the
#: cooldown had 18s left" would ride every later brief as a lesson (GRPH-1234). Every other
#: kind (`attestation_missing`, the failed-predicate refusals) names something to change, so
#: it still writes.
_NO_SHARD_REFUSALS = frozenset({"pr_cooldown"})


def record_refusal(db: Session, item: Item, *, predicate: str, detail: str) -> None:
    """Write a gate refusal where the next agent will meet it (GRPH-550).

    A gate that blocks without teaching gets routed around, and a gate that is routinely
    bypassed is worse than none — it reads as protection while protecting nothing. So a
    refusal lands twice: as evidence on the item, and as a memory shard that
    `search_memory` will surface to whoever plans similar work next.

    **At refusal time, not on completion.** The first design routed this through
    `extract_lessons`, which fires on `done` — so a refused item never completed and the
    loop had no mechanism at all. Refusals must compound even for items that are abandoned
    or never finish, because those teach the most: an item refused and then dropped is
    exactly the case nobody writes up.

    **Committed deliberately.** The caller raises immediately after this returns, and an
    exception unwinds the session — so a refusal recorded without committing would vanish
    with the failure it describes, which is the same defect one level down.

    **PUBLISHED, not a candidate**, which is the one decision here worth arguing. The
    trusted-publication boundary (AL-49) keeps UNREVIEWED AGENT SELF-REPORTS out of
    retrieval, and `search` honours it by returning published shards only. A gate refusal is
    not a self-report: the server refused, and it knows exactly why. Provenance is the
    system rather than the agent, which is what that boundary sorts on. Filed as a candidate
    it would sit in the triage queue, never surface, and the compounding this exists for
    would not happen. `origin` marks it so these stay filterable and auditable.
    """
    from sqlalchemy import select as _select

    from app.embeddings import safe_embed
    from app.models import MemoryShard
    from app.services import memory as memory_svc

    receipt = {"kind": "note",
               "detail": f"refused at `done` ({predicate}): {detail}"}
    item.evidence = append_evidence(item.evidence, [receipt])
    if predicate in _NO_SHARD_REFUSALS:
        db.commit()
        return

    # Keyed on (item, predicate) — NOT on the commit. A non-functional refactor changes the
    # SHA, so including it would re-emit the same unresolved refusal as a fresh shard and
    # produce exactly the flooding this rule exists to prevent.
    source = f"gate refusal: {predicate}"
    text = (
        f"{item.key} was refused at `done` — {detail} "
        f"Completion needs an `attestation` receipt on the item, and only a key carrying the "
        f"`gate` scope may write one: a reviewer signing off with a commit, or CI. Recording "
        f"`test` or `sabotage` receipts is proof of work but does not open the gate."
    )
    existing = db.scalar(_select(MemoryShard).where(
        MemoryShard.item_id == item.id, MemoryShard.source == source))
    if existing is None:
        memory_svc.add_memory(
            db, text_body=text, scope="item", source=source, item_id=item.id,
            project_id=item.project_id, status="published", origin="gate",
            auto_triage=False)
    elif existing.text != text:
        # Updated in place rather than added beside. Two shards saying almost the same thing
        # is the noise the dedupe key exists to avoid, and re-embedding keeps the vector
        # honest about the text it now holds.
        existing.text = text
        existing.embedding = safe_embed(text)
    # `add_memory` commits on the create path, so this is load-bearing only on the UPDATE
    # one — where the text changed because a different predicate started failing. Kept
    # explicit rather than relying on that: a reader should not have to know which branch
    # another service happens to commit in, and the failure if it changed would be a
    # refusal that quietly stopped persisting.
    db.commit()


class MissingAttestation(Exception):
    """`done` was asked for on an item nothing has attested (GRPH-543).

    Its own class rather than a ValueError so the boundaries can map it to a `conflict` —
    the state is wrong, not the request — exactly as `MissingAdversarialEvidence` is.
    """


class EvidenceRequired(Exception):
    """The `build.engine_evidence` library rule is on and this item, moving to review, lacks the
    evidence its class needs (GRPH-1271). A 409 at the boundaries, naming the rule."""


class EvidenceCIFailed(EvidenceRequired):
    """CI answered at the item's head and the answer was a failure (GRPH-3453). Waiting does
    not change it, so a boundary must not hint at waiting: the fix is a new push."""


class PRCooldown(Exception):
    """`done` was asked for too soon after the PR was linked (GRPH-567).

    Its own class for the same reason as `MissingAttestation`, and mapped the same way: the
    caller is permitted and the request is well formed — the outcome simply cannot be known
    yet. It is also the one refusal in this file that FIXES ITSELF, so the message says when
    rather than what to change.
    """


class PRCINotGreen(PRCooldown):
    """The cooldown is over, or CI has already answered, and `suite_green` is not attested at
    the PR's head (GRPH-1345). A PRCooldown so every caller that already refuses `done` on a
    cooldown still refuses on this, but unlike its parent it does NOT clear itself: waiting
    longer changes nothing. A boundary that hints "wait and retry" for PRCooldown must catch
    this subclass first and name the action instead (see mcp_server)."""


class NoPRForBranch(PRCINotGreen):
    """`done` was asked for an item whose work is on a branch and has no PR (GRPH-1457).

    A PRCINotGreen so every caller that refuses on a PR gate refuses here too, and with the
    same "this does not clear itself" reading: the fix is a PR, not more waiting.
    """


#: A link to a proposed change, as opposed to any other URL an item might carry.
#:
#: GitHub and GitLab spell it differently and both are matched; anything else is not a PR
#: and must not start a cooldown. Deliberately NOT a general "is this a code host" guess —
#: an unrecognised forge stays outside the gate rather than being delayed by a pattern that
#: happened to match, because a cooldown nobody can explain is worse than none.
_PR_URL_MARKERS = ("/pull/", "/pull-requests/", "/merge_requests/")


def is_pr_url(url: str) -> bool:
    """Does this URL point at a pull/merge request?"""
    return any(marker in (url or "").lower() for marker in _PR_URL_MARKERS)


ENGINE_EVIDENCE_RULE = "build.engine_evidence"
# The prose fallback, for `test` receipts written before the structured fields existed. A skip
# count is a pytest summary ("6402 passed, 38 skipped"), not a partial run; a file count is
# partial only in the "on N files" form ("120 test files, all passed" is a full run described).
_PARTIAL_RUN = re.compile(
    r"\bonly\b|\bpartial(?:ly)?\b|\bsubset\b|\bselected\b|\bsmoke\b|\bnot (?:run|ran|executed)\b"
    r"|\bon \d+ (?:test )?(?:files?|modules?)\b|\s-k\s|\b[1-9]\d* (?:failed|errors?)\b", re.I)
_FULL_RUN = re.compile(r"\b(?:full|entire|whole|complete)\b|\ball (?:tests|files)\b", re.I)


def _full_engine_run(receipts, engine: str) -> bool:
    """Whether a `test` receipt records a FULL, green run on `engine`.

    Read from the structured fields (PRD-63 D2: free text never decides): `engine` names it,
    `scope` is `full`, and `failed` is recorded as 0. A skip count never makes a run partial.
    A receipt carrying none of the fields predates them and falls back to its prose, where a
    partial run ("Postgres on 4 files only"), a denial ("Postgres NOT run"), a failure count or
    a line that never says it was the whole suite does not count: absence never reads as clean.
    """
    from app.services import fleet as fleet_svc

    for e in receipts or []:
        if not isinstance(e, dict) or e.get("kind") != "test":
            continue
        if any(k in e for k in ("engine", "scope", *_TEST_COUNTS)):
            if (e.get("engine") == engine and e.get("scope") == "full"
                    and e.get("failed") == 0 and not isinstance(e.get("failed"), bool)):
                return True
            continue
        line = str(e.get("detail") or "")
        if (engine in line.lower() and _FULL_RUN.search(line) and not _PARTIAL_RUN.search(line)
                and not fleet_svc.denial_in(engine, line)):
            return True
    return False


def _newest_suite_green(evidence, commit: str) -> dict | None:
    """The newest `suite_green` predicate with a real verdict at `commit`, or None."""
    found = None
    for a in attestation_receipts(evidence):
        if a.get("commit") != commit:
            continue
        for q in a.get("predicates") or []:
            if (isinstance(q, dict) and q.get("name") == CI_PREDICATE
                    and isinstance(q.get("passed"), bool)):
                found = q
    return found


def require_engine_evidence(db: Session, item: Item, incoming, head: str | None = None) -> None:
    """The `evidence_required` primitive, bound to `build.engine_evidence` (GRPH-1271).

    Read through the layered resolution (`rule_toggles.resolve`), never a constant: a rule absent
    from the loaded library, or off, is no gate. When on, an item of the class (a touchpoint
    containing `path`, default `alembic/versions/`) needs a test receipt recording a full run on
    `engine` (default `postgres`) before it moves to review. Other items are unaffected.

    **The project's test-scope mode decides who may supply the run (GRPH-1404).** In
    `agent_targeted` CI runs the full suites, Postgres job included (the `ci` gate job needs
    it), so a PASSED `suite_green` attestation at the item's CURRENT head satisfies the gate;
    a local full receipt still does too. An attestation at another commit, or a failing one,
    counts for nothing, and with no head named there is nothing to bind it to. The other
    modes keep the local full receipt.

    **A failed run is an answer, not a wait (GRPH-3453).** When the newest `suite_green` at the
    head is a failure the refusal is `EvidenceCIFailed`: it quotes the attestation's detail and
    says to fix and push. A later pass at the same head (a rerun) admits the item.
    """
    from app.services import rule_toggles

    if ENGINE_EVIDENCE_RULE not in rule_toggles.LIBRARY:
        return
    state = rule_toggles.resolve(db, ENGINE_EVIDENCE_RULE, item.project_id)
    if not state["on"]["value"]:
        return
    params = state["params"]["value"] or {}
    path = params.get("path") or "alembic/versions/"
    engine = (params.get("engine") or "postgres").lower()
    if not any(path in (t or "") for t in item.touchpoints or []):
        return
    merged = append_evidence(item.evidence, incoming or [])
    if _full_engine_run(merged, engine):
        return
    waiting = ""
    at = ""
    failed = None
    if rule_toggles.test_scope_mode(db, item.project_id) == "agent_targeted":
        # GRPH-2637. The head under review is the pushed commit, not a stale column.
        # `review_commit` is the call: returning the column here refuses a green push.
        at = review_commit(item, declared=head)
        newest = _newest_suite_green(merged, at) if at else None
        if newest is not None and newest.get("passed") is False:
            failed = newest
        elif at and CI_PREDICATE in attested_predicates(merged, commit=at):
            return
        where = f"{at[:12]}" if at else "(none is recorded; push and let CI report)"
        keep = ""
        if at:
            keep = (
                " Keep the claim; do not exit. The drain must not start another child "
                f"while CI has not reported {CI_PREDICATE} at this head."
            )
        waiting = (
            f" The project's test scope is agent_targeted, so this item is waiting for "
            f"CI's {engine} run: {CI_PREDICATE} must be attested at its current head "
            f"{where}.{keep} An attestation at another commit or a failing one does not count."
        )
    if state.get("state") == "observing":
        # GRPH-1777: observing records what it would have refused, and lets the item through.
        from app.services import rule_observations
        rule_observations.record(db, item.project_id, ENGINE_EVIDENCE_RULE, "would_refuse",
                                 item_id=item.id, commit=(at or head or item.head_commit),
                                 detail={"path": path, "engine": engine})
        return
    if failed is not None:
        detail = str(failed.get("detail") or "").strip().rstrip(".")
        said = f": {detail}" if detail else " (the attestation records no detail)"
        raise EvidenceCIFailed(
            f"{item.key} cannot move to review while {ENGINE_EVIDENCE_RULE} is on: it touches "
            f"{path} and CI failed at {at[:12]}, where {CI_PREDICATE} is attested as failed"
            f"{said}. Fix it on this branch and push; CI then reports at the new head.")
    raise EvidenceRequired(
        f"{item.key} cannot move to review while {ENGINE_EVIDENCE_RULE} is on: it touches "
        f"{path} and carries no test receipt recording a full {engine} suite run.{waiting} Record one "
        f"as {{kind: test, engine: {engine!r}, scope: 'full', passed, failed: 0, skipped}}; a "
        "partial run, or one with failures, does not count")


def reviewable_handoff(item: Item, incoming_evidence=None) -> bool:
    """Can a reviewer reach this item's work? (GRPH-946)

    A recorded `branch`, or a PR url in its evidence (stored, or arriving in this call). An
    item with neither went to review on SA-575 before its branch was pushed; the reviewer
    bounced it for "no remote branch" and the real defects went unreviewed.
    """
    if (item.branch or "").strip():
        return True
    rows = list(item.evidence or []) + list(incoming_evidence or [])
    if any(is_pr_url(e.get("url", "")) for e in rows if isinstance(e, dict)):
        return True
    # GRPH-2006: a ledger-only item's deliverable is the PRD version it names, not a branch.
    return is_ledger_only(item, incoming_evidence)


#: A PRD key (`PRD-36`, `GBC-P23`) in a receipt's detail (GRPH-2006).
_LEDGER_PRD = re.compile(r"\b(?:PRD-\d+|[A-Z][A-Z0-9]*-P\d+)\b")
#: What pins the PRD to one state: its `body_hash` (16 hex) or a version (`v1.2`, `version 3`).
_LEDGER_PIN = re.compile(
    r"\b(?:[0-9a-f]{16}|v\d+(?:\.\d+)*|version\s+\d+(?:\.\d+)*)\b", re.IGNORECASE)


def ledger_artifact(evidence) -> dict | None:
    """The receipt naming a PRD version or body_hash as this item's artifact, or None.

    GRPH-2006. A planner task whose deliverable is ledger state — a rebaseline, grill
    answers, items filed — has no code and will never have a PR. Its artifact is the PRD
    state it left behind, so the receipt names the PRD and pins which state: the
    `body_hash` `get_prd` returns, or a version. A receipt naming only a PRD pins nothing.
    """
    for e in evidence or []:
        if not isinstance(e, dict) or e.get("kind") == "attestation":
            continue
        detail = str(e.get("detail") or "")
        if _LEDGER_PRD.search(detail) and _LEDGER_PIN.search(_LEDGER_PRD.sub(" ", detail)):
            return e
    return None


def is_ledger_only(item, incoming_evidence=None) -> bool:
    """An item with no touchpoints whose evidence names a PRD version as its artifact.

    GRPH-2006. The PR gates (`pr_unlinked` at claim_review, `pr_missing` at sign_off) do
    not apply to it: there is no code to propose. BOTH halves are required. An item with
    touchpoints claims code, and code still needs its PR whatever a note says; an item with
    no touchpoints and no artifact has named nothing a reviewer can check. A stale `branch`
    inherited from the filing session does not make it code (a planner clears it with
    `update_item(clear_branch=true)`).
    """
    if [t for t in (getattr(item, "touchpoints", None) or []) if str(t).strip()]:
        return False
    rows = list(getattr(item, "evidence", None) or []) + list(incoming_evidence or [])
    return ledger_artifact(rows) is not None


def _submitter_branch(db: Session, item: Item, submitted_by: str) -> str:
    """The branch the calling agent registered, when the item has none of its own yet."""
    if (item.branch or "").strip():
        return ""
    agent = db.get(Agent, submitted_by)
    return ((agent.branch if agent is not None else "") or "").strip()


def _effective_review_branch(db: Session, item: Item, submitted_by: str, fields: dict) -> str:
    """The branch a move to review would hand a reviewer.

    The incoming `branch` wins, then the item's own, then the submitter's registered
    branch. That last one is stamped onto the row later in this same call, so the
    gate has to read it now. An empty string is not a write.
    """
    incoming = fields.get("branch")
    if isinstance(incoming, str) and incoming.strip():
        return incoming.strip()
    own = (item.branch or "").strip()
    if own:
        return own
    return _submitter_branch(db, item, submitted_by)


def pr_linked_at(evidence, existing=None):
    """When this item's PR was FIRST linked, or None.

    `existing` wins whenever it is set. Re-posting the same URL — or posting a second one —
    must not restart the clock, because the cooldown would then be escaped by the cheapest
    available action, and an agent that wanted to escape it would not have to know it exists.
    """
    if existing is not None:
        return existing
    if any(is_pr_url(e.get("url", "")) for e in evidence or [] if isinstance(e, dict)):
        return utcnow()
    return None


#: The predicate that says CI ran and passed. Its presence at the PR's head or merge commit
#: is the thing the cooldown was waiting for, so once it is there the wait is over.
CI_PREDICATE = "suite_green"


def pr_commits(evidence, *named) -> list[str]:
    """The commits this item's PR is known by, most specific first (GRPH-947).

    `named` is what the caller says it is completing at — a reported head, or the SHA a
    reviewer passes to sign_off — and comes first. After that, any commit a PR `url` receipt
    names: the fleet's merge receipt carries the squash SHA there (GRPH-846), and that is the
    merge commit CI attests after the PR lands. Empty means nobody named one, which is not
    the same as "nothing to wait for" — see `refuse_if_pr_cooling_down`.
    """
    out: list[str] = []
    for c in named:
        c = (c or "").strip()
        if c and c not in out:
            out.append(c)
    for e in evidence or []:
        if not isinstance(e, dict) or e.get("kind") != "url" or not is_pr_url(e.get("url", "")):
            continue
        c = str(e.get("commit") or "").strip()
        if c and c not in out:
            out.append(c)
    return out


def _range_receipts(db, item, commits) -> list[dict]:
    """CI receipts on OTHER items of this project whose `range` lists one of `commits`
    (GRPH-1411). Each is a copy tagged `_carried_by` with the carrying item's key.

    A PR run attests its head onto the items its text names, but vouches for every commit in
    the PR; work merged inside another item's PR has no receipt of its own. The server has no
    git, so the range CI recorded is the only way to tell that head H contains commit c.
    """
    wanted = [c for c in commits if c]
    if not wanted:
        return []
    # Every item in the project, read only on a gated `done` whose item has no CI answer at
    # its own commit — the rare path, so a scan is acceptable. Narrow it (an index of range
    # commits) if that path ever becomes common.
    rows = db.execute(select(Item).where(Item.project_id == item.project_id,
                                         Item.id != item.id)).scalars().all()
    out: list[tuple[tuple, dict]] = []
    for other in rows:
        for pos, a in enumerate(attestation_receipts(other.evidence)):
            if not any(isinstance(q, dict) and q.get("name") == CI_PREDICATE
                       for q in a.get("predicates") or []):
                continue
            covered = list(a.get("range") or [])
            if not any(same_commit(r, c) for r in covered for c in wanted):
                continue
            out.append((_run_order(a, pos), {**a, "_carried_by": other.key}))
    # Oldest first, so the caller's `[-1]` is the latest run.
    return [a for _, a in sorted(out, key=lambda t: t[0])]


#: `.../actions/runs/<id>` and optional `/attempts/<n>` in a receipt's `run_ref`.
_RUN_REF = re.compile(r"/runs/(\d+)(?:/attempts/(\d+))?")


def _run_order(receipt: dict, pos: int) -> tuple:
    """Sort key for CI runs across items: GitHub's run id (monotonic), then the attempt, then
    the receipt's place on its item. Receipts carry no timestamp, and a re-run keeps its run
    id and raises its attempt, so this is the order the runs happened in."""
    m = _RUN_REF.search(str(receipt.get("run_ref") or ""))
    if not m:
        return (0, 0, pos)
    return (int(m.group(1)), int(m.group(2) or 0), pos)


def _covered_here(receipt: dict, commits) -> str:
    """The first of `commits` that `receipt`'s range lists, shortened for a message."""
    for c in commits:
        if c and any(same_commit(r, c) for r in receipt.get("range") or []):
            return c[:12]
    return "?"


def _carried_note(receipt: dict, commits) -> dict:
    """The receipt that says WHY a carried-green item was let through (GRPH-1411): the run,
    its head, and the item that holds the attestation. A note, never an attestation — the
    pass is the carrying item's; this records only that the gate relied on it."""
    run = receipt.get("run_ref") or "an unnamed run"
    return {
        "kind": "note",
        "detail": (f"pr_ci_green carried: {CI_PREDICATE} by {receipt.get('adapter')} run "
                   f"{run} at head {str(receipt.get('commit'))[:12]}, attested on "
                   f"{receipt.get('_carried_by')}, whose PR range covered "
                   f"{_covered_here(receipt, commits)}"),
    }


#: GRPH-1619. An item whose deliverable lives in ANOTHER repository declares it with a tag
#: `repo:<host/owner/name>` (or `repo:<owner/name>`, read as GitHub). That repo's CI does not
#: report to Graphban, so no `suite_green` can ever arrive for its head; a reviewer cites the
#: external run instead, and `fleet.sign_off` records it under this adapter and predicate —
#: never as `suite_green`, which stays this repo's CI's word alone.
REPO_TAG_PREFIX = "repo:"
EXTERNAL_CI_ADAPTER = "fleet.sign_off.external_ci"
EXTERNAL_CI_PREDICATE = "external_ci_green"


def declared_repo(item) -> str | None:
    """The repo an item's `repo:` tag names, normalized (`github.com/owner/name`), or None.

    A tag that does not read as a repo is not a declaration: the gate falls back to the
    ordinary in-repo rules rather than guessing what was meant."""
    from app.services.projects import normalize_repo_url

    for t in item.tags or []:
        t = str(t or "").strip()
        if not t.lower().startswith(REPO_TAG_PREFIX):
            continue
        raw = t[len(REPO_TAG_PREFIX):].strip()
        if raw.count("/") == 1 and "://" not in raw and ":" not in raw:
            raw = f"github.com/{raw}"
        try:
            return normalize_repo_url(raw)
        except ValueError:
            return None
    return None


def external_repo(db, item) -> str | None:
    """The OTHER repo this item's deliverable lives in, or None for an in-repo item.

    None when nothing is declared, and None when the declared repo IS this project's own
    `repo_url`: that repo's CI reports here, so `suite_green` is the only proof it gets."""
    repo = declared_repo(item)
    if repo is None:
        return None
    project = db.get(Project, item.project_id)
    own = (getattr(project, "repo_url", None) or "").strip().lower() if project else ""
    if own and own == repo:
        return None
    return repo


def external_ci_green(db, item, evidence, commits) -> dict | None:
    """The reviewer-cited external CI receipt at one of `commits`, for an external item only.

    Read only through `external_repo`: an in-repo item carrying such a receipt (a tag
    removed after sign_off, a hand-posted attestation) is NOT let through on it."""
    repo = external_repo(db, item)
    if repo is None:
        return None
    for a in valid_attestations(evidence):
        if a.get("adapter") != EXTERNAL_CI_ADAPTER:
            continue
        names = {q.get("name") for q in a.get("predicates") or [] if q.get("passed") is True}
        if EXTERNAL_CI_PREDICATE not in names:
            continue
        if any(same_commit(str(a.get("commit") or ""), c) for c in commits if c):
            return a
    return None


def effective_required_predicates(db, project_id) -> list[str]:
    """The predicates `done` needs: the deployment's `required_predicates`, read live, plus the
    names the project added with the `merge.done_predicates` rule (GRPH-1426)."""
    from app.services import rule_toggles

    return rule_toggles.done_predicate_names(db, project_id)


def refuse_if_predicates_missing(db, item, merged, head) -> None:
    """Raise MissingAttestation when a required predicate has no passing attestation at
    `head`. Shared by `update_item` and `fleet.sign_off` (GRPH-1426): a sign-off passes the
    same gate. A predicate that did not run is not a pass."""
    required = effective_required_predicates(db, item.project_id)
    # GRPH-1619: an item whose deliverable lives in another repo can never get this repo's
    # `suite_green`; the reviewer's cited external run at the same head stands in for it.
    if CI_PREDICATE in required and head and external_ci_green(db, item, merged, [head]):
        required = [n for n in required if n != CI_PREDICATE]
    absent = missing_predicates(merged, required, commit=head or None)
    if not absent:
        # GRPH-1777: an observing `merge.done_predicates` records what it would have refused.
        from app.services import rule_observations, rule_toggles
        watched = missing_predicates(
            merged, rule_toggles.observed_done_predicates(db, item.project_id),
            commit=head or None)
        if watched:
            rule_observations.record(db, item.project_id, rule_toggles.DONE_PREDICATES_RULE,
                                     "would_refuse", item_id=item.id, commit=head or None,
                                     detail={"missing": watched})
    if absent:
        attested = sorted(attested_predicates(merged, commit=head or None))
        failed = [n for n in absent
                  if n in failing_predicates(merged, commit=head or None)]
        never_run = [n for n in absent if n not in failed]
        # Split here, not in missing_predicates. A GREEN suite_green receipt makes
        # has_valid_attestation true, so the gate above never sees the failing
        # conformance receipt — and without this split the CALL always said
        # "nobody has run" for a check that ran and failed (GRPH-569 bounce).
        bits: list[str] = []
        if failed:
            bits.append(
                f"{', '.join(failed)} ran and failed — that is a check that "
                "failed, so read what it found rather than running the adapter again"
            )
        if never_run:
            bits.append(
                f"nothing has attested {', '.join(never_run)}. That is a check "
                "nobody has run rather than a check that failed — the adapter that "
                "answers it has not reported, so run it rather than looking for a "
                "problem in what did"
            )
        what = ". ".join(bits)
        if failed and not never_run:
            detail = f"{', '.join(failed)} ran and failed."
        elif never_run and not failed:
            detail = f"nothing has attested {', '.join(never_run)}."
        else:
            detail = (
                f"{', '.join(failed)} ran and failed; "
                f"nothing has attested {', '.join(never_run)}."
            )
        record_refusal(db, item, predicate="attestation_incomplete", detail=detail)
        raise MissingAttestation(
            f"{item.key} cannot move to done: this project requires the predicate(s) "
            f"{', '.join(required)}. "
            + (f"What IS attested: {', '.join(attested)}. " if attested else "")
            + what
        )


#: The adapter `fleet.sign_off` writes its receipt under.
SIGN_OFF_ADAPTER = "fleet.sign_off"


def signed_off_at(evidence, head: str | None) -> bool:
    """A passing `fleet.sign_off` receipt bound to `head` (any commit when no head is known)."""
    return any(a.get("adapter") == SIGN_OFF_ADAPTER
               for a in valid_attestations(evidence, commit=head or None))


def refuse_if_unreviewed(db, item, merged, head) -> None:
    """Raise MissingAttestation when `done` has no independent sign-off at `head` and the
    project's `review.sign_off_before_done` rule is on (GRPH-1940; on unless a person turned it
    off). The message names the rule and the way to loosen it — a recommendation an agent can
    relay, not a switch it can flip: agents only tighten (GRPH-P91)."""
    from app.services import rule_toggles
    if signed_off_at(merged, head):
        return
    if not rule_toggles.sign_off_before_done(db, item.project_id):
        return
    rule = rule_toggles.SIGN_OFF_BEFORE_DONE_RULE
    detail = f"no independent sign-off ({rule} is on)."
    record_refusal(db, item, predicate="sign_off_missing", detail=detail)
    raise MissingAttestation(
        f"{item.key} cannot move to done: {detail} A reviewer signs it off, or a person "
        "closes it with owner-close; to allow done without review, a person can switch this "
        "project to the exploratory level on the Rules page."
    )


def ci_run_in_progress(evidence, commits) -> dict | None:
    """GRPH-1416. The newest CI run announced as started at one of `commits` and not answered since.

    CI posts a `ci_in_progress` attestation when a run begins (scripts/attest_ci.py
    `--mode started`). It is an announcement, not a verdict: it carries no `suite_green`, so it
    never satisfies the gate. A later `suite_green` receipt (pass or fail) at the same commit
    answers it; the evidence array only grows, so list order is time order.
    """
    live = None
    for e in _ci_run_records(evidence):
        names = {q.get("name") for q in e.get("predicates") or [] if isinstance(q, dict)}
        at = str(e.get("commit") or "")
        if not any(same_commit(at, c) for c in commits):
            continue
        if CI_RUNNING_PREDICATE in names:
            live = e
        elif CI_PREDICATE in names and live is not None and same_commit(
                str(live.get("commit") or ""), at):
            live = None
    return live


def recorded_pr_url(item) -> str:
    """A PR url recorded on the item outside its evidence (`github_url`, or a legacy `pr`
    dict's `url`), or "". Only a pull/merge request counts: an issue link is not a PR."""
    url = (getattr(item, "github_url", "") or "").strip()
    if is_pr_url(url):
        return url
    pr = getattr(item, "pr", None)
    url = str(pr.get("url") or "").strip() if isinstance(pr, dict) else ""
    return url if is_pr_url(url) else ""


#: The paths a no-PR refusal names, so "no PR" never reads as "no CI needed" (GRPH-1633).
NO_PR_PATHS = (
    "Open a PR for the branch (gbfleet proposes branches on `until`) or link its URL on the "
    "item, let CI attest suite_green at its head, then retry. Work that landed some other way "
    "(merged by hand, or in another repository) is closed by a project owner naming the merge "
    "commit (owner close), not by a sign-off. An item with no code at all carries no branch "
    "and no head commit, and this gate does not apply to it")


def _refuse_if_branch_has_no_pr(db, item, incoming_evidence, commit=None) -> None:
    """GRPH-1457, GRPH-1633: an item whose work is on a branch needs a linked PR to reach `done`.

    A missing PR used to read as "no PR needed": the cooldown and `suite_green` gate apply
    only to an item with a linked PR, so a branch nobody proposed went `done` with no CI
    attestation and its code on no PR. GRPH-1457 closed that only for a branch carrying the
    supervisor's salvage note; GRPH-1615 and GRPH-1614 went `done` from ordinary built
    branches the same way. So the trigger is the work itself: a recorded `branch`, or a
    `head_commit` the builder reported (or the commit the caller is completing at). Only ``linked is None`` reaches here, so no PR url is
    in the evidence or on the item; an owner's close is exempt (the owner names the merge).
    """
    branch = (item.branch or "").strip()
    head = (commit or item.head_commit or "").strip()
    if not branch and not head:
        return
    merged = append_evidence(item.evidence, incoming_evidence)
    if any(a.get("adapter") == OWNER_CLOSE_ADAPTER for a in valid_attestations(merged)):
        return
    # GRPH-2006: no touchpoints and a PRD version named as the artifact — nothing to propose.
    if is_ledger_only(item, incoming_evidence):
        return
    where = f"branch {branch}" if branch else f"commit {head[:12]}"
    record_refusal(db, item, predicate="pr_missing",
                   detail=f"work is on {where} and no PR is linked")
    raise NoPRForBranch(
        f"{item.key} cannot move to done: its work is on {where} and no PR is linked, so no CI "
        f"run has attested {CI_PREDICATE} on it and nothing has reached the base. A missing PR "
        f"is not a PR that needs no CI. " + NO_PR_PATHS)


def refuse_if_pr_cooling_down(db, item, incoming_evidence=None, *,
                              commit: str | None = None, review_wait: dict | None = None) -> list[dict]:
    """Raise PRCooldown when `done` is asked for too soon after a PR link (GRPH-567).

    One function, two writers. `update_item` is tested; `fleet.sign_off` is the other
    allowed writer of `done` and used to skip this entirely — a reviewer who linked a
    PR and signed it off in the same minute is the defect the test file names.

    **The wait is for CI, so CI answering ends it (GRPH-947).** A `suite_green` attestation
    at the PR's head or merge commit is the outcome the cooldown exists to give time for;
    refusing an already-merged, already-attested PR for ten minutes protected nothing. Bound
    to a COMMIT, never "any green receipt": a pass at an older head says nothing about the
    code being completed. No commit named means no skip. Since GRPH-1345 the cooldown no
    longer clears itself: once it has expired without a `suite_green` the refusal stands
    until one arrives.

    **A first link that arrives WITH the verdict is stored before the refusal.** Before, the
    stamp was written only by a successful `update_item`, so a `done`/`sign_off` carrying the
    PR's first link measured ~0s, refused, and every retry measured ~0s again. The stamp is
    kept even though the call fails; first link wins, so no later URL moves it.

    **A run on another item can answer (GRPH-1411).** With no CI answer at the item's own
    commit, a run whose recorded PR `range` covered it — attested on whichever item that PR
    named — answers instead; the latest such run decides. Returns the receipts the caller
    must store with the `done` (a note naming the carrying run when one let it through), so
    the acceptance is as readable as a refusal would be.
    """
    cooldown = max(0, int(getattr(settings, "pr_cooldown_seconds", 0) or 0))
    linked = pr_linked_at(incoming_evidence or [], item.pr_linked_at)
    if linked is None and (recorded_pr_url(item) or pr_linked_at(item.evidence)):
        # GRPH-1633: a PR recorded on the item without the stamp (on `github_url`, or a url
        # receipt written before the stamp existed) is a linked PR and gets the CI gate. It
        # used to exempt the item from the no-PR gate AND skip this one.
        linked = utcnow()
    if cooldown and linked is None:
        _refuse_if_branch_has_no_pr(db, item, incoming_evidence or [], commit)
    if not cooldown or linked is None:
        return []
    merged = append_evidence(item.evidence, incoming_evidence or [])
    # An owner.close receipt is the owner saying the work is already on the base.
    # The cooldown waits for CI after a PR is linked; that wait does not apply to a
    # human closing something they already merged (GRPH-1030).
    if any(is_owner_close_merge(a) for a in valid_attestations(merged)):
        return []
    # A new independent pass at an exact head cannot borrow the earlier PR's merge
    # receipt, a stale head column or a different PR's range.
    commits = [review_wait["head"]] if review_wait else pr_commits(merged, commit, item.head_commit)
    if any(CI_PREDICATE in attested_predicates(merged, commit=c) for c in commits):
        return []
    # GRPH-1619: the PR is in another repo whose CI does not report here; a reviewer's cited
    # external run at the head is the CI answer the cooldown was waiting for.
    if external_ci_green(db, item, merged, commits):
        return []
    # GRPH-3052: the project's repository has no CI, so `suite_green` never arrives. The
    # reviewer's recorded run of the project's test command at the head answers instead —
    # read only while a person has the setting on, so the receipt alone lets nothing through.
    from app.services import outside_review, rule_toggles as _toggles
    if (_toggles.no_ci_command(db, item.project_id) is not None
            and outside_review.no_ci_attested(merged, commits)):
        return []
    # GRPH-1404: `agent_full` says the builder's full suites are the proof and the PR's CI is
    # not required, so silence from CI does not block when full receipts exist on BOTH engines.
    # CI saying NO at the item's commit still does.
    from app.services import rule_toggles
    if (rule_toggles.test_scope_mode(db, item.project_id) == "agent_full"
            and all(_full_engine_run(merged, e)
                    for e in rule_toggles.test_scope_engines(db, item.project_id))
            and not any(same_commit(str(a.get("commit") or ""), c) for c in commits
                        for a in attestation_receipts(merged)
                        if any(isinstance(q, dict) and q.get("name") == CI_PREDICATE
                               and q.get("passed") is False for q in a.get("predicates") or []))):
        return []
    waited = (utcnow() - _aware(linked)).total_seconds()
    runs = [a for a in attestation_receipts(merged)
            if any(isinstance(q, dict) and q.get("name") == CI_PREDICATE
                   for q in a.get("predicates") or [])]
    target = commits[0][:12] if commits else None
    if runs:
        last = runs[-1]
        ok = CI_PREDICATE in attested_predicates([last])
        run = (f"the last CI run reported is {last.get('adapter')} "
               + (f"run {last['run_ref']} " if last.get("run_ref") else "")
               + f"at {str(last.get('commit'))[:12]}, which "
               + ("passed there" if ok else f"did not pass {CI_PREDICATE}"))
    else:
        run = f"no CI run has reported {CI_PREDICATE} for it yet"
    # GRPH-1822. The pull loop writes no receipt while checks are absent, still
    # running, or unreadable, so this sentence is the only place that state shows.
    # Empty when the loop has not looked at this head: the old wording stays, and
    # a head nobody asked GitHub about does not grow a reason the box never had.
    from app.services import ci_pull
    clause = ci_pull.refusal_clause(commits, db, item=item, evidence=incoming_evidence)
    if clause:
        run = f"{run}. {clause}"
    # CI ran the suite at the PR's head and it did not pass: that is an answer, not silence,
    # so there is nothing to wait for (GRPH-1345).
    failed_at_head = [a for a in runs
                      if any(same_commit(str(a.get("commit") or ""), c) for c in commits)
                      and CI_PREDICATE not in attested_predicates([a])]
    if not failed_at_head and not review_wait:
        # GRPH-1411: no answer of its own at the commit, so ask the runs on OTHER items whose
        # PR range covered it. Only after the item's own red check: a red run at its own
        # commit is the item's answer and a green run elsewhere does not overrule it. Among
        # the carrying runs the LATEST answers — a PR re-run green after a red one has fixed
        # what the red one saw, and the reverse has broken it.
        carried = _range_receipts(db, item, commits)
        if carried:
            latest = carried[-1]
            if CI_PREDICATE in attested_predicates([latest]):
                return [_carried_note(latest, commits)]
            failed_at_head = [latest]
    if failed_at_head:
        if item.pr_linked_at is None:
            item.pr_linked_at = linked
        bad = failed_at_head[-1]
        failed = (f"{bad.get('adapter')} "
                  + (f"run {bad['run_ref']} " if bad.get("run_ref") else "")
                  + f"at {str(bad.get('commit'))[:12]} did not pass {CI_PREDICATE}"
                  + (f" (carried by {bad['_carried_by']}, whose PR range covered "
                     f"{_covered_here(bad, commits)})" if bad.get("_carried_by") else ""))
        # GRPH-1410: the failure CI named (jobs, first failing tests) rides on the refusal, so
        # a reviewer has the bounce reason in hand rather than reading this as "CI pending".
        why = "; ".join(str(q.get("detail")) for q in bad.get("predicates") or []
                        if isinstance(q, dict) and q.get("name") == CI_PREDICATE
                        and q.get("passed") is False and q.get("detail"))
        record_refusal(db, item, predicate="pr_ci_not_green",
                       detail=f"{failed}: {why}" if why else failed)
        raise PRCINotGreen(
            f"{item.key} cannot move to done: CI failed at {str(bad.get('commit'))[:12]}"
            + (f": {why}" if why else "")
            + f" — {failed}. This is a BOUNCE, not a wait: CI has answered and the answer is "
            f"no, so bounce the item with this failure as the reason. Waiting will not change "
            f"it; the PR needs a fix and a CI run that attests {CI_PREDICATE} at its head")
    # The checks above either answered or refused a real failure. Only silence reaches here.
    # record_refusal COMMITS, so persist this server-generated review and release the lease
    # together with that refusal. Nested evidence is not itself completion evidence. Incoming
    # notes cannot manufacture this field: normalize_evidence takes only known fields.
    if review_wait:
        if item.pr_linked_at is None:
            item.pr_linked_at = linked
        detail = (f"Independent pass by {review_wait['reviewer']} on {review_wait['head']} "
                  f"for {review_wait['pr']} awaits {CI_PREDICATE}. Review lease released. "
                  "An eligible reviewer must sign off again after CI passes.")
        item.evidence = append_evidence(item.evidence, [{"kind": "note", "detail": detail}],
                                        review_wait=review_wait)
        item.review_claimed_by = item.review_claimed_at = None
        record_refusal(db, item, predicate="pr_cooldown", detail=f"{detail} {run}")
        raise PRCooldown(f"{item.key} stays in review. {detail} {run}")
    if waited >= cooldown:
        # GRPH-1416: past the cooldown, but CI announced a run at the head and has not
        # answered. That is a wait, not the "needs an attestation or an owner" dead end below.
        going = ci_run_in_progress(merged, commits)
        if going is not None:
            if item.pr_linked_at is None:
                item.pr_linked_at = linked
            ref = going.get("run_ref") or "(no run reference)"
            at = str(going.get("commit"))[:12]
            record_refusal(db, item, predicate="pr_ci_in_progress",
                           detail=f"waiting on CI run {ref}, in progress at {at}")
            raise PRCooldown(
                f"{item.key} cannot move to done yet: waiting on CI run {ref}, in progress at "
                f"commit {at}. The cooldown is over but the run has not finished, so this is a "
                f"WAIT, not a bounce: retry once {CI_PREDICATE} is attested at the PR's head "
                "— nothing needs changing")
        # The cooldown gave CI time to answer. Silence after it is not a pass.
        if commits or not any(CI_PREDICATE in attested_predicates([a]) for a in runs):
            if item.pr_linked_at is None:
                item.pr_linked_at = linked
            where = (f"commit {target}" if target
                     else "any commit (none is named for its PR)")
            record_refusal(db, item, predicate="pr_ci_not_green",
                           detail=f"cooldown over, no {CI_PREDICATE} at {where}: {run}")
            raise PRCINotGreen(
                f"{item.key} cannot move to done: its PR was linked {int(waited)}s ago, the "
                f"cooldown is over, and {CI_PREDICATE} is not attested for {where} — {run}. "
                f"Waiting will not change this; CI must attest {CI_PREDICATE} at the PR's "
                "head or merge commit")
        return []
    if item.pr_linked_at is None:
        # Persisted by `record_refusal`'s commit below. Nothing else on the item has been
        # written by either caller at this point, so this is the only field that lands.
        item.pr_linked_at = linked
    remaining = int(cooldown - waited)
    waiting_on = (f"waiting on CI for commit {target}: {run}" if target
                  else f"no commit is named for its PR, so no {CI_PREDICATE} attestation can "
                       f"end the wait early ({run})")
    record_refusal(db, item, predicate="pr_cooldown",
                   detail=f"its PR was linked {int(waited)}s ago; "
                          f"{remaining}s of the cooldown remain; {waiting_on}.")
    raise PRCooldown(
        f"{item.key} cannot move to done yet: its PR was linked {int(waited)}s "
        f"ago and the cooldown is {cooldown}s, so CI has not had time to run — "
        f"{waiting_on}. Try again in {remaining}s, or once {CI_PREDICATE} is attested at "
        "the PR's head or merge commit — this refusal clears itself, and nothing "
        "needs changing"
    )


def set_reach(db: Session, item: Item, value: str) -> Item:
    """Declare where this item's work lands (GRPH-832). A PERSON's call, by construction.

    Deliberately NOT a field in `update_item`'s whitelist, and that omission is the whole
    control. `update_item` is the verb every agent holds; this function is reached only from
    `PATCH /api/items/{id}`, which takes a bearer JWT — so setting `deploy`, and clearing it
    again, requires somebody signed in. A worker cannot mark its own ops item as ordinary and
    proceed, which is the only way a declaration is worth anything.

    Unknown values raise. Silently keeping `repo` would be the worst outcome available here:
    the caller believes the item is marked, the divvy hands it to a child, and the refusal
    that should have fired reads as an absence.
    """
    from app.services import reach as reach_svc

    if value not in reach_svc.REACHES:
        raise ValueError(
            f"invalid reach: {value!r}; one of {', '.join(reach_svc.REACHES)}. "
            "`repo` is work that changes files in a worktree; `deploy` is work on a running "
            "system, which no agent may be handed."
        )
    item.reach = value
    db.commit()
    db.refresh(item)
    return item


#: How an item can be closed without delivering anything (GRPH-1671).
RESOLUTION_KINDS = ("duplicate", "superseded", "moved", "framing")
#: The rule a refused resolution cites (services/rules.py).
RESOLUTION_RULE = "close.resolution_points_at_the_work"
# A bare "2596" is this project's item 2596, and a bare "P75" is this project's PRD 75
# (GRPH-2694). Neither falls through to key resolution: the identity rung would read the
# digits as a stored id and could name another project's row.
_BARE_ITEM_NUMBER = re.compile(r"^\d+$")
_BARE_PRD_NUMBER = re.compile(r"^P(\d+)$", re.IGNORECASE)
# Item.number and Prd.number are 32-bit. A longer digit string matches no row; querying
# it raises on Postgres instead of coming back as target_missing.
_NUMBER_MAX = 2_147_483_647


def _close_number(text: str) -> int | None:
    number = int(text)
    if number > _NUMBER_MAX:
        return None
    return number


def _item_numbered(db: Session, project_id: str, number: int) -> Item | None:
    return db.scalar(select(Item).where(Item.project_id == project_id, Item.number == number))


def _prd_numbered(db: Session, project_id: str, number: int) -> Prd | None:
    return db.scalar(select(Prd).where(Prd.project_id == project_id, Prd.number == number))


class ResolutionRefused(ValueError):
    """A close-as-duplicate/superseded the item or its pointer does not allow (GRPH-1671).

    `reason` is a stable code the boundary carries into the refusal: `already_done`,
    `bad_kind`, `target_missing`, `target_self`, `target_other_project`,
    `target_not_done`, `reason_required`, `claim_holder`, `typed_wait`, and for a framing
    close (GRPH-2433) `not_framing`, `clause_mapped`, `has_code`, `no_dependencies`,
    `dependency_not_done`."""

    def __init__(self, reason: str, message: str):
        super().__init__(message)
        self.reason = reason


def resolve_item(db: Session, item_id: str, *, kind: str, of: str = "", reason: str = "",
                 actor: str, actor_agent: str | None = None, defer=None,
                 to: dict | None = None) -> Item | None:
    """Close an item as a duplicate of another, or as superseded, WITHOUT an attestation
    (GRPH-1671).

    The completion gate asks for proof that work was checked. A duplicate did no work, so
    the gate could never open and the item sat in `blocked` forever. This is the one path
    that closes without that proof, and it is narrow on purpose:

    - `duplicate` points at another item in the same project that is itself `done` — its
      own attestation (or its own resolution) is what vouches for the work. Pointing at
      unfinished work is refused, or "duplicate of" would be a way round review.
    - `superseded` points at the item or PRD that replaced it, which need not be done yet,
      and needs a reason.
    - `actor_agent`, when an agent is calling, must not hold this item's build or review
      claim: the builder cannot close its own work this way. WHO may call at all (a
      planner, or the project owner) is the boundary's check — services stay
      principal-free, as `owner_close` does.

    - `moved` points at an item on ANOTHER box: `to={box_label, item_id}` is recorded, no local
      target is needed. It is refused `claimed` while an agent holds the build or review claim.

    The item is `done` but never `delivered` (`Item.delivered`): completeness and the close
    report count the item `of` points at, not this one.
    """
    item = get_item(db, item_id)
    if item is None:
        return None
    if item.status == "done":
        raise ResolutionRefused("already_done", f"{item.key} is already done")
    if kind not in RESOLUTION_KINDS:
        raise ResolutionRefused(
            "bad_kind", f"resolution kind must be one of {', '.join(RESOLUTION_KINDS)}, "
                        f"not {kind!r}")
    from app.services.waits import is_decision_wait, wait_tags_on
    if is_decision_wait(item):
        # GRPH-2240: the same predicate `answer_wait` accepts, so the exit this names is open.
        raise ResolutionRefused(
            "typed_wait", f"{item.key} is a decision wait; answer it first (`answer_wait`, or "
                          "the Answer control), then resolve it")
    if wait_tags_on(item):
        raise ResolutionRefused(
            "typed_wait", f"{item.key} is a typed human wait; clear it the way a wait clears "
                          "(answer it, or mark it done when the person has acted)")
    if actor_agent and actor_agent in {item.claimed_by, item.review_claimed_by}:
        raise ResolutionRefused(
            "claim_holder", f"{actor_agent} holds {item.key}'s "
            f"{'build' if actor_agent == item.claimed_by else 'review'} claim; the agent "
            "working an item cannot close it as a duplicate or superseded. Release it, and "
            "let a planner or the project owner close it")
    if kind == "framing":
        return _close_framing(db, item, reason=reason, actor=actor, defer=defer)
    if kind == "moved":
        if item.claimed_by or item.review_claimed_by:
            raise ResolutionRefused(
                "claimed", f"{item.key} is claimed by an agent; it cannot be moved "
                           "to another box while one holds its build or review claim")
        box = str((to or {}).get("box_label") or "").strip()
        remote = str((to or {}).get("item_id") or "").strip()
        if not box or not remote:
            raise ResolutionRefused("target_missing", "a move names to: {box_label, item_id}")
        resolution = {
            "kind": "moved",
            "of": "",
            "to": {"box_label": box, "item_id": remote},
            "reason": (reason or "").strip() or f"moved to {box} as {remote}",
            "by": actor,
            "at": utcnow().isoformat(),
        }
        return _close_resolved(db, item, resolution, defer)
    why = (reason or "").strip()
    if kind == "superseded" and not why:
        raise ResolutionRefused(
            "reason_required", "superseded needs a one-line reason: what replaced it and why")
    ref = (of or "").strip()
    target_item = None
    target_prd = None
    item_digits = _BARE_ITEM_NUMBER.fullmatch(ref)
    prd_digits = _BARE_PRD_NUMBER.fullmatch(ref)
    if item_digits:
        number = _close_number(item_digits.group(0))
        if number is not None:
            target_item = _item_numbered(db, item.project_id, number)
    elif prd_digits and kind == "superseded":
        number = _close_number(prd_digits.group(1))
        if number is not None:
            target_prd = _prd_numbered(db, item.project_id, number)
    elif ref:
        tid = keys.resolve_item(db, ref)
        if tid:
            target_item = db.get(Item, tid)
        elif kind == "superseded":
            pid = keys.resolve_prd(db, ref)
            target_prd = db.get(Prd, pid) if pid else None
    if target_item is None and target_prd is None:
        raise ResolutionRefused(
            "target_missing",
            f"{ref or '(nothing)'} is not an item" + (" or PRD" if kind == "superseded" else "")
            + " — name the one that carries the work")
    target_project = (target_item or target_prd).project_id
    if target_project != item.project_id:
        raise ResolutionRefused(
            "target_other_project", f"{ref} is in another project; a resolution points at "
                                    f"work in {item.key}'s own project")
    if target_item is not None and target_item.id == item.id:
        raise ResolutionRefused("target_self", f"{item.key} cannot resolve to itself")
    if kind == "duplicate" and target_item is None:
        raise ResolutionRefused("target_missing", f"a duplicate points at an item, not {ref}")
    if kind == "duplicate" and target_item.status != "done":
        raise ResolutionRefused(
            "target_not_done",
            f"{target_item.key} is {target_item.status}, not done. A duplicate points at work "
            "that has been finished and checked; until it is, close this one as superseded "
            "or leave it open")
    resolution = {
        "kind": kind,
        "of": target_item.key if target_item is not None else target_prd.key,
        "reason": why,
        "by": actor,
        "at": utcnow().isoformat(),
    }
    return _close_resolved(db, item, resolution, defer)


def _outcome_branch(detail: str) -> str:
    """The branch a build-outcome note names: its first backticked token, else ''.

    `_build_outcome_receipt` puts the branch there for every outcome. A later
    backticked token is a short sha, not another branch."""
    found = re.search(r"`([^`\s]+)`", detail)
    return found.group(1) if found else ""


def _last_build_outcome(evidence, branch: str | None = None) -> str:
    """The outcome of the newest `gbfleet: build outcome: <x>` note, else ''.

    Pass `branch` to keep only the notes that name it. A `nothing` recorded for an
    older branch does not say the branch the item holds now is empty (GRPH-3548).
    """
    from app.services.fleet import BUILD_OUTCOME_MARKER
    want = (branch or "").strip()
    out = ""
    for e in (evidence or []):
        if not isinstance(e, dict):
            continue
        detail = str(e.get("detail") or "").strip()
        if not detail.startswith(BUILD_OUTCOME_MARKER):
            continue
        if want and _outcome_branch(detail) != want:
            continue
        out = (detail[len(BUILD_OUTCOME_MARKER):].split() or [""])[0].strip(":;,.")
    return out


def framing_refusal(db: Session, item: Item) -> ResolutionRefused | None:
    """The refusal a framing close would raise for `item`, or None when it would be accepted
    (GRPH-3530). The close reports the first refusal in content then dependency order.
    The claim sweep shares both checks and can test dependencies first."""
    prd = db.get(Prd, item.prd_id) if item.prd_id else None
    refusal = _framing_content_refusal(item, prd)
    if refusal is not None:
        return refusal
    dep_ids = list(dict.fromkeys(db.scalars(select(Link.b).where(
        Link.type == "dependency", Link.a == item.id)).all()))
    deps = [d for d in (db.get(Item, i) for i in dep_ids) if d is not None]
    return _framing_dependency_refusal(item, deps)


def _framing_content_refusal(item: Item, prd: Prd | None) -> ResolutionRefused | None:
    from app.services import prds as prds_svc
    from app.services.fleet import parse_acceptance

    section = (item.prd_section or "").strip()
    if prd is None or not section:
        return ResolutionRefused(
            "not_framing", f"{item.key} is not on a PRD section, so it frames nothing; "
                           "a framing close is for an item decompose filed for a section")
    clauses = prds_svc.section_clauses(prd, section)
    if clauses is None:
        return ResolutionRefused(
            "not_framing", f"{prd.key} has no section {section!r} any more, so whether a "
                           "clause maps to it cannot be read")
    clauses = [*clauses, *parse_acceptance(item.description or "")[0]]
    if clauses:
        return ResolutionRefused(
            "clause_mapped", f"an acceptance clause maps to {item.key}'s section "
                             f"{section!r} ({clauses[0]!r}), so it is work and closes by "
                             "sign-off, not as framing")
    # A branch the drain recorded for a build that left nothing is not code (GRPH-3530).
    # A PR, a head commit, or any commit an attempt recorded still is. `recorded_heads`
    # only sees `gbfleet: head is`. A salvage (`stranded`) is a commit `branch_heads`
    # names, and a later `nothing` on the same branch must not erase it.
    recorded = list(dict.fromkeys([
        *recorded_heads(item.evidence),
        *(sha for _i, _branch, sha in branch_heads(item.evidence) if sha),
    ]))
    nothing_built = _last_build_outcome(item.evidence) == "nothing" and not recorded
    named_commit = (item.head_commit or "").strip() or (recorded[0] if recorded else "")
    code = [f"{name} {value}" for name, value in (
        ("PR", item.pr), ("branch", None if nothing_built else item.branch),
        ("commit", named_commit))
        if (value or "").strip()]
    if code:
        return ResolutionRefused(
            "has_code", f"{item.key} carries code ({', '.join(code)}); a framing item builds "
                        "nothing, so review it and sign it off instead")
    return None


def _framing_dependency_refusal(item: Item, deps: list[Item]) -> ResolutionRefused | None:
    if not deps:
        return ResolutionRefused(
            "no_dependencies", f"{item.key} depends on no item, so nothing is named as "
                               "building what it frames; link the items that do first")
    open_deps = [d for d in deps if not _delivered(d)]
    if open_deps:
        return ResolutionRefused(
            "dependency_not_done",
            f"{item.key} frames work not yet delivered: "
            f"{', '.join(_wait_label(d) + ' is ' + d.status for d in open_deps)}")
    return None


def framing_ready_ids(db: Session, items: list[Item], ctx) -> set[str]:
    """Apply the framing close's checks to a sweep (GRPH-3530). Only the close needs
    content refusals first. A sweep can rule out ordinary work before reading bodies."""
    candidates = [it for it in items if it.prd_id and (it.prd_section or "").strip()
                  and it.status in ("backlog", "next") and not it.claimed_by
                  and ctx.deps.get(it.id)]
    if not candidates:
        return set()

    # The open-only context deliberately omits finished local dependencies. Read only
    # the fields delivered uses, including the resolution of a duplicate or framing close.
    missing = {dep_id for it in candidates for dep_id in ctx.deps[it.id]
               if ctx.item(dep_id) is None}
    finished = {}
    if missing:
        stmt = select(Item).options(load_only(Item.status, Item.resolution)).where(
            Item.id.in_(missing))
        finished = {dep.id: dep for dep in db.scalars(stmt)}
    survivors = []
    for it in candidates:
        deps = [dep for dep_id in ctx.deps[it.id]
                if (dep := ctx.item(dep_id) or finished.get(dep_id)) is not None]
        if deps and _framing_dependency_refusal(it, deps) is None:
            survivors.append(it)
    if not survivors:
        return set()

    # As in LedgerSession.get(Prd, id), a shared id is ambiguous even if one row is local.
    prds: dict[str, Prd | None] = {}
    prd_ids = {it.prd_id for it in survivors}
    for prd in db.scalars(select(Prd).options(load_only(Prd.body)).where(Prd.id.in_(prd_ids))):
        prds[prd.id] = None if prd.id in prds else prd
    load_whole(db, survivors)
    return {it.id for it in survivors if _framing_content_refusal(it, prds.get(it.prd_id)) is None}


def _close_framing(db: Session, item: Item, *, reason: str, actor: str, defer) -> Item | None:
    """Close a framing item once the work it frames is done (GRPH-2433).

    Decompose filed a clause-less section (a `## Decisions` naming the sections that build
    it) as its own item. No acceptance maps to it, so sign-off refuses it, and an approved
    PRD cannot gain clauses: owner-close, a person's act, was the only exit. This is a
    planner's narrower one, open only when every condition holds — each refusal names the
    one that failed:

    - its PRD section exists and no acceptance clause maps to it (`clause_mapped`);
    - it carries no code: no PR, branch, head commit, or commit an attempt recorded
      (`has_code`);
    - it depends on at least one item, and every one is delivered (`dependency_not_done`).

    The resolution names the covering items and the closer, and is never a sign-off or an
    owner-close receipt. Unlike a duplicate, the item counts as `delivered`
    (`Item.delivered`): its section was built by the items it names.
    """
    refusal = framing_refusal(db, item)
    if refusal is not None:
        raise refusal
    section = (item.prd_section or "").strip()
    dep_ids = list(dict.fromkeys(db.scalars(select(Link.b).where(
        Link.type == "dependency", Link.a == item.id)).all()))
    deps = [d for d in (db.get(Item, i) for i in dep_ids) if d is not None]
    covering = sorted((d.key for d in deps), key=lambda k: (len(k), k))
    resolution = {
        "kind": "framing",
        "of": "",
        "covers": covering,
        "reason": (reason or "").strip()
        or f"framing for {section!r}; its work was delivered by {', '.join(covering)}",
        "by": actor,
        "at": utcnow().isoformat(),
    }
    out = _close_resolved(db, item, resolution, defer)
    if out is not None:
        out.evidence = append_evidence(out.evidence, [{
            "kind": "note",
            "detail": f"framing close by {actor}: no acceptance clause maps to {section!r}; "
                      f"covered by {', '.join(covering)}",
        }])
        db.commit()
        db.refresh(out)
    return out


def _close_resolved(db: Session, item: Item, resolution: dict, defer) -> Item | None:
    out = update_item(db, item.id, defer=defer, status="done", resolution=resolution)
    if out is None:
        return None
    from app.services import delegation as delegation_svc
    from app.services import fleet as fleet_svc
    fleet_svc.release_reservations(db, item_id=out.id)
    out.claimed_by = None
    out.claimed_at = None
    out.review_claimed_by = None
    out.review_claimed_at = None
    out.review_takes = 0
    delegation_svc.on_outcome(db, out, "released")
    db.commit()
    db.refresh(out)
    return out


OWNER_CLOSE_KINDS = ("merged", "verified")
OWNER_CLOSE_NOTE_MAX = 200


def is_owner_close_merge(attestation: dict) -> bool:
    """An `owner.close` attestation that carries a passed `on_base` predicate (GRPH-1908).

    A Verified close writes `walk_verified` instead, and says nothing about the base.
    """
    return attestation.get("adapter") == OWNER_CLOSE_ADAPTER and any(
        isinstance(q, dict) and q.get("name") == "on_base" and q.get("passed") is True
        for q in attestation.get("predicates") or [])


def _refuse_unless_merge_is_unrecorded(item: Item, verified: bool) -> None:
    """A `done` item takes an owner close only to record a merge nothing recorded (GRPH-2574).

    `sign_off` writes `done` while the pull request is open. A PR the Merger never lands
    (merged by hand, or in a project that does not run it) would otherwise have no way to
    get an `on_base` receipt, and every blocker naming the item would wait forever.
    """
    from app.services import fleet as fleet_svc
    if not item.delivered:
        raise ValueError(f"{item.key} is already done")
    if fleet_svc.merge_landed(item):
        raise ValueError(f"{item.key} is already done and its merge is recorded")
    if not fleet_svc.pr_recorded(item):
        raise ValueError(
            f"{item.key} is already done and records no pull request, so nothing is "
            "waiting on a merge")
    if verified:
        raise ValueError(
            f"{item.key} is already done; only a merged close can record that its pull "
            "request landed")


def owner_close(db: Session, item_id: str, *, closer: dict, commit: str,
                pr_url: str | None = None, defer=None, kind: str | None = None,
                note: str | None = None, url: str | None = None) -> Item | None:
    """Close an item whose work is on the base, as a signed-in project owner (GRPH-1030).

    Not `fleet.sign_off`. Completes through `update_item` so the completion gate is the
    one writer of `done` that is not the reviewer path. The receipt's adapter is
    `owner.close`, `reviewed_by` is not stamped, and harness review verdicts are not
    recorded — this is not a model sign-off.

    `closer` is `{id, handle, name}` of the JWT user, passed in rather than looked up:
    services stay principal-free. Authority (project owner, not an agent key) is the
    REST boundary.

    `kind` is `merged` (default) or `verified`. Verified records that the owner checked the
    work somewhere other than the base: it needs a one-line `note` naming where, takes an
    optional `url` (a walk log or artifact, never a PR url), and writes `walk_verified`
    in place of `on_base`.

    A `done` item is refused, with one exception (GRPH-2574): a merged close on an item
    that was signed off while its pull request was open and has no merge receipt. That
    records `on_base` on the done item and changes nothing else. It is how a PR merged
    by hand releases the dependents `fleet.work_on_base` is holding.
    """
    kind = (kind or "merged").strip().lower()
    if kind not in OWNER_CLOSE_KINDS:
        raise ValueError(f"kind must be one of {', '.join(OWNER_CLOSE_KINDS)}, not {kind!r}")
    verified = kind == "verified"
    note_text = (note or "").strip()
    if verified:
        if not note_text:
            raise ValueError("note is required for a verified close: one line naming where "
                             "the check happened")
        if "\n" in note_text or "\r" in note_text:
            raise ValueError("note must be a single line")
        if len(note_text) > OWNER_CLOSE_NOTE_MAX:
            raise ValueError(f"note is {len(note_text)} characters; the limit is "
                             f"{OWNER_CLOSE_NOTE_MAX}")
    item = get_item(db, item_id)
    if item is None:
        return None
    recording = item.status == "done"
    if recording:
        _refuse_unless_merge_is_unrecorded(item, verified)
    sha = (commit or "").strip().lower()
    if not _COMMIT.fullmatch(sha):
        raise ValueError(
            "commit must be 7–40 hex characters — the revision "
            + ("that was checked" if verified else "that landed on the base")
            + ", not a branch name (owner close needs the merge commit)"
        )
    if verified:
        url = (url or "").strip()
    else:
        url = (pr_url or "").strip()
        if url and not is_pr_url(url):
            raise ValueError(f"{url!r} is not a pull/merge request URL")
    cut = cut_from_commits(item.evidence)
    if any(same_commit(sha, base) for base in cut):
        raise ValueError(
            f"{item.key}: commit {sha[:12]} is the commit this branch was cut from, so it "
            "carries none of the work — name a later commit"
        )
    handle = str(closer.get("handle") or closer.get("name") or closer.get("id") or "owner")
    uid = str(closer.get("id") or "").strip()
    existing_pr = url or (item.github_url or "").strip() or next(
        (str(e.get("url") or "") for e in (item.evidence or [])
         if isinstance(e, dict) and is_pr_url(e.get("url") or "")),
        "",
    )
    pr_detail = existing_pr or "no PR url recorded"
    if verified:
        first = {"name": "walk_verified", "passed": True,
                 "detail": f"verified by {handle}: {note_text}"}
    elif recording:
        first = {"name": "on_base", "passed": True,
                 "detail": f"owner {handle} recorded the merge at {sha[:12]}; PR {pr_detail}"}
    else:
        first = {"name": "on_base", "passed": True,
                 "detail": f"owner {handle} closed as merged at {sha[:12]}; PR {pr_detail}"}
    who = handle + (f" ({uid})" if uid else "")
    receipt = {
        "kind": "attestation",
        "adapter": OWNER_CLOSE_ADAPTER,
        "commit": sha,
        "predicates": [
            first,
            {"name": "owner_close", "passed": True,
             "detail": (f"merge recorded by {who} on an item that was already done"
                        if recording else f"closed by {who}, not a model sign-off")},
        ],
    }
    incoming: list[dict] = [receipt]
    if url:
        incoming.append({
            "kind": "url", "url": url, "commit": sha,
            "detail": (f"walk log recorded by owner {handle}" if verified
                       else f"merge recorded by owner {handle}"),
        })
    item.evidence = append_evidence(item.evidence, incoming)
    if url and not verified and not (item.github_url or "").strip():
        item.github_url = url
    if recording:
        # The sign-off stands: status, `reviewed_by`, claims and the delegation outcome
        # are not touched. The receipt is what `merge_landed` reads, so a blocker that
        # names this item can clear now.
        db.commit()
        db.refresh(item)
        release_when_named_blockers_done(db, item)
        db.refresh(item)
        return item
    db.flush()
    out = update_item(db, item.id, defer=defer, status="done", closed_by_owner=True)
    if out is None:
        return None
    from app.services import delegation as delegation_svc
    from app.services import fleet as fleet_svc
    fleet_svc.release_reservations(db, item_id=out.id)
    out.claimed_by = None
    out.claimed_at = None
    out.review_claimed_by = None
    out.review_claimed_at = None
    out.review_takes = 0
    # `released`, not `signed_off`: builder/reviewer model metrics key on sign-off.
    # The attempt ended because a human took the item off the board, not because a
    # model reviewed it.
    delegation_svc.on_outcome(db, out, "released")
    db.commit()
    db.refresh(out)
    return out


def _check_fix_transition(db: Session, item: Item, fields: dict) -> None:
    """An update that turns a row INTO a filed fix meets the create rules (GRPH-1683).

    An update that changes neither kind nor scope leaves an old row alone.
    """
    new_kind = fields["kind"] if fields.get("kind") is not None else item.kind
    new_line = (fields["line_id"] or None) if "line_id" in fields else item.line_id
    new_prd = fields["prd_id"] if fields.get("prd_id") is not None else item.prd_id
    if fields.get("severity") is not None:
        _check_severity(fields["severity"], new_kind)
    sets_kind = fields.get("kind") == "fix" and item.kind != "fix"
    sets_line = bool(fields.get("line_id")) and not item.line_id and not item.prd_id
    sets_prd = (bool(fields.get("prd_id")) and new_kind == "fix" and not item.line_id
                and not item.prd_id)
    if not (sets_kind or sets_line or sets_prd):
        return
    section = fields["prd_section"] if fields.get("prd_section") is not None else item.prd_section
    check_line(new_line, new_prd, new_kind)
    check_fix_scope(kind=new_kind, line_id=new_line, prd_id=new_prd, prd_section=section or "")
    desc = fields["description"] if fields.get("description") is not None else item.description
    tps = list(item.touchpoints or []) + list(fields.get("touchpoints") or [])
    check_fix_shape(description=desc, touchpoints=tps)
    if new_prd and not new_line:
        stored = _stored_prd_id(db, new_prd, item.project_id)
        probe = Item(id=item.id, prd_id=stored)
        if not has_blocking_dependency(db, probe):
            raise ValueError(
                f"a blocking fix needs a dependency from an item on its PRD: "
                f"link_items(a=<an item on that PRD>, b={item.key}, type=dependency). {FIX_EXITS}")


def withdraw_filed_item(db: Session, item: Item) -> bool:
    """Take back an item filed through a link, without changing its status.

    The linking project never sets status (GRPH-2578). The tag is what claim
    reads, and the blocker is the sentence a person sees on the item. A second
    call finds the tag and writes nothing: withdrawing twice is the same act.
    Does not record the audit event — the boundary does, on both ledgers.
    """
    if LINK_WITHDRAWN_TAG in (item.tags or []):
        return False
    item.tags = [*(item.tags or []), LINK_WITHDRAWN_TAG]
    if not (item.blocker or "").strip():
        item.blocker = (
            "withdrawn by the linking project before the linked project claimed it"
        )
    item.evidence = append_evidence(item.evidence, [{
        "kind": "note",
        "detail": (
            f"withdrawn through the link from {item.filed_from_project_id} "
            "before the linked project claimed it"
        ),
    }])
    db.commit()
    db.refresh(item)
    return True


def _clear_reach_refused_notice(db: Session, item: Item) -> None:
    """GRPH-2727. An item that is no longer reach-refused releases its PRD's `reach_refused`
    drain notice, so the watcher may start that PRD's drain again. Called when the item's
    acknowledgement is recorded or its description edited. If another item of the PRD is still
    reach-refused, the next drain run re-posts the notice; clearing here only costs that run.
    No PRD, no notice: nothing to do.
    """
    if not item.prd_id:
        return
    from app.services import alerts as alerts_svc

    alerts_svc.clear_reach_refused_notice(db, item.prd_id)


def lock_review_row(db: Session, item: Item) -> None:
    """Refresh after acquiring the same row lock for CI delivery, leasing and sign-off."""
    if item in db.dirty:
        db.flush([item])
    if db.get_bind().dialect.name == "sqlite":
        # SQLite ignores SELECT FOR UPDATE. Take its writer lock before reading the decision.
        db.execute(update(Item).where(Item.id == item.id).values(review_takes=Item.review_takes))
    db.refresh(item, with_for_update=True)


def _bug_inputs(item: Item) -> str:
    """What a review verdict reads off a bug (`harness.on_bug_updated`, GRPH-3575)."""
    return json.dumps([item.status, sorted(map(str, item.touchpoints or [])),
                       sorted(map(str, item.tags or [])), item.resolution,
                       item.title, item.description],
                      sort_keys=True, default=str)


def update_item(db: Session, item_id: str, defer=None, submitted_by: str | None = None,
                *, closed_by_owner: bool = False, actor_role: str | None = None,
                **fields) -> Item | None:
    """Patch fields or advance status.

    `submitted_by` is who is making THIS call — an agent id, or `key:<name>` for a bare
    credential (`fleet.caller_identity`). It is read where an item entering `review` with no
    author gets it as `built_by` (see the stamp below), and as the author of a reach
    acknowledgement recorded with `ack_reach` (GRPH-2727).
    """
    item = db.get(Item, keys.resolve_item(db, item_id) or item_id)
    if item is None:
        return None
    if item.status == "review" and ("evidence" in fields or "head_commit" in fields):
        lock_review_row(db, item)
    if "status" in fields and fields["status"] is not None:
        if fields["status"] not in STATUSES:
            raise ValueError(f"invalid status: {fields['status']}")
    if fields.get("fidelity") is not None and fields["fidelity"] not in FIDELITIES:
        raise ValueError(f"invalid fidelity: {fields['fidelity']}")
    if fields.get("kind") is not None:
        _check_kind(fields["kind"])
    if fields.get("status") == "next" and held_for_kind(item, fields.get("kind")):
        # GRPH-3485. A task that has not started (`backlog`, or `blocked` on the way there)
        # is held to this. One returning from in_progress or review is never refused, and
        # neither is one that was past backlog when the rule shipped (`kind_exempt`).
        raise MissingKind(missing_kind_message())
    if fields.get("effort") is not None:
        effort_update = int(fields["effort"])
        if effort_update < 0:
            raise ValueError(f"negative effort: {effort_update}")
    if fields.get("head_commit") and superseded_head(item, fields["head_commit"]):
        # GRPH-2827. A CI run that started on an older push and finished late names the head
        # it checked out. Writing it would move `head_commit` back, and a NOT YET hold on the
        # newer head would then read as held on the old one.
        fields = {**fields, "head_commit": None}
    prev_status = item.status
    prev_prd_id = item.prd_id
    prev_bug_inputs = _bug_inputs(item)
    # GRPH-2622. Adding or removing the mark is a person's or a planner's act.
    # Raised before any write, so a refused call leaves the row as it was. The
    # progress object is not this check: the merger writes that as a worker.
    if "tags" in fields and fields["tags"] is not None:
        if _tags_carry_backport(item.tags) != _tags_carry_backport(fields["tags"]):
            _refuse_backport_mark(db, submitted_by, actor_role)
    # GRPH-1961. Before anything is written: a refusal here leaves the row as it was.
    fields, cleared_blocker = reconcile_blocker_status(db, item, fields)
    # THE CALL (GRPH-636). Observe answers live on this write, not a helper the
    # handler might forget. Deleting this leaves PATCH 200 and siblings still waiting.
    from app.services import gitops as gitops_svc
    gitops_svc.refuse_observe_progress(db, item, fields)
    gitops_svc.refuse_already_progress(db, item, fields)
    if (fields.get("status") in ("review", "done")
            and fields["status"] != prev_status):
        # P30 D11. Filing a wait is not finishing the work. An unmet `wait:` dependency
        # means a human has not acted; `review`/`done` would read as delivered.
        from app.services.waits import unfinished_wait_deps, wait_tags_on

        waiting_on = unfinished_wait_deps(db, item)
        if waiting_on:
            raise ValueError(
                f"{item.key} is waiting on {', '.join(waiting_on)} — a typed human wait "
                "is not finished work. Leave this item blocked; do not move it to "
                f"{fields['status']}"
            )
        # P75 D7. A decision wait clears only by an answer: `answer_wait` stores it, then
        # calls here. Every other caller, a person moving the card included, is refused.
        from app.services.waits import is_decision_wait
        if (fields["status"] == "done" and item.decision and is_decision_wait(item)
                and not item.decision.get("answer")):
            raise ValueError(
                f"{item.key} is a decision wait with no stored answer. Answer it with the "
                "Answer control (POST /api/items/{id}/answer) or, as an agent, `answer_wait`")
        # The wait ITEM itself going to `done` is the operator clearing it (not refused).
        # A wait item going to `review` is also not the original pretending to be done.
        if fields["status"] == "review" and wait_tags_on(item) and prev_status == "blocked":
            raise ValueError(
                f"{item.key} is a typed human wait. Mark it done when the human has "
                "acted; do not send it to review as if it were built work"
            )
        # GRPH-946: review is a handoff, and a handoff needs somewhere to look. Asked of an
        # agent or credential (`submitted_by` set — the MCP path), not of a person moving a
        # card on the board, whose item may have no branch at all. A typed wait is exempt:
        # it carries no built work, so there is no branch to point at.
        #
        # GRPH-1843: a branch that IS the measured gitops base has no commits for a
        # reviewer to read. Same caller rule as the handoff — an agent, not a person.
        if fields["status"] == "review" and submitted_by and not wait_tags_on(item):
            effective = _effective_review_branch(db, item, submitted_by, fields)
            from app.services import fleet as fleet_svc
            matched = fleet_svc.branch_equals_base(db, item.project_id, effective)
            if matched:
                raise ValueError(
                    f"{item.key} cannot move to review: branch `{effective}` equals its "
                    f"base `{matched}`, so it has no commits for a reviewer to read"
                )
        if (fields["status"] == "review" and submitted_by and not wait_tags_on(item)
                and not _submitter_branch(db, item, submitted_by)
                and not reviewable_handoff(item, fields.get("evidence"))):
            raise ValueError(
                f"{item.key} has no `branch` recorded and no PR url in `evidence`, so a "
                "reviewer has nothing to read. Claim it from a registered agent with a "
                "branch, or attach the PR url as evidence, then move it to review"
            )
    engine_work = None
    if fields.get("status") == "review" and prev_status != "review":
        refuse_review_over_open_fix(db, item)
        # GRPH-2370. The work as the rule reads it: the stored record plus the receipts and
        # head this call brings. One mark for both outcomes — a refusal carries it out on the
        # exception, a pass stores it on the hold it closes — so the same call refused and
        # then let through reads as the same work.
        from app.services import observations as observations_svc
        engine_work = observations_svc.work_mark(
            item, evidence=append_evidence(item.evidence, fields.get("evidence") or []),
            commit=fields.get("head_commit"))
        try:
            require_engine_evidence(db, item, fields.get("evidence"),
                                    head=fields.get("head_commit"))
        except EvidenceRequired as e:
            e.work = engine_work
            raise
    # THE COMPLETION GATE (GRPH-543). Before this, `update_item` validated a status
    # transition for MEMBERSHIP IN A LIST and nothing else, so an agent working without a
    # reviewer reached `done` by writing the string — and the result was indistinguishable
    # from a placeholder move.
    #
    # Placed before anything is assigned, so a refusal leaves the row exactly as it was.
    #
    # PRINCIPAL-FREE, deliberately. This asks what the ITEM carries, never who is calling —
    # which is what lets it live in a service at all, given `authz`'s rule that services stay
    # principal-free so domain logic keeps one owner. Authority over who may ATTACH an
    # attestation is the `gate` scope, enforced at the boundary (GRPH-541). The two halves
    # are what make the guarantee hold: an agent cannot write the proof, and cannot complete
    # without it.
    #
    # Gated on the TRANSITION, not the state. Items that were already `done` predate any
    # attestation and are left alone; re-saving one does not re-ask the question.
    #
    # Evidence arriving in THIS call counts, so an adapter can attest and complete in one
    # write rather than needing two round trips to satisfy a gate it is itself satisfying.
    from app.services.waits import wait_tags_on as _wait_tags_on
    _completing = fields.get("status") == "done" and prev_status != "done"
    # A typed wait is a human act, not a delivery claim (P30 D11). The operator marks
    # it done from Tracker; requiring an attestation would make the wait un-clearable
    # without CI, which is the opposite of "a human emptied it".
    if _completing and _wait_tags_on(item):
        _completing = False
    # GRPH-1671. A duplicate or superseded item delivered nothing, so there is nothing to
    # attest. Only `resolve_item` passes `resolution`, after checking what it points at;
    # neither the MCP `update_item` field list nor the REST PATCH schema carries it.
    if _completing and fields.get("resolution"):
        _completing = False
    if _completing:
        merged_for_gate = append_evidence(item.evidence, fields.get("evidence") or [])
        # THE STALENESS CHECK (GRPH-555). An attestation names the commit it vouches for,
        # and until now nothing read it — so the gate asked "was this ever attested" rather
        # than "is this attested as it stands". Attest at A, push B, and A's receipt still
        # opened the gate. The dangerous case is not a passing run: it is CI FAILING on B,
        # writing no attestation, and leaving A's standing.
        #
        # `head_commit` is what an adapter last observed, written whether its run passed or
        # failed. Comparing against it is what makes a receipt expire.
        #
        # NO HEAD REPORTED falls back to the weaker check, deliberately. Refusing instead
        # would make completion impossible for every install without such an adapter —
        # including the offline one this product promises — and `fleet.sign_off` reports no
        # head either. The guarantee is therefore opt-in, and NOT silently so: an item
        # completed under the weak check is exactly one whose `head_commit` is empty, which
        # is a query rather than a receipt on every row.
        head = (fields.get("head_commit") or item.head_commit or "").strip()
        if not has_valid_attestation(merged_for_gate, commit=head or None):
            failing = [a for a in attestation_receipts(merged_for_gate)
                       if not all(q.get("passed") for q in (a.get("predicates") or []))]
            failed_names = sorted({q["name"] for a in failing
                                   for q in a.get("predicates") or []
                                   if not q.get("passed")})
            # A receipt that PASSED but names another commit is its own case, and saying
            # "nothing has attested it" there would send the author looking for a missing
            # run when what they actually need is to re-run on the head they just pushed.
            stale = [a for a in valid_attestations(merged_for_gate) if head] if head else []
            if stale:
                predicate, detail = "attestation_stale", (
                    f"it is attested at {stale[0]['commit'][:12]} but the head is "
                    f"{head[:12]} — the code moved after it was checked.")
            elif failing:
                predicate, detail = "attestation_failing", (
                    f"its attestation reports {', '.join(failed_names)} as failing.")
            else:
                predicate, detail = "attestation_missing", "nothing has attested it."
            # GRPH-1822. An item with no passing receipt never reaches the cooldown,
            # so the pull loop's reason has to be on THIS refusal. Empty when the
            # loop has not looked: the old sentence stays, and a head nobody asked
            # GitHub about does not grow a reason the box never had.
            if predicate == "attestation_missing":
                from app.services import ci_pull
                clause = ci_pull.refusal_clause(
                    [head] if head else [], db, item=item,
                    evidence=fields.get("evidence") or [])
                if clause:
                    detail = f"{detail} {clause}"
            record_refusal(db, item, predicate=predicate, detail=detail)
            raise MissingAttestation(
                f"{item.key} cannot move to done: {detail} `done` needs an "
                "`attestation` receipt naming the adapter, the commit it binds to, and at "
                "least one predicate that passed — written by a key with the `gate` scope "
                "(CI, or a reviewer via sign_off), not by the agent that built it"
                + (f" — {len(failing)} recorded attestation(s) carry a FAILING predicate: "
                   + "; ".join(f"{a['adapter']} says "
                               + ", ".join(q["name"] for q in a["predicates"]
                                           if not q.get("passed")) + " failed"
                               for a in failing)
                   if failing else "")
            )
        # THE REQUIRED PREDICATES (GRPH-569, PRD-26 §Conformance and adversarial gates).
        # Reached only once a valid attestation exists, so this asks a narrower question than
        # the gate above: not "was this checked" but "was it checked FOR THE THINGS THIS
        # DEPLOYMENT REQUIRES". Empty by default, so an install with only the CI adapter is
        # unaffected — that is the PRD's requirement, not a concession.
        #
        # Deliberately NOT folded into `has_valid_attestation`: a missing required predicate
        # and no attestation at all are different states, and the message an operator needs
        # differs. The one above says "get it attested"; this one names WHICH check has never
        # run, because "attestation_missing" would send them looking for an adapter that is
        # already working.
        refuse_if_predicates_missing(db, item, merged_for_gate, head)
        # THE REVIEW (GRPH-1940). Attested is not reviewed: a planner key with no fleet on it
        # took an item from `review` to `done` with nobody signing it off, while the same call
        # on a fleet key was refused — so whether review was skipped depended on the key, not
        # on a rule the project adopted. `owner_close` passes `closed_by_owner`; a resolution
        # close and `fleet.sign_off` never reach this line.
        if not closed_by_owner:
            refuse_if_unreviewed(db, item, merged_for_gate, head)
        # THE PR COOLDOWN (GRPH-567, PRD-26). Shared with `fleet.sign_off` — that path
        # used to write `done` directly and skip this, which is the reviewer CALL the
        # bounce found. Incoming evidence is read as well as the stored stamp so linking
        # and completing in ONE call is the case this catches.
        carried = refuse_if_pr_cooling_down(db, item, fields.get("evidence") or [],
                                            commit=fields.get("head_commit"))
        if carried:
            item.evidence = append_evidence(item.evidence, carried)
    # Captured BEFORE the status moves. `intent_hold` is about work in flight and goes
    # quiet once an item is done, so asking after the transition always answers None —
    # which silently turned the completion receipt into dead code.
    hold_at_completion = (
        _pending_hold(db, item)
        if fields.get("status") == "done" and prev_status != "done" else None
    )
    _check_fix_transition(db, item, fields)
    if fields.get("line_id") is not None or item.line_id:
        # Checked against the row as it WILL be, so setting line_id on a feature, and
        # setting prd_id or kind on a line item, are refused alike. An empty string clears.
        new_line = fields["line_id"] if "line_id" in fields else item.line_id
        if fields.get("line_id"):
            from app.services import lines as lines_svc
            new_line = lines_svc.resolve_for_item(db, fields["line_id"], item.project_id)
        # GRPH-3359. A chore filed through a link already sits on the line legally, so an
        # update that leaves it there is allowed. Putting a chore onto a line is not.
        stays_linked_chore = bool(
            item.filed_from_project_id and item.kind == "chore"
            and item.line_id and new_line == item.line_id)
        check_line(
            new_line or None,
            fields["prd_id"] if fields.get("prd_id") is not None else item.prd_id,
            fields["kind"] if fields.get("kind") is not None else item.kind,
            allow_chore=stays_linked_chore,
        )
        fields = {**fields, "line_id": new_line or None}
    if fields.get("prd_id") is not None:
        # The ITEM's project, not the caller's: an update must be scoped to where the
        # row actually lives, or a caller whose key defaults elsewhere could re-open
        # the cross-project reference this closes.
        fields = {**fields, "prd_id": _stored_prd_id(db, fields["prd_id"], item.project_id)}
        # Stamped when the link CHANGES, never on an ordinary edit. Re-saving an item
        # already on this PRD must not restamp it, or every touch after approval would
        # look like freshly added scope and the drift number would climb on activity
        # alone — a metric that rises when you work is one people learn to ignore.
        if fields["prd_id"] != item.prd_id:
            item.prd_linked_at = utcnow()
    if fields.get("repo") is not None:
        # GRPH-2690. Blank clears it: the item builds in its project's first repository again.
        item.repo = normalize_item_repo(fields["repo"])
    description_changed = (fields.get("description") is not None
                           and fields["description"] != (item.description or ""))
    for key in ("title", "description", "status", "tags", "effort", "blocker", "pr", "date",
                "head_commit",
                "github_url", "assignee", "prd_id", "prd_section", "fidelity", "kind",
                "severity"):
        if key in fields and fields[key] is not None:
            setattr(item, key, fields[key])
    if description_changed:
        # GRPH-2727. The acknowledgement was a judgement on the text as it stood. Changed
        # text is judged again, so a stale "this is repo work" cannot ride an edit. The
        # PRD notice said the remaining work is reach-refused on the text the drain read.
        # That sentence is stale once any item's text moves, and the watcher starts no
        # drain while it stands — so nothing would re-read the new text. Clearing costs
        # one run: if the new text still trips, that run re-posts the notice.
        if item.reach_ack is not None:
            item.reach_ack = None
        _clear_reach_refused_notice(db, item)
    if fields.get("description") is not None and description_changed:
        from app.services import citations as citations_svc
        # GRPH-3007: the description's citations replace the old ones; never refuses.
        citations_svc.record(db, project_id=item.project_id, source_kind="item",
                             source_id=item.id, body=item.description)
    if "tags" in fields and fields["tags"] is not None:
        # Removing the mark clears the progress. Adding it starts at `marked`
        # and does not knock a later state back to marked when the tag is re-saved.
        if not _tags_carry_backport(item.tags):
            item.backport = None
        elif item.backport is None:
            item.backport = marked_backport_column()
    if "backport" in fields and fields["backport"] is not None:
        # After the tag init, so the merger's object wins over a fresh `marked`.
        item.backport = normalize_backport(fields["backport"])
    if cleared_blocker:
        item.evidence = append_evidence(item.evidence, [{
            "kind": "note",
            "detail": f"blocker cleared on leaving blocked: {cleared_blocker}",
        }])
    if "blocker" in fields:
        # GRPH-1867. Links derived from the old text go when the new text no longer names them.
        drop_stale_blocker_dependencies(db, item)
    if "blocker" in fields and (item.blocker or "").strip():
        # GRPH-1530. The text is not the only record: item ids named in it become
        # dependency links in this same commit, so a later `done` can clear the block.
        record_blocker_dependencies(db, item)
    if "line_id" in fields:
        item.line_id = fields["line_id"]
    # GRPH-1671. Written only with the `done` it justifies (`resolve_item`), and dropped the
    # moment the item leaves `done`: a reopened duplicate is open work again, and must face
    # the completion gate like any other item when it next closes.
    if fields.get("resolution") and item.status == "done":
        item.resolution = fields["resolution"]
    elif item.status != "done" and item.resolution:
        item.resolution = None
    # GRPH-1031. `branch` is identity, not branding: a worker rewriting it under a live
    # reviewer is how GRPH-946's "reviewer has nothing to read" comes back. The CALL
    # gate (planner/supervisor only) lives in `fleet.check_tool_role`; this half is
    # what the field DOES. Empty is not a write — the same rule as touchpoints — so a
    # PATCH that sends `branch=""` cannot clear a pointer a reviewer is holding.
    if "branch" in fields and fields["branch"] is not None:
        incoming = str(fields["branch"]).strip()
        if incoming:
            held = (item.branch or "").strip()
            # GRPH-1395. Read the status the item had BEFORE this call: the loop above has
            # already written `status`, so `update_item(status=review, branch=…)` on an
            # `in_progress` item used to be refused as "in review". And refuse only while a
            # reviewer actually HOLDS it — the reviewer is who the pointer protects. With no
            # live hold there is nobody to bounce and nobody reading, so a planner routing
            # finished work to review must be able to name the branch it lives on.
            if held and incoming != held and prev_status == "review":
                from app.services import fleet as fleet_svc
                reviewer = fleet_svc.review_claim_holder(item)
                if reviewer:
                    raise ValueError(
                        f"{item.key} is `{prev_status}` on `{held}` and reviewer "
                        f"{reviewer} holds it; rewriting the branch would leave the "
                        "reviewer with nothing to read. Bounce it first, or leave the "
                        "pointer alone"
                    )
            item.branch = incoming
    # GRPH-2006. The explicit clear "empty is not a write" leaves no room for: a stale
    # pointer inherited from the filing session's checkout (GBC-299 carried one) makes a
    # ledger-only item read as code on a branch. Planner/supervisor only (the same call
    # gate as `branch`), refused under a live reviewer for the same reason, and noted.
    if fields.get("clear_branch"):
        if str(fields.get("branch") or "").strip():
            raise ValueError("pass either branch or clear_branch, not both")
        held = (item.branch or "").strip()
        if held:
            from app.services import fleet as fleet_svc
            reviewer = fleet_svc.review_claim_holder(item) if prev_status == "review" else None
            if reviewer:
                raise ValueError(
                    f"{item.key} is `{prev_status}` on `{held}` and reviewer {reviewer} "
                    "holds it; clearing the branch would leave the reviewer with nothing "
                    "to read. Bounce it first, or leave the pointer alone")
            item.branch = ""
            item.evidence = append_evidence(item.evidence, [{
                "kind": "note",
                "detail": f"branch cleared (was {held})"
                          + (f" by {submitted_by}" if submitted_by else ""),
            }])
    # THE AUTHORSHIP STAMP (GRPH-848). `built_by` was written in one place — the claim — so
    # an item built inline and sent to review here carried no author at all, and
    # `independent(reviewer, None)` read that as "human-authored": measured on 2026-09-10,
    # 17 of the last 20 signed-off items had an empty `built_by` and a receipt claiming a
    # comparison that was never made. "Human-authored" and "an agent that never claimed"
    # were one value; they are not one case, because the second is the builder's own
    # credential unless something says otherwise.
    #
    # On the TRANSITION into review, never on a re-save: stamping a row that is already in
    # review would attribute somebody else's old work to whoever touched it next. And
    # NEVER over an existing author — a bounce-and-resubmit, or a supervisor moving its
    # child's item, keeps the real one. Rows that predate this stay empty on purpose
    # (backfill is out of scope); the sign-off receipt says "author unrecorded" for them.
    if (fields.get("status") == "review" and prev_status != "review"
            and not item.built_by and submitted_by):
        item.built_by = submitted_by
    if fields.get("status") == "review" and prev_status != "review" and item.built_by:
        from app.services import fleet as fleet_svc
        fleet_svc.record_item_author_keys(db, item)
    # The branch, derived the way `claim_item` derives it (GRPH-752): an item built inline
    # and sent to review by an agent that registered a branch lands on THAT branch. Never
    # over an existing one, for the same reason `claim_item` never clears it (GRPH-946).
    if fields.get("status") == "review" and prev_status != "review" and submitted_by:
        derived = _submitter_branch(db, item, submitted_by)
        if derived:
            item.branch = derived
    pending_lesson_applies: list[str] = []
    # Rows `return_on_green` moved besides this one. Filled only when evidence arrived.
    # Their telemetry runs after the commit, with this item's own review transition.
    returned_on_green: list = []
    if fields.get("touchpoints") is not None:
        # Unions. See `union_touchpoints` — a write here must never remove a declared or
        # earlier-measured path, because the next partition reads this list as the item's
        # actual areas (P30 D10). Empty is not a write: `[]` would otherwise replace
        # predicted/declared paths and read as "no collision".
        incoming_tps = fields["touchpoints"]
        if incoming_tps:
            from app.services.contributions import UPDATE_PROBLEM_TAG

            # A builder adding a declaration to a maintenance ticket must also
            # preserve its existing literal Git filenames, including a single space.
            item.touchpoints = union_touchpoints(
                item.touchpoints, incoming_tps, literal=UPDATE_PROBLEM_TAG in (item.tags or []))
            from app.services import areas as areas_svc
            areas_svc.refresh_item(db, item)  # GRPH-3486: never over a chosen area
    if fields.get("area") is not None:
        # GRPH-3486. A person's or planner's choice; "" clears. Later touchpoints keep it.
        from app.services import areas as areas_svc
        areas_svc.choose(db, item, fields["area"])
    if fields.get("touchpoints_remove"):
        # GRPH-1398. The one explicit way off the list; see `remove_touchpoints`.
        fields["removed_touchpoints"] = remove_touchpoints(
            db, item, fields["touchpoints_remove"], by=submitted_by,
            planner=bool(fields.get("remove_as_planner")))
        from app.services import areas as areas_svc
        areas_svc.refresh_item(db, item)
    bounced_on_red_hold = False
    if fields.get("evidence") is not None:
        from app.services import fleet as fleet_svc
        # GRPH-2025: the head a NOT YET hold parks this row on, read before the new receipts
        # land (one naming an unseen commit would otherwise read as a new revision).
        held_head = fleet_svc.held_for_ci(item)
        # Appends. See `append_evidence` — a write here must never remove a receipt somebody
        # else left, because `sign_off` gates on the stored ones (GRPH-494).
        old_len = len(item.evidence or [])
        item.evidence = append_evidence(item.evidence, fields["evidence"])
        from app.services import delegation as delegation_svc
        delegation_svc.on_red_hold(db, item, fields["evidence"])  # GRPH-3210
        # Stamped from the INCOMING rows, not the merged record, so the clock starts when the
        # link actually arrived (GRPH-567). First link wins — see `pr_linked_at`.
        item.pr_linked_at = pr_linked_at(fields["evidence"], item.pr_linked_at)
        pending_lesson_applies = _prepare_lesson_evidence(db, item, old_len)
        gitops_svc.apply_observe_answer(db, item)
        gitops_svc.apply_already_evidence(item)
        # `merge.reopen_on_red` (GRPH-1272): a red suite at the signed-off head sends the
        # item back to its builder on this same write. `reopened` below sees it leave `done`.
        # `return_on_green` is the other direction: a passing suite returns rows the fleet
        # bounced with `gbfleet CI red:`. Same new receipts, still uncommitted.
        arrived = (item.evidence or [])[old_len:]
        fleet_svc.reopen_on_red(db, item, arrived)
        returned_on_green = fleet_svc.return_on_green(db, item, arrived)
        # GRPH-2025: a red suite on the head that hold waited on is CI's answer — bounce it.
        bounced_on_red_hold = fleet_svc.bounce_on_red_hold(
            db, item, arrived, held_head=held_head)
    if fields.get("status") == "blocked" and prev_status != "blocked":
        # PRD-35 D9 / GRPH-3288. Close the attempt after applying this update's
        # receipts and blocker links. The session disables autoflush, so the
        # classifier's query needs pending link additions and removals flushed.
        from app.services import delegation as delegation_svc

        blocker_text = item.blocker or ""
        # GRPH-2824: a push hold is the drain's token, not the build. No outcome is written.
        if not delegation_svc.push_hold_block(blocker_text):
            # GRPH-2778: a stale base keeps the tier.
            outcome = (delegation_svc.STALE_BASE_OUTCOME
                       if delegation_svc.stale_base_block(blocker_text) else "blocked")
            if outcome == "blocked" and "blocker" in fields:
                db.flush()
            delegation_svc.on_outcome(db, item, outcome)
    if fields.get("ack_section_drift"):
        # "I have read what changed in the PRD and this item is right as it stands"
        # (GRPH-360). A FLAG, not a value: the caller cannot supply the hash, so it can only
        # ever acknowledge the text that is there right now — an agent cannot pre-acknowledge
        # an edit it has not seen, and a later edit produces a new hash and flags again.
        from app.services import prds as prd_svc

        prd = db.get(Prd, item.prd_id) if item.prd_id else None
        has_section = prd is not None and bool(item.prd_section)
        has_contract = bool(item.contract_at_start)
        if not has_section and not has_contract:
            raise ValueError("ack_section_drift needs an item linked to a PRD section")
        if has_section:
            item.prd_section_ack = prd_svc.item_fingerprint(prd.body or "", item)
        if has_contract:
            # The same flag acknowledges the contract the item started against.
            # A later version is a new hash and flags again. Nothing is closed.
            from app.services import project_links as project_links_svc
            project_links_svc.acknowledge_contracts(db, item)
    if fields.get("ack_reach") is not None:
        # GRPH-2727. A planner's recorded judgement that this item's prose reads like
        # deployment work but the work is confined to the worktree. Attributed and kept on
        # the item, so every later delegation honours it without re-asking — the drain need
        # not type `acknowledge_reach` each cycle. The role gate (planner only) lives at the
        # MCP boundary, as `resolution`'s does; the service stays principal-free.
        reason = str(fields["ack_reach"]).strip()
        if reason:
            item.reach_ack = {"by": submitted_by or "", "reason": reason,
                              "at": utcnow().isoformat()}
            _clear_reach_refused_notice(db, item)
    if item.status != prev_status:
        # GRPH-2427: the link checks again whenever either end moves.
        flag_dependency_deadlocks(db, item)
    db.commit()
    db.refresh(item)

    # GRPH-1530. A blocker set onto items that are already done does not wait for
    # the next drain pass. Open dependencies leave it exactly as written.
    if "blocker" in fields and (item.blocker or "").strip():
        clear_satisfied_blocker(db, item)

    if pending_lesson_applies:
        _record_applied_lessons(db, item, pending_lesson_applies)

    # Reopening counts as a touchpoint change: a done item holds no `code` links (GRPH-1068),
    # so leaving `done` is when it regains them, to whatever open work it now overlaps.
    reopened = prev_status == "done" and item.status != "done"
    from app.services import observations as observations_svc
    if reopened:
        observations_svc.on_reopen(db, item)
    if item.status == "review" and prev_status != "review":
        # GRPH-2370: the mark is the work as the rule read it on the way in (`engine_work`),
        # receipts of this call included: the builder's own evidence is part of the work the
        # rule passed. An item that reached review without asking for it in this call was
        # not read by the rule here, and is marked as it stands.
        observations_svc.on_rules_passed(db, item, (ENGINE_EVIDENCE_RULE,),
                                         work=engine_work or observations_svc.work_mark(item))
    for sib in returned_on_green:
        # This item is covered by the transition above. A sibling mutated in the same
        # session never entered `update_item`, so its hold closes here.
        if sib.id != item.id and sib.status == "review":
            observations_svc.on_rules_passed(db, sib, (ENGINE_EVIDENCE_RULE,),
                                             work=observations_svc.work_mark(sib))
    if fields.get("evidence"):
        observations_svc.on_evidence(db, item)
    if bounced_on_red_hold:
        observations_svc.on_bounce(db, item)
    if (("touchpoints" in fields and fields["touchpoints"] is not None) or reopened
            or fields.get("removed_touchpoints")) and item.touchpoints:
        from app.services.clustering import sync_code_links
        sync_code_links(db, item)

    # Work can reach `in_progress` without ever taking a lease — a human moving a card, an
    # agent that edits rather than claims. Stamping here too is what keeps the hold from
    # covering only the subset of work that happens to use the claim path.
    if item.status == "in_progress" and prev_status != "in_progress":
        stamp_baseline_at_start(db, item)

    if prev_prd_id and ((item.status == "done" and prev_status != "done")
                        or item.prd_id != prev_prd_id):
        # GRPH-1972. The item left its PRD's open build set: a stall nobody is left to
        # post about clears once that PRD has no open build item.
        from app.services.alerts import clear_settled_stall
        clear_settled_stall(db, prev_prd_id)
        # GRPH-2727. The reach_refused notice said "only reach-refused work remains", and
        # the watcher starts no drain while it stands. An item leaving the open build set
        # can make that false with no drain left to re-post it, so clear it here; the next
        # run re-establishes the truth (and re-posts if another item is still refused).
        from app.services import alerts as alerts_svc
        if alerts_svc.clear_reach_refused_notice(db, prev_prd_id):
            db.commit()

    if item.status == "done" and prev_status != "done":
        from app.services.waits import (
            release_waiters, release_when_blocking_fix_done, wait_tags_on,
        )

        if wait_tags_on(item):
            # The wait is the human act. Clearing it unblocks the original unless
            # another unmet dep remains. Does not rewrite `in_progress`.
            release_waiters(db, item)
        # GRPH-1772. `sign_off` writes `done` itself and calls this same helper.
        release_when_blocking_fix_done(db, item)
        # GRPH-1530. A blocker that names this item, and nothing still open, clears.
        release_when_named_blockers_done(db, item)
        # A stored `code` link to finished work is noise every read pays for (GRPH-1068);
        # `related_items` still finds it by live overlap.
        # Committed even when nothing matched: the DELETE alone opens a write transaction, and
        # left open it locks SQLite against the enrichment session below.
        from app.services.clustering import prune_code_links
        prune_code_links(db, item)
        db.commit()
        _record_superseded_intent(db, item, hold_at_completion)
        # The two MODEL calls, moved off the response path (GRPH-399). Measured on the live
        # instance: a trivial prompt to its 24B chat model takes 20s, each call is bounded by
        # `llm_timeout_seconds = 90`, and completion ran both — so `update_item` could block
        # for ~180s against a presence TTL of 150s. A fleet agent is single-threaded, so
        # completing an item could push it past its own TTL and take it offline, releasing the
        # rest of its work. Completing is the call every agent makes at the end of every item.
        #
        # `defer` defaults to INLINE, which is today's behaviour, so every existing caller and
        # test keeps its ordering. The web callers pass a scheduler; under Starlette a
        # background task still runs before the test client returns, so the tests that drive
        # this through the status transition stay deterministic — and they must, because
        # catching a caller that quietly skips extraction is the reason they exist.
        run = defer or (lambda fn: fn())
        run(lambda: enrich_completed_item(item.id))
    elif item.status == "done" and fields.get("evidence"):
        # GRPH-2574. sign_off already wrote `done` while the PR was open, so the
        # transition above does not run again when the Merger records the landing,
        # or when an owner-close `on_base` attestation arrives on a done item.
        release_when_named_blockers_done(db, item)
    # GRPH-3268. The server checks whether a spec version goes live when an item's status
    # changes, here; no drain or scheduled job polls for it.
    if item.status != prev_status:
        from app.services import documents as documents_svc
        documents_svc.on_item_status(db, item, prev_status)
    # GRPH-3575. A note or a CI receipt changes nothing a verdict reads. A change of work
    # classification calls the harness from `prds.classify_work`.
    if _bug_inputs(item) != prev_bug_inputs and any(
            isinstance(t, str) and t.strip().lower() == "bug" for t in (item.tags or [])):
        from app.services import harness as harness_svc
        harness_svc.on_bug_updated(db, item)
        db.commit()
    if any(k in fields for k in ("title", "description")):
        # GRPH-3669: new text may name the other project of a link.
        from app.services import negotiations
        negotiations.recheck_project(db, item.project_id)
    return item


def enrich_completed_item(item_id: str) -> None:
    """The judge and the lesson extractor, on their own session (GRPH-399).

    Opens its own because it can outlive the request that scheduled it — the caller's session
    is closed by then, and reusing it is a use-after-free that only shows up under load.

    Neither result is needed by whoever completed the item: the judge writes a classification
    and the extractor writes candidate shards for human review. Both were already exception-
    isolated so a failure could not break the completion; this is about the DELAY, which was
    never isolated at all.
    """
    from app.db import SessionLocal

    s = SessionLocal()
    try:
        item = s.get(Item, item_id)
        if item is None:
            return
        _classify_against_goal(s, item)
        _auto_extract_lessons(s, item)
    finally:
        s.close()


def _classify_against_goal(db: Session, item: Item) -> None:
    """Fire the platform judge on completion (GRPH-249).

    Here rather than at link time on purpose: at link time an item is an intention with
    nothing delivered to judge, and a judgement of an intention is a judgement of a
    sentence somebody typed. At completion it has evidence, touchpoints, and work behind
    it.

    Never allowed to break the completion. A judge that errors, times out, or is not
    configured must not stop an agent marking work done — the classification is a read on
    the work, not a gate on it, and making delivery depend on a model being reachable is
    how a feature gets routed around.
    """
    from app.services import prds as prd_svc  # local: prds imports this module

    try:
        prd_svc.classify_work(db, item)
    except Exception:  # noqa: BLE001
        logger.warning("platform judge: classification failed for %s", item.id, exc_info=True)


def _pending_hold(db: Session, item: Item) -> dict | None:
    from app.services import prds as prd_svc  # local: prds imports this module

    return prd_svc.intent_hold(db, item)


def _record_superseded_intent(db: Session, item: Item, hold: dict | None) -> None:
    """Stamp a completion that happened against intent which has since moved (GRPH-312).

    The hold is delivered on every read, but an agent can complete an item without ever
    looking — and then its work is classified against superseded intent and the resulting
    drift is blamed on delivery rather than on the invalidation nobody saw. Recording the
    mismatch at the moment of completion makes it attributable afterwards, which is the
    part that survives the agent walking away.

    `hold` is passed in because it has to be read before the status moves: the hold is
    about work in flight and goes quiet on `done`, so computing it here would always find
    nothing.

    Written as `evidence`, not a new column: this is a receipt about the work, which is
    exactly what that field already holds, and it travels wherever the item's evidence
    travels.
    """
    if hold is None:
        return
    item.evidence = append_evidence(item.evidence, [{
        "kind": "note",
        "detail": (f"Completed against superseded intent: work started under "
                   f"{hold['started_against']}, the governing baseline is now "
                   f"{hold['baseline_version']}. Classify against the baseline in force "
                   f"when this was built, not the current one."),
    }])
    db.commit()


def _auto_extract_lessons(db: Session, item: Item) -> None:
    """On completion, distill lessons into memory shards (respects project.auto_extract).

    **Delegates to `insights.extract_lessons` rather than reimplementing it (GRPH-358).**
    There were two extraction paths — the explicit MCP tool and this one — and they drifted:
    GRPH-358 taught the tool to read an item's OUTCOME before its description, and this path,
    which is the one that actually fires on completion and the one that produced the wrong
    lesson in the first place, kept distilling the raw description. Worse, the fix's test
    called the tool directly, so it passed while this stayed broken.

    One implementation, so the next change to what a lesson is made of cannot miss a caller.
    Imported inside the function because `insights` imports this module.
    """
    from app.models import Project
    from app.services import insights as insights_svc
    from app.services import memory as memory_svc

    project = db.get(Project, item.project_id)
    if project is not None and not project.auto_extract:
        return
    # Skip if we've already extracted for this item.
    existing = [s for s in memory_svc.list_shards(db, project_id=item.project_id)
                if s.source == f"lesson from {item.id}"]
    if existing:
        return
    try:
        insights_svc.extract_lessons(db, item.id)
    except Exception:  # noqa: BLE001 — extraction must never block a status change
        return


def reorder_items(db: Session, ordered_ids: list[str]) -> list[Item]:
    """Persist a new drag order. `ordered_ids` is the full desired top→bottom order."""
    for idx, iid in enumerate(ordered_ids):
        item = db.get(Item, keys.resolve_item(db, iid) or iid)
        if item is not None:
            item.sort_order = idx
    db.commit()
    return list_items(db)


#: GRPH-3228. "This row's evidence holds the gbfleet Merger's receipt": the SQL twin of the
#: first half of `fleet.merge_landed`, so asking it does not carry the evidence out of the
#: database. It may only err towards NOT recorded: a row it misses is one the merger reads and
#: settles itself, and a row it wrongly claims is work that never lands.
_RECORDED_SQLITE = """EXISTS (
    SELECT 1 FROM json_each(
        CASE WHEN json_valid(items.evidence) THEN items.evidence ELSE '[]' END) AS e
    WHERE CASE WHEN e.type = 'object' THEN
        json_extract(e.value, '$.kind') = 'url'
        AND substr(json_extract(e.value, '$.detail'), 1, length(:prefix)) = :prefix
        AND trim(coalesce(json_extract(e.value, '$.commit'), '')) <> ''
    ELSE 0 END)"""
#: Matched on each entry's text and not with `->>`: Postgres refuses to decode a string that
#: holds a NUL or half a surrogate pair, evidence can hold either, and one such row would fail
#: every look. A quote inside a string is stored escaped, so `"detail": "…` is only ever a key
#: and its value, never prose quoting one.
_RECORDED_POSTGRES = """EXISTS (
    SELECT 1 FROM json_array_elements(
        CASE WHEN json_typeof(items.evidence) = 'array' THEN items.evidence
             ELSE CAST('[]' AS json) END) AS e(value)
    WHERE strpos(CAST(e.value AS text), :kind) > 0
      AND strpos(CAST(e.value AS text), :detail) > 0
      AND CAST(e.value AS text) ~ :commit)"""


def _merge_recorded_clause(db: Session):
    from app.services import fleet as fleet_svc  # local: fleet imports this module

    prefix = fleet_svc.MERGE_RECEIPT_PREFIX
    if db.get_bind().dialect.name == "sqlite":
        return sql_text(_RECORDED_SQLITE).bindparams(prefix=prefix)
    return sql_text(_RECORDED_POSTGRES).bindparams(
        kind='"kind": "url"', detail=f'"detail": "{prefix}', commit='"commit": "[0-9A-Za-z]')


def _backport_outstanding(tags, backport) -> bool:
    """Marked for `stable` and not recorded there: the merger still has a cherry-pick to open.
    The same rule as gbfleet's `propose.backport_outstanding`."""
    column = backport if isinstance(backport, dict) else {}
    return (_tags_carry_backport(tags) or bool(column)) and column.get("state") != "on_stable"


def search_items(
    db: Session,
    query: str = "",
    status: str | None = None,
    limit: int | None = 25,
    project_id: str | None = None,
    tags: list[str] | None = None,
    prd_id: str | None = None,
    line_id: str | None = None,
    scopes_union: tuple[list[str], list[str]] | None = None,
    statuses: tuple[str, ...] | None = None,
    light: bool = False,
    branch: str | None = None,
    merge_unrecorded: bool = False,
) -> list[Item]:
    # `merge_unrecorded` keeps the rows a merger still has work on: no merge receipt yet, or a
    # backport not on `stable` (GRPH-3228). `branch` is an exact match on the item's branch.
    #
    # `light` leaves out the bodies the match does not read; the caller hands the rows it will
    # render to `load_whole` (GRPH-2972). Evidence is never matched on and is most of a row.
    #
    # `limit=None` is the whole match set. `changed_since` needs that: a cap that still
    # reports the page as complete hides every later edit (GRPH-3509).
    #
    # Status/project/PRD/line are simple column filters (SQL); the free-text query and
    # tag matching run in Python so `query` can match a tag too and stay dialect-agnostic
    # (tags is a JSON column). `prd_id` and `line_id` are stored ids (the handler resolved
    # the caller's key). Filtering them in Python would still load every item in the
    # project, which is the idle-drain scan GRPH-1645 removes.
    #
    # `scopes_union` is a drain record's scopes: `(prd stored ids, line stored ids)`,
    # OR'd. An empty pair matches nothing — not the project (GRPH-2614). An item cannot
    # carry both columns, so the OR is the record, not a contradiction.
    stmt = select(Item)
    if project_id:
        stmt = stmt.where(Item.project_id == project_id)
    if statuses:
        stmt = stmt.where(Item.status.in_(tuple(statuses)))
    elif status:
        stmt = stmt.where(Item.status == status)
    if scopes_union is not None:
        prds, lines = scopes_union
        clauses = []
        if prds:
            clauses.append(Item.prd_id.in_(list(prds)))
        if lines:
            clauses.append(Item.line_id.in_(list(lines)))
        if not clauses:
            return []
        stmt = stmt.where(or_(*clauses))
    elif line_id:
        stmt = stmt.where(Item.line_id == line_id)
    elif prd_id:
        stmt = stmt.where(Item.prd_id == prd_id)
    if branch:
        stmt = stmt.where(Item.branch == branch)
    if merge_unrecorded:
        recorded = db.execute(stmt.with_only_columns(Item.id, Item.tags, Item.backport)
                              .where(_merge_recorded_clause(db)))
        settled = [iid for iid, item_tags, backport in recorded
                   if not _backport_outstanding(item_tags, backport)]
        stmt = stmt.where(Item.id.not_in(settled))
    q = query.lower().strip()
    if light:
        stmt = stmt.options(defer(Item.evidence), defer(Item.bounce_reason),
                            *([] if q else [defer(Item.description)]))
    rows = list(db.scalars(stmt.order_by(Item.sort_order.asc())).all())

    want_tags = {t.lower() for t in (tags or [])}

    def matches(it: Item) -> bool:
        item_tags = {t.lower() for t in (it.tags or [])}
        if want_tags and not (want_tags & item_tags):
            return False
        # `blocker` is searched too (GRPH-806). It was the one field carrying text somebody
        # WROTE and could not then find: a wave that cannot be scoped is bounded by parking
        # items, parking writes a sentence into `blocker`, and querying that exact sentence
        # returned nothing. Ten items said "PARKED by planner" and `search_items` found none
        # of them, so only their author could tell a scoping park from a real blocker.
        #
        # Less acute since `--prd` (GRPH-797) made parking stop being the only lever, and
        # still wrong: a field the product writes prose into and cannot search is a field
        # whose contents exist only for whoever typed them.
        #
        # A question's `decision.subject` is searched too (GRPH-3113): graphban-answer looks
        # for an open or answered question on the same subject before it asks a person, and a
        # subject the title does not repeat was otherwise unfindable.
        decision = it.decision if isinstance(it.decision, dict) else {}
        subject = str(decision.get("subject") or "").lower()
        if q and not any(q in hay for hay in (
            it.title.lower(), (it.description or "").lower(), (it.blocker or "").lower(),
            subject,
        )) and not any(q in t for t in item_tags):
            return False
        return True

    matched = [it for it in rows if matches(it)]
    return matched if limit is None else matched[:limit]


#: How long a `changed_since` marker is honoured (GRPH-3509). An older one gets the whole scope.
MARKER_TTL_S = 3600

#: The most a marker may inflate to; a larger one is not one of ours.
_MARKER_MAX_BYTES = 4_000_000


def items_by_key(db: Session, project_id: str, wanted: list[str]) -> list[Item]:
    """This project's items among the rendered keys `wanted`, in one statement. A key that
    names nothing here, or an item of another project, is left out."""
    names = set(wanted)
    numbers = [p[2] for p in (tagging.parse(k) for k in names) if p and p[1] == "item"]
    if not numbers:
        return []
    rows = db.scalars(select(Item).where(
        Item.project_id == project_id, Item.number.in_(numbers)).order_by(Item.number))
    return [it for it in rows if it.key in names]


def _read_marker(marker: str) -> dict | None:
    try:
        inflater = zlib.decompressobj()
        raw = inflater.decompress(base64.urlsafe_b64decode(marker.encode()), _MARKER_MAX_BYTES)
        if inflater.unconsumed_tail or not inflater.eof:
            return None
        got = json.loads(raw)
    except (ValueError, zlib.error):
        return None
    if not isinstance(got, dict) or not isinstance(got.get("v"), dict) \
            or not isinstance(got.get("t"), int) or not isinstance(got.get("q"), str):
        return None
    return got


def changes_since(db: Session, items: list[Item], readable: list[str] | None, marker: str,
                  question: str) -> dict:
    """What of `items`, the whole answer to `question`, a caller holding `marker` has not
    seen (GRPH-3509).

    The marker is the caller's own last answer: each row's key and `item_versions` version.
    Nothing is stored here, so it works on any server process and across a restart. A change
    that writes nothing to the item (a lapsed lease, a linked item's status) moves the version,
    which is why this compares versions and not `updated_at`.

    A marker that cannot be read, is older than `MARKER_TTL_S`, or was made for another
    question is not used: every item is `changed` and `reset` says why. So an empty
    `changed` means nothing changed."""
    asked = hashlib.blake2b(question.encode(), digest_size=8).hexdigest()
    now = int(time.time())
    held = _read_marker(marker) if marker else None
    reset = None
    if not marker:
        reset = "first"
    elif held is None:
        reset = "unknown"
    elif held["q"] != asked:
        reset = "scope"
    elif now - held["t"] > MARKER_TTL_S:
        reset = "expired"
    before: dict = {} if reset else held["v"]
    versions = item_versions(db, items, readable)
    current = {it.key: versions[it.id] for it in items}
    changed = [it for it in items if before.get(it.key) != current[it.key]]
    payload = json.dumps({"q": asked, "t": now, "v": current}, separators=(",", ":"))
    return {
        "changed": changed,
        "versions": current,
        "removed": [k for k in before if k not in current],
        # Drag order moves no version, so it is compared by itself.
        "order": list(current) if reset or list(current) != list(before) else None,
        "marker": base64.urlsafe_b64encode(zlib.compress(payload.encode())).decode(),
        "reset": reset,
    }


def get_backlog(db: Session, limit: int = 20, project_id: str | None = None) -> list[Item]:
    stmt = select(Item).where(Item.status.in_(["backlog", "next"]))
    if project_id:
        stmt = stmt.where(Item.project_id == project_id)
    stmt = stmt.order_by(Item.sort_order.asc()).limit(limit)
    return list(db.scalars(stmt).all())


def bounce_fields(item) -> dict:
    """What a bounce left on this item, for whoever reads it next (GRPH-378/379).

    Two facts, with different lifetimes and different readers. `bounced_by` (GRPH-3544) lasts
    with the reason:

    `bounce_reason` lasts. It is what the AUTHOR must act on, and they read it after they have
    reclaimed the item — by which point the pin may well have lapsed — so tying it to the
    reservation would delete it just before it is needed.

    `reserved_for` / `reserved_until` last only as long as the pin, because they are a claim
    about right now: who may take this item, and when everyone else may. A stale reservation
    shown to a worker is worse than none, since it argues against a claim the server would
    actually allow.

    Both ABSENT rather than null when they do not apply, matching `intent_hold` — an
    unbounced item should not carry three empty fields suggesting a bounce that never was.
    """
    out: dict = {}
    if item.bounce_reason:
        out["bounce_reason"] = item.bounce_reason
    # GRPH-2369. Absent, not null, when the reviewer recorded no kind: no class is guessed.
    kind = getattr(item, "bounce_kind", None)
    if kind:
        from app.services.rules import bounce_risk_class
        out["bounce_kind"] = kind
        out["bounce_risk"] = bounce_risk_class(kind)
    # GRPH-3544. Lasts like the reason: it survives the author's re-claim.
    if getattr(item, "bounced_by", None):
        out["bounced_by"] = dict(item.bounced_by)
    from app.services import fleet as fleet_svc
    holder = fleet_svc.bounce_pin_holder(item)
    if holder:
        out["reserved_for"] = holder
        out["reserved_until"] = item.bounce_pinned_until.isoformat()
    return out


def reserved_elsewhere(db: Session, agent_id: str, project_id: str | None = None,
                       lease_seconds: int = DEFAULT_LEASE_SECONDS) -> list[dict]:
    """Ready items this agent was refused because they are pinned to somebody else.

    Without this an empty `claim_next` is byte-identical whether the backlog is empty or every
    ready item is reserved — so a worker that should idle two minutes and retry concludes the
    project is finished and stops asking. Absence read as clean, in the one response an idle
    agent makes its next decision from.

    The `holder != agent_id` guard is correctness by construction rather than a case that
    arises: a ready item pinned to the caller is one the caller simply claims, so the branch
    cannot run. Sabotaging it leaves the suite green — recorded here so the next reader does
    not go looking for the test that covers it.
    """
    from app.services import fleet as fleet_svc

    out = []
    for cand in _ready_candidates(db, project_id, lease_seconds):
        holder = fleet_svc.bounce_pin_holder(cand)
        if holder and holder != agent_id:
            out.append({"id": cand.key, "reserved_for": holder,
                        "reserved_until": cand.bounce_pinned_until.isoformat()})
    return out


def below_needs_tier(db: Session, agent_id: str, project_id: str | None = None,
                     lease_seconds: int = DEFAULT_LEASE_SECONDS) -> list[dict]:
    """Ready items this agent was skipped past because its declared tier is too low.

    The same job as `reserved_elsewhere` (GRPH-1647). An empty `claim_next` is otherwise
    byte-identical whether the board is empty or every ready item needs a higher tier, so
    a cheap worker concludes the project is finished and the frontier item is never seated.
    An agent that declared no tier is absent from this list: it is not below anything, and
    listing it would be the silent refusal the mismatch rule forbids.
    """
    from app.services import fleet as fleet_svc

    declared = fleet_svc.agent_declared_tier(db, agent_id)
    if declared is None:
        return []
    scope = seat_scope(db, agent_id)
    seated = held_by_a_seat(db, agent_id)
    out = []
    for cand in _ready_candidates(db, project_id, lease_seconds):
        # The same filters as `claim_next`, in the same order. An item the sweep skipped
        # for scope, deploy, a pin or headroom was not skipped for tier, and naming it
        # here would point the caller at the wrong fact.
        if not in_scope(cand, scope):
            continue
        if (cand.reach or "repo") == "deploy" and seated:
            continue
        if pinned_elsewhere(cand, agent_id):
            continue
        if routing_svc.held_back(db, cand, agent_id):
            continue
        needs = fleet_svc.bounce_needs_tier(cand)
        if fleet_svc.tier_is_below(declared, needs):
            out.append({"id": cand.key, "needs_tier": needs, "declared_tier": declared})
    return out


def _found_during_for(item: Item) -> str | None:
    from sqlalchemy.orm import object_session
    db = object_session(item)
    return found_during_of(db, item) if db is not None else None


def item_dict(item: Item) -> dict:
    """The fields every item read shares — the ONE renderer (GRPH-821).

    `get_backlog`, `search_items`, the claim and review replies and `get_item_details` all
    start here, so a field added for one read is on every read. `id`/`prd_id` render from the
    project's CURRENT tag; the stored id is frozen and internal, and an agent that quotes a
    rendered key back is resolved by services/keys (PRD-13). Emitting the stored id would leak a
    retired tag straight into agent memory, where it would outlive the rename by months.
    """
    out = {
        "id": item.key,
        "project_id": item.project_id,
        "title": item.title,
        "status": item.status,
        # GRPH-3565, P170. Whether the target repository has it; a second fact beside
        # `status`, never a status. Always present: "not_sent" is the honest default.
        "contribution_state": item.contribution_state or "not_sent",
        "tags": item.tags,
        # Present only when this item is a backport (GRPH-2622). Null is "not a
        # backport", and that must not ride along as on_stable.
        **({"backport": item.backport_public} if item.backport_public else {}),
        "touchpoints": item.touchpoints or [],
        "effort": item.effort,
        "assignee": item.assignee,
        "claimed_by": item.claimed_by,
        # GRPH-850: unix timestamp so `choose_resume` can tell a live lease from a stale
        # one. Empty string when nobody holds. Reply-only, like `review_claimed_by` —
        # do not add it to `_ITEM_SCHEMA`; that copies onto every item tool and blows the
        # MCP token ceiling (PR #774: 82 tokens, 80 over CEILING).
        "claimed_at": int(item.claimed_at.timestamp()) if item.claimed_at else "",
        # The reviewer's hold, distinct from the lease above (GRPH-429: a different column,
        # deliberately). `claimed_by` stays the BUILDER's through `review`, so a supervisor
        # that read it as "somebody is reviewing this" never spawned a reviewer for any real
        # review row — found on the PRD-39 acceptance walk. Reply-only: the outputSchema is
        # manifest, and the footprint has seventeen tokens of headroom.
        "review_claimed_by": item.review_claimed_by,
        "prd_id": item.prd_key,
        # GRPH-1681. Reply-only; null for an item that is not on the maintenance line.
        "line_id": item.line_key,
        # GRPH-1683. Reply-only and omitted when empty.
        **({"severity": item.severity} if item.severity else {}),
        # GRPH-1695. A fix's provenance; null is "not recorded". Reply-only.
        **({"found_during": _found_during_for(item)} if item.kind == "fix" else {}),
        "prd_section": item.prd_section,
        # GRPH-3486. Reply-only; omitted when the item has no area.
        **({"area": item.area} if item.area else {}),
        "fidelity": item.fidelity,
        # GRPH-1358. Always present: "" is the honest "not recorded", which a release must be
        # able to tell apart from a field that was never sent. Reply-only, like `claimed_at`.
        "kind": item.kind or "",
        "evidence": item.evidence or [],
        # Authorship, distinct from the lease above (GRPH-379). It is the input the review
        # independence rule is decided on, and it was readable nowhere — so an agent could not
        # tell whose work it was about to review, nor explain a refusal it received.
        "built_by": item.built_by,
        "reviewed_by": item.reviewed_by,
    }
    from app.services.fleet import item_authors as _item_authors
    if _item_authors(item):
        from app.services.fleet import (
            AUTHOR_KEY_NOT_RECORDED, author_key_kept, author_key_unrecorded)
        missing = author_key_unrecorded(item)
        out["author_keys"] = {
            author: ((item.author_keys or {}).get(author)
                     if author_key_kept(item, author) else None)
            for author in _item_authors(item)
        }
        if missing:
            out["author_key"] = AUTHOR_KEY_NOT_RECORDED
    holder = item.holder
    if holder:
        # GRPH-2942. The holder's vendor and model, so a row can draw the holder's face.
        # Present only while somebody holds it, like `branch`. Reply-only.
        out["holder"] = holder
    if (item.branch or "").strip():
        # PRESENT ONLY WHEN SET (GRPH-1031), the same rule bounce_reason follows: an
        # empty branch on every row would spend the list payload saying "nobody has
        # claimed this" a thousand times, and a supervisor resuming after a bounce
        # needs the value that IS there, not a field that is always present and
        # usually blank.
        out["branch"] = item.branch
    if item.review_claimed_by:
        # The column stays set after the holder dies (GRPH-1254). Printing it as the holder
        # is how a planner, reading `get_item_details`, concluded a lapsed claim would never
        # lapse (GRPH-1290). The field a reader sees is `review_claim_holder`: a live holder,
        # or nobody. A lapsed hold carries `review_claim_lapse` and does not name a holder.
        # Reply-only, like the column itself.
        from app.services.fleet import review_hold_read
        hold = review_hold_read(item)
        out["review_claimed_by"] = hold["holder"]
        if hold["lapse"]:
            out["review_claim_lapse"] = hold["lapse"]
    if item.status == "review":
        # GRPH-1830. Present only when set: the row waits on a person, and a supervisor must
        # start no reviewer for it. Reply-only, like `review_claim_lapse`.
        from app.services.fleet import review_needs_person, review_wait
        why = review_needs_person(item)
        if why:
            out["review_needs_person"] = why
        waiting = review_wait(item, public=True)
        if waiting:
            out["review_wait"] = waiting
        # GRPH-3411. `claim_review` withholds the row `publish_pending` until its supervisor
        # reports the push, so a watcher that starts a reviewer for it spends a seat that
        # comes back empty. Present only when true. Reply-only.
        from sqlalchemy.orm import object_session as _session_of
        _db = _session_of(item)
        if _db is not None:
            from app.services import harness as harness_svc
            if harness_svc.publish_pending(_db, item):
                out["review_publish_pending"] = True
        # GRPH-2955. When this stay in review began, a unix timestamp like `claimed_at`,
        # from the stage record. `claimed_at` is not that time: a heartbeat moves it and
        # handing the build lease back empties it. Present only when the record has it; a
        # row without the key has an UNKNOWN age, not a young one. Reply-only.
        from sqlalchemy.orm import object_session
        db = object_session(item)
        since = flow_stages_svc.review_since(db, item) if db is not None else None
        if since is not None:
            out["review_since"] = int(since.timestamp())
    if item.decision:
        # The agent's question and options, and the answer once given (GRPH-1137). Present
        # only on a decision wait; `notify` bookkeeping stays server-side. Reply-only.
        from app.services.waits import decision_read
        out["decision"] = decision_read(item)
    if item.resolution:
        # Closed as a duplicate or superseded (GRPH-1671): `{kind, of, reason, by, at}`.
        # Present only when set, like `decision`, so a done item that delivered work and one
        # that delivered nothing never read alike. Reply-only.
        out["resolution"] = dict(item.resolution)
    qs = item.question_state
    if qs:
        # Present only when set (GRPH-P75 D1), like `branch`: one function, every surface.
        out["question_state"] = qs
    if item.done_at is not None:
        # When it last reached `done` (GRPH-1134), a unix timestamp like `claimed_at`. Shown
        # only when set, like `branch`: every open row would otherwise carry an empty field.
        # Reply-only, for the same token-ceiling reason as `claimed_at`.
        out["done_at"] = int(item.done_at.timestamp())
    if item.reviewed_by_capabilities:
        # The reviewer's tier, vendor and model (GRPH-945), so a cheap-on-cheap sign-off reads
        # differently from a frontier or human one. Present only once somebody signed it off,
        # the same rule `reach` follows: nothing to say on an unreviewed row.
        out["reviewer"] = item.reviewed_by_capabilities
    if (item.reach or "repo") != "repo":
        # PRESENT ONLY WHEN IT IS NOT THE DEFAULT (GRPH-832), the same rule the rebaseline
        # notice below follows: on the overwhelming majority of items this costs nothing, and
        # on the ones where a reader's next move changes it is impossible to miss. Emitting
        # `"reach": "repo"` on every row would spend the manifest's remaining headroom saying
        # "ordinary" a thousand times.
        out["reach"] = item.reach
    if item.reach_ack:
        # GRPH-2727. The planner's recorded reach acknowledgement, `{by, reason, at}`. Present
        # only when set, like `reach`: an unacknowledged item says nothing. Reply-only.
        out["reach_ack"] = dict(item.reach_ack)
    if item.repo:
        # GRPH-2690. Present only when set, like `reach`: NULL builds in the project's
        # first repository, and saying so on every row would spend the manifest headroom.
        out["repo"] = item.repo
    out.update(bounce_fields(item))
    # In-flight invalidation (GRPH-242/312). Present only when this item's PRD rebaselined
    # after work on it started — so it costs nothing on the overwhelming majority of reads
    # and is impossible to miss on the ones that matter. Delivered here rather than on the
    # claim path because an agent can complete an item without ever claiming it, and that
    # was the hole: its work then gets classified against intent it never saw move.
    from sqlalchemy.orm import object_session

    from app.services import prds as prd_svc  # local: prds imports this module

    # Same degradation as `models._key_of`: a detached object has no session to ask, and
    # serialization must not raise over a field that is absent on nearly every row.
    session = object_session(item)
    hold = prd_svc.intent_hold(session, item) if session is not None else None
    if hold:
        out["intent_hold"] = hold
    # Present only when the item was filed through a project link (GRPH-2577).
    # An ordinary item omits it: null on every row would read as "we looked".
    filed = item.filed_from
    if filed is not None:
        out["filed_from"] = filed
    return out


#: What a link endpoint renders as for a viewer who cannot read its project (GRPH-1063). Not
#: the key: a key names the project and proves the item exists. Not dropped either — a hidden
#: blocker that vanished from the read would make its dependent look unblocked.
HIDDEN_REF = "(an item in a project you cannot see)"


def render_ref(db: Session, stored_id: str, readable: list[str] | None = None) -> str:
    """Render a link endpoint, which may be an item OR a request (`links.a`/`b` are untyped
    strings), under the project's current tag. Falls back to the stored id so a dangling edge
    still serializes.

    `readable` is the viewer's project scope. Given, an endpoint in a project outside it renders
    as `HIDDEN_REF` — links may cross projects (GRPH-1063), reads may not. None means the
    caller already decided the viewer may see everything."""
    for kind in ("item", "request"):
        row = db.get(keys.MODELS[kind], stored_id)
        if row is not None:
            if readable is not None and row.project_id not in readable:
                from app.services import links as links_svc
                if kind == "item" and links_svc.prd_link_visible(db, row, readable):
                    return row.key  # GRPH-1993: an accepted PRD link grants id/title/status
                return HIDDEN_REF
            return row.key
    return stored_id


# Shard statuses an item read and a brief leave out: memory a person or migration took out of
# retrieval (GRPH-1234).
HIDDEN_SHARD_STATUSES = ("retired", "rejected")


def _far_meta(ends, link, self_id: str) -> dict:
    """Title, status and project of a far endpoint that an accepted PRD link made visible
    (GRPH-1993). Metadata only — nothing from the body, evidence or comments."""
    far = ends.far(link.b if link.a == self_id else link.a)
    if far is None:
        return {}
    return {"far": {"id": far.key, "title": far.title, "status": far.status,
                    "project": far.project_id}}


#: Columns an item read never returns, so a write to one is not a change of the item: the
#: drag order, and the stamp every write moves whether or not it changed anything.
_UNVERSIONED_COLUMNS = frozenset({"sort_order", "updated_at"})
#: Ids bound per statement. Postgres takes 65,535 parameters and one query here binds the list
#: twice.
_VERSION_CHUNK = 5000


def _canonical(value):
    """A value `json` cannot write. A stored time is an instant whichever way it was loaded:
    SQLite hands back a naive datetime for the aware one that was written."""
    if hasattr(value, "timestamp"):
        return _aware(value).timestamp()
    return str(value)


@functools.lru_cache(maxsize=None)
def _column_keys(model, skip: frozenset[str]) -> tuple[str, ...]:
    return tuple(attr.key for attr in sa_inspect(model).column_attrs if attr.key not in skip)


def _columns(row, skip: frozenset[str] = frozenset()) -> list:
    return [getattr(row, key) for key in _column_keys(type(row), skip)]


def _far_ends(db: Session, items: list[Item], ids: set[str]) -> dict[str, Item]:
    """The items among `ids`, taking the ones in `items` as they are (GRPH-2972).

    The rest are read without their bodies. `_versions_of` reads one body of a far end, the
    evidence of another project's item (has its work landed), so those are filled together."""
    held = {i.id: i for i in items if i.id in ids}
    missing = list(ids - held.keys())
    for start in range(0, len(missing), _VERSION_CHUNK):
        for far in db.scalars(select(Item).options(
                selectinload(Item.project), defer(Item.evidence), defer(Item.description),
                defer(Item.bounce_reason),
        ).where(Item.id.in_(missing[start:start + _VERSION_CHUNK]))):
            held[far.id] = far
    projects = {i.project_id for i in items}
    load_whole(db, [far for far in held.values()
                    if len(projects) > 1 or far.project_id not in projects])
    return held


def item_versions(db: Session, items: list[Item],
                  readable: list[str] | None = None, *, loaded: dict | None = None
                  ) -> dict[str, str]:
    """An opaque `version` per stored item id, equal only while `get_item_details` would say
    the same things about the item (GRPH-2795).

    A supervisor holding the last `get_item_details` answer compares its version with the one
    on a list row and skips the read when they match, so the failure that matters is a version
    that stays put across a change. It is therefore a hash of what the read is built from, not
    a counter: items are written from a dozen services, and a writer that forgot to bump would
    be a change nobody sees. Nothing is stored and nothing has to remember.

    Covered: every column but the drag order; the parts of the read that move with no write to
    the item (a lapsed lease, review hold or bounce pin, a rebaselined PRD, a moved contract);
    every link with its far end's title and status; linked memory, requests and the latest
    version of each reference document.

    NOT covered: the `brief`, any of it. Most of it is about the project or the caller rather
    than the item — `tier` when a decider suggests it (basis `decider`, `holdout`, or `none`
    when the decider did not answer: its configuration and whether it was reachable are not
    the item's), `lane` and `checklist` where the project's path classes decide them,
    `measured_for_lane`, `mix`, `spend.period_*`, `policy`, `profile`, `guidance`, and the rule
    modes (`test_scope`, `found_bug`, and the `text` that states them). Any attempt in the
    project moves some of those, and a version that followed them would send every supervisor
    back to re-reading every item. The rest is the item's own delegations and attempts, which
    only the brief reports: following them moved the version under a read that had not
    changed, and cost two statements on every page and every read. So equal versions vouch
    for the read WITHOUT its brief (`include_brief: false`), exactly. A caller choosing on the
    brief reads it: gbfleet never reuses a read that carries one (`item_cache.ItemCache.holds`).

    `readable` is the viewer's scope, as for `render_ref`: a far item it hides goes in as the
    placeholder, without its key or title. Compare versions read with one credential only.

    A constant number of statements per page plus one per DISTINCT PRD, contract or
    cross-project link on it — never one per row.

    `loaded` is for the read of ONE item that has these rows in hand already (`links`, `ends`,
    `shards`, `requests`, `documents`, as `get_item_details` reads them): they are hashed as
    given and not read a second time, so the version and the reply are made of the same rows
    and the version adds no statement to that read (GRPH-2796 bounds it).
    """
    if loaded is not None and len(items) != 1:
        raise ValueError("`loaded` is one item's rows")
    out: dict[str, str] = {}
    for start in range(0, len(items), _VERSION_CHUNK):
        out.update(_versions_of(db, items[start:start + _VERSION_CHUNK], readable, loaded))
    return out


def _versions_of(db: Session, items: list[Item], readable: list[str] | None,
                 loaded: dict | None = None) -> dict[str, str]:
    from app.models import Document, MemoryShard, Request
    from app.services import documents as documents_svc
    from app.services import fleet as fleet_svc
    from app.services import links as links_svc
    from app.services import prds as prd_svc
    from app.services import prioritization as prio_svc
    from app.services import project_links as project_links_svc
    from app.services import waits as waits_svc

    ids = {i.id for i in items}
    if not ids:
        return {}
    parts: dict[str, list] = {i: [] for i in ids}

    loaded = loaded or {}
    links = loaded["links"] if "links" in loaded else list(db.scalars(
        select(Link).where(or_(Link.a.in_(ids), Link.b.in_(ids))).order_by(Link.id)))
    # Every endpoint in one read with its project, as `get_item_details` renders them
    # (GRPH-2796): a lookup per far item would make the cost follow the links.
    if "ends" in loaded:
        ends = loaded["ends"]
    else:
        end_ids = {end for link in links for end in (link.a, link.b)}
        ends = links_svc.Endpoints(db, end_ids, readable, items=_far_ends(db, items, end_ids))
    reaches: dict[str, list[str]] = {}

    def far_state(mine: Item, link: Link) -> list:
        far_id = link.b if link.a == mine.id else link.a
        far = ends.items.get(far_id)
        if far is None:  # a request, or a dangling edge
            return [ends.ref(far_id)]
        if far.project_id == mine.project_id:
            return [far.key, far.title, far.status, far.decision, far.tags]
        # Another project's item: what the viewer may see of it, and whether it still blocks
        # here (which for a linked project waits on the merge, not on `done`).
        if mine.project_id not in reaches:
            reaches[mine.project_id] = project_links_svc.reaches(db, mine.project_id)
        return [ends.ref(far_id), _far_meta(ends, link, mine.id),
                far.status, far.decision, far.tags, prio_svc.work_landed(far),
                far.project_id in reaches[mine.project_id]]

    known = {i.id: i for i in items}
    for link in links:
        for end in {link.a, link.b} & ids:
            parts[end].append(["link", _columns(link), far_state(known[end], link)])
    shards = sorted(loaded["shards"], key=lambda sh: sh.id) if "shards" in loaded else db.execute(
        select(MemoryShard.item_id, MemoryShard.id, MemoryShard.text, MemoryShard.source)
        .where(MemoryShard.item_id.in_(ids),
               MemoryShard.status.notin_(HIDDEN_SHARD_STATUSES)).order_by(MemoryShard.id))
    for shard in shards:
        parts[shard.item_id].append(["shard", shard.id, shard.text, shard.source])
    requests = sorted(loaded["requests"], key=lambda r: r.id) if "requests" in loaded else \
        db.scalars(select(Request).where(Request.linked_to.in_(ids)).order_by(Request.id))
    for req in requests:
        parts[req.linked_to].append(["request", req.key, req.title, req.type])
    # The latest version of each title, which is what `documents.references_for` reports.
    if "documents" in loaded:
        documents = {(items[0].id, doc["id"]): doc for doc in loaded["documents"]}
    else:
        latest: dict[tuple, dict] = {}
        for doc in db.execute(
                select(Document.item_id, Document.id, Document.project_id, Document.title,
                       Document.version)
                .where(Document.kind == documents_svc.REFERENCE, Document.item_id.in_(ids))
                .order_by(Document.version)):
            latest[(doc.item_id, doc.project_id, doc.title)] = {
                "id": doc.id, "title": doc.title, "version": doc.version}
        documents = {(key[0], doc["id"]): doc for key, doc in latest.items()}
    for (owner, _), doc in sorted(documents.items()):
        parts[owner].append(["document", doc["id"], doc["title"], doc["version"]])

    baselines: dict[tuple, str | None] = {}
    contracts: dict[tuple, dict] = {}
    questions = waits_svc.question_states(db, items)
    out: dict[str, str] = {}
    for item in items:
        state = [item.project.tag, _columns(item, _UNVERSIONED_COLUMNS), parts[item.id],
                 claimable(item), questions.get(item.id), bounce_fields(item)]
        if item.review_claimed_by:
            hold = fleet_svc.review_hold_read(item)
            state.append(["review", hold["holder"], hold["lapse"]])
        if item.status != "done":
            if item.prd_id and item.baseline_at_claim:
                # The baseline `intent_hold` compares against: the item's own PRD's, not the
                # newest of whichever project shares that stored id (GRPH-2830).
                spec = (item.project_id, item.prd_id)
                if spec not in baselines:
                    prd = prd_svc._item_prd(db, item)
                    base = (prd_svc.baseline_of(db, prd.id, project_id=prd.project_id)
                            if prd is not None else None)
                    baselines[spec] = base.version if base is not None else None
                state.append(["baseline", baselines[spec]])
            if item.contract_at_start:
                state.append(["contracts", project_links_svc.contract_holds(db, item)])
        if item.filed_from_project_id:
            pair = (item.filed_from_project_id, item.project_id)
            if pair not in contracts:
                contracts[pair] = project_links_svc.contract_for_filed_item(db, item)
            state.append(["contract", contracts[pair]])
        text = json.dumps(state, default=_canonical, separators=(",", ":"))
        out[item.id] = hashlib.blake2b(text.encode(), digest_size=12).hexdigest()
    return out


def get_item_details(db: Session, item_id: str, readable: list[str] | None = None) -> dict | None:
    from app.models import Link, MemoryShard, Request

    item = db.get(Item, keys.resolve_item(db, item_id) or item_id)
    if item is None:
        return None
    # Query by the RESOLVED id, never the caller's string. `item_id` may be any form
    # that resolves — a key rendered under the project's current tag, a retired tag, or
    # a pre-tag legacy id — while these columns hold the frozen stored id. Using the
    # caller's string made linked memory and requests silently vanish the moment a
    # project was retagged and an agent looked the item up by its new key (PRD-13).
    # A retired or rejected shard is out of memory; it must not ride the item read either
    # (GRPH-1234: retired pr_cooldown refusals kept showing up as linked memory).
    shards = db.scalars(select(MemoryShard).where(
        MemoryShard.item_id == item.id,
        MemoryShard.status.notin_(HIDDEN_SHARD_STATUSES))).all()
    reqs = db.scalars(select(Request).where(Request.linked_to == item.id)).all()
    links = db.scalars(select(Link).where(or_(Link.a == item.id, Link.b == item.id))
                       .order_by(Link.id)).all()
    # Read together, not one `render_ref` per endpoint: 50 links cost 100 lookups (GRPH-2796).
    # Before `item_dict`, and held: a blocked item's `question_state` gets its dependencies by
    # id, and finds them in the identity map only while something here references them.
    from app.services import links as links_svc
    ends = links_svc.Endpoints(db, {end for link in links for end in (link.a, link.b)}, readable)
    from app.services import documents as documents_svc

    references = documents_svc.references_for(db, item_id=item.id)
    # From the rows this reply is built from, and BEFORE everything read below (GRPH-2795). A
    # write that commits in between then leaves newer content under an older version, which
    # costs one extra read; the other order would file old content under the new version, and
    # a caller would keep it.
    version = item_versions(db, [item], readable, loaded={
        "links": links, "ends": ends, "shards": shards, "requests": reqs,
        "documents": references})[item.id]
    # Built ON the shared renderer, not beside it. This read used to build its own dict, which
    # is how the intent hold, the bounce (GRPH-378/379), the branch (GRPH-752) and then the
    # project, touchpoints and PRD link (GRPH-821) each went missing from the read that calls
    # itself the full record. `test_item_details_full_record` asserts the superset now, so the
    # next field added to `item_dict` cannot skip this read again.
    out = item_dict(item)
    out.update({
        "version": version,
        "reference_documents": references,
        "description": item.description,
        "blocker": item.blocker,
        "pr": item.pr,
        # PRD-17 D3's handoff: WHERE the work landed. "" means nobody has claimed it yet, which
        # is different from the concept not existing.
        "branch": item.branch or "",
        # Every edge touching this item, both directions, endpoints rendered. The tool promises
        # "dependencies"; `brief.blocked_by` is one direction of one type, unfinished only.
        # A far endpoint the viewer cannot read stays in the list as `HIDDEN_REF` (GRPH-1063).
        "links": [{"type": link.type, "a": ends.ref(link.a), "b": ends.ref(link.b),
                   "reason": link.reason or "",
                   **_far_meta(ends, link, item.id)} for link in links],
        "linked_shards": [{"id": sh.id, "text": sh.text, "source": sh.source} for sh in shards],
        "linked_requests": [{"id": r.key, "title": r.title, "type": r.type} for r in reqs],
    })
    from app.services import pieces as pieces_svc
    pieces = pieces_svc.for_item(db, item)
    if pieces is not None:
        # GRPH-2840. Only on a block: its child items, each done, running or waiting.
        out["pieces"] = pieces
    from app.services import citations as citations_svc
    # GRPH-3008: what cites this item, from the stored table; null while it is not built.
    out.update(citations_svc.cited_by_item(db, item))
    # GRPH-3263: a builder handed an item from the PRD is given the base and the
    # produced version of each spec the PRD changes. Empty: this item has no PRD,
    # or that PRD's approvals changed no spec.
    out["specs"] = documents_svc.changed_specs_for_item(db, item)
    return out


def suggest_next(db: Session, project_id: str | None = None) -> Item | None:
    """The best item to start now: dependency-ready backlog/next, ranked by the composite
    priority score (status, unblocks-many, votes, effort, staleness)."""
    from app.services import prioritization as prio

    ranked = prio.prioritized(db, project_id, statuses=("next", "backlog"), include_blocked=False)
    return ranked[0]["item"] if ranked else None


# ---- Outside items (GRPH-P149 "Outside items and the drains", GRPH-3050) ----
#
# An item `request_review` filed for a pull request built somewhere else. The marker is the
# tag it is filed with, so every row a drain already reads carries it: no read is added to
# tell one apart. No drain builds it, its files hold nobody back, and `gbfleet` never
# pushes to, rebases, marks ready or merges its branch.

#: The tag `outside_review.request_review` files an outside item with.
OUTSIDE_TAG = "outside-review"
#: `resolution.kind` of an outside item whose pull request merged or closed before a
#: verdict: closed, and never counted as signed off. Not settable through `update_item`.
NOT_REVIEWED = "not_reviewed"
#: Send-backs after which a new push no longer returns the item to review by itself.
OUTSIDE_BOUNCE_LIMIT = 3


def is_outside(item) -> bool:
    """Was this item built somewhere else and handed in for review only?"""
    tags = getattr(item, "tags", None) if not isinstance(item, dict) else item.get("tags")
    return OUTSIDE_TAG in (tags or [])


# ---- Assignment / agent claiming (feature A) ----

def _aware(dt):
    """SQLite hands datetimes back naive; treat a naive value as UTC for comparisons."""
    if dt is None:
        return None
    return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)


def _is_claimable(it: Item, cutoff) -> bool:
    """An item is claimable if it isn't blocked and is either fresh unclaimed backlog/next,
    or work with a stale (abandoned) lease."""
    # Status first (GRPH-1032). A planner "Do not launch" blocker is the usual pair, but
    # `status=blocked` with an empty blocker used to fall through to the status-in-list
    # check only on the unclaimed path — name the status so claim_next / claim_cluster /
    # a bound seat cannot launch it even when a supervisor asks.
    if it.status == "blocked":
        return False
    if it.blocker:
        return False
    # GRPH-2578. The linking project took this filing back. The tag is the
    # fact; clearing the blocker sentence must not make the row claimable again.
    if LINK_WITHDRAWN_TAG in (it.tags or []):
        return False
    # GRPH-3050. Built somewhere else: no drain builds it, whatever its status. A bounce
    # sends it to `next` for its requester to fix where it was built, not to a builder.
    if is_outside(it):
        return False
    # GRPH-1650. A decision wait is a question for a person, never build work, whatever
    # status it was filed in: a `backlog` wait was claimable and a drain delegated the QUESTION.
    from app.services.waits import is_decision_wait
    if is_decision_wait(it):
        return False
    # GRPH-3581. Its builder exited before CI answered. The wait outlives the lease.
    if it.status == "in_progress" and ci_wait_open(it):
        return False
    # GRPH-2637. A live claim waiting on CI for its own push is not handed to a second
    # child. The hold ends with the lease: a holder quiet past `cutoff` is gone, and
    # keeping the item unclaimable then is how a head CI never reports stays stuck.
    # The live claim is asked first (GRPH-3206): `awaiting_own_ci` reads the evidence, and a
    # caller that listed the items without it then paid one select per unclaimed row.
    if (it.claimed_by and it.claimed_at is not None
            and _aware(it.claimed_at) >= cutoff and awaiting_own_ci(it)):
        return False
    stale = it.claimed_by is not None and it.claimed_at is not None and _aware(it.claimed_at) < cutoff
    if stale:
        return it.status in ("next", "backlog", "in_progress")
    if it.claimed_by is None:
        # GRPH-1685. A line item with no acceptance clause or no touchpoint is in the line's
        # pool for reporting and out of it for claim. Fresh work only: a stale reclaim above
        # was ready when it was taken.
        if it.line_id and unready_reasons(it):
            return False
        return it.status in ("next", "backlog")
    return False  # someone holds a live lease


def claimable(item: Item, *, lease_seconds: int = DEFAULT_LEASE_SECONDS, now=None) -> bool:
    """Could some agent take this item right now? (GRPH-397)

    Bodies read (GRPH-3206): the evidence of an item with a live claim, and the description
    of an unclaimed line item. `claimable_bodies` names those rows for a light-listed pool.

    Public because the answer must be the SAME everywhere it is asked, and it was not: this
    predicate governed `claim_next`, while `clusters_for_project` decided the divvy's pool with
    its own rule — `status in ("backlog", "next")`. An item whose holder died stays
    `in_progress` (the lease expires lazily; nothing rewrites the row), so it satisfied this
    and failed that, and `claim_cluster` could never offer it again.

    That was survivable while `claim_cluster` was a fleet-worker tool. It stopped being
    survivable when it became what every posture is taught, because then a crashed agent's item
    is offered to nobody at all — the queue silently losing work.
    """
    cutoff = (now or utcnow()) - timedelta(seconds=lease_seconds)
    return _is_claimable(item, cutoff)


def claimable_bodies(item: Item) -> bool:
    """Whether `claimable` may read this item's evidence or description (GRPH-3206)."""
    return bool(item.claimed_by or item.line_id)


def _ready_candidates(db: Session, project_id: str | None, lease_seconds: int) -> list[Item]:
    from app.services import prioritization as prio

    from app.services import projects as projects_svc

    ctx = prio.context(db, project_id)
    cutoff = utcnow() - timedelta(seconds=lease_seconds)
    # GRPH-1955: an unscoped sweep never offers an archived project's items.
    archived = projects_svc.archived_ids(db) if project_id is None else set()
    out = []
    for it in ctx.items:
        if it.project_id in archived or not _is_claimable(it, cutoff):
            continue
        # An unfinished dependency is not claimable on any status this sweep offers,
        # including a stale in_progress reclaim (GRPH-1530). A status write back to
        # `next` used to make the dependent look free while the dependency was still
        # being built. A free-text blocker is already refused by `_is_claimable`.
        if prio.blocked_by(ctx, it):
            continue
        out.append(it)
    framing = framing_ready_ids(db, out, ctx)
    out = [it for it in out if it.id not in framing]
    # An open maintenance ticket for a contribution update holds back every other ticket
    # that would edit its conflicting files (GRPH-3563). Its own ticket stays claimable.
    from app.services import collision as collision_svc
    holds = collision_svc.update_ticket_holds(db, project_id)
    if holds:
        repos = project_repos(db, out)
        out = [
            it for it in out
            if not collision_svc.item_held_by_update_ticket(
                it, holds, repo=item_repo(db, it, repos))
        ]
    out.sort(key=lambda it: (-prio.score(ctx, it), it.sort_order))
    return out


class TierBelowNeeds(Exception):
    """The claimant declared a tier below the one the last bounce named (GRPH-1647).

    Not a subclass of `OutOfScope`. Those loops skip and carry on, which is right for one
    neighbour and wrong for a named claim: `claim_item` has to say `needs_tier`. The sweep
    paths catch this and skip, and an empty reply names the tier. A bare None would read
    as an empty board.
    """

    def __init__(self, item_key: str, needs_tier: str, declared_tier: str):
        self.item_key = item_key
        self.needs_tier = needs_tier
        self.declared_tier = declared_tier
        super().__init__(
            f"{item_key} needs_tier={needs_tier}; declared tier {declared_tier} is below it")


def tier_block(db: Session, item: Item, agent_id: str) -> TierBelowNeeds | None:
    """The refusal when `agent_id`'s declared tier is below this item's, else None.

    An agent that declared no tier is not blocked: that is `undeclared`, and the mismatch
    rule records it as a decision rather than a refusal (PRD-35 D8, GRPH-1647).
    """
    from app.services import fleet as fleet_svc

    declared = fleet_svc.agent_declared_tier(db, agent_id)
    needs = fleet_svc.bounce_needs_tier(item)
    if declared is None or not fleet_svc.tier_is_below(declared, needs):
        return None
    return TierBelowNeeds(item.key, needs, declared)


class ReachesOutsideTheRepo(Exception):
    """A seat asked for an item declared to act on a running system (GRPH-832).

    Separate from `OutOfScope` because the remedies have nothing in common: a scope refusal
    means "ask your wave for work it chose", and this one means "no seat may take this, ever;
    a person does it". Collapsing them would put both behind one message and send half the
    readers to the wrong fix.
    """


class OutOfScope(Exception):
    """This agent's SEAT was minted for one scope and the item is outside it (GRPH-827).

    An exception rather than a `None`, because `claim_item` already returns `None` for "lost
    the race" and the two are opposite instructions: lose a race and the right move is to try
    the next candidate, ask for work outside your scope and there is no next candidate — the
    answer will not change however many you try. That is the flattening this codebase keeps
    finding, so it is not repeated here.
    """


class BoundSeatBusy(OutOfScope):
    """A bound seat asked for a second item while its own is still open (GRPH-948).

    A subclass of `OutOfScope` so every path that already skips an out-of-scope neighbour
    (`next_cluster`, the bound registration) skips this one the same way; the message says
    which remedy applies.
    """


class ReviewOnlySeat(Exception):
    """This agent's SEAT may review work and may never TAKE build work (GRPH-988).

    Deliberately NOT a subclass of `OutOfScope`, and the difference is the whole design.
    Every `except OutOfScope` in this codebase SKIPS the candidate and carries on —
    `next_cluster`'s neighbour loop, the bound seat's registration — which is right for one
    item outside a scope and wrong here: a review-only seat is outside EVERY item's scope, so
    a skip loop would sweep the whole board and hand back an empty batch. That reads as
    "nothing was ready", the reassuring answer, in place of "you may not take any". Inheriting
    the scope hierarchy would make that the behaviour of every path that already handles
    scope, and nothing would fail.
    """


#: One sentence for both claim writes (GRPH-988), for the reason `claim_item`'s docstring
#: gives for there being only two of them: the message a child acts on should not depend on
#: which door it knocked at. It names the remedy the child actually has — `claim_review` —
#: and says that an empty answer there is a normal exit rather than a failure, because a
#: review-only child that reads the refusal as "try something else" has nothing else to try.
REVIEW_ONLY_REFUSAL = (
    "this seat is review-only: it was minted to drain the review queue and may not take build "
    "work. Call claim_review; when that answers claimed=false, exit — an empty review queue "
    "is the normal end of a review-only run, not a failure."
)


def open_bound_item(db: Session, agent_id: str | None) -> str | None:
    """The key of the item this agent's seat is BOUND to, while it is not yet in review or
    done — else None (GRPH-948). An unbound seat, or none, has no bound item."""
    if not agent_id:
        return None
    agent = db.get(Agent, agent_id)
    if agent is None or not agent.enrolment_id:
        return None
    seat = db.get(Enrolment, agent.enrolment_id)
    if seat is None or not seat.item_id:
        return None
    bound = db.get(Item, seat.item_id)
    if bound is None or bound.status in ("review", "done"):
        return None
    return bound.key


def seat_scope(db: Session, agent_id: str | None) -> str:
    """The PRD this agent's seat was minted for, or "" for an unscoped seat (GRPH-827).

    Resolved through the AGENT rather than passed in, because the caller that would pass it is
    the child, and the whole point is that the child does not get a vote. `--prd` on the
    supervisor bounds what is delegated; this bounds what the delegate can then go and take for
    itself, and one wave measured the gap at three delegated items against six self-claimed
    ones outside the scope.

    Unscoped is the honest default and stays the default: a fleet key with no enrolment, a
    human's credential, and every seat minted before this column existed all read "". An
    unscoped seat behaves exactly as it did.

    A key limited to one PRD (GRPH-1973) bounds the same way, and wins over the seat: the key
    is the ceiling, so a seat on it cannot widen what the key may claim.
    """
    if not agent_id:
        return ""
    from app.security import authz

    if key_prd := authz.agent_key_prd(db, agent_id):
        return key_prd
    agent = db.get(Agent, agent_id)
    if agent is None or not agent.enrolment_id:
        return ""
    seat = db.get(Enrolment, agent.enrolment_id)
    if seat is None:
        return ""
    # GRPH-1685. A seat has at most one scope, the PRD or the maintenance line, and this
    # returns whichever is set. Both are frozen ids from different key namespaces, so
    # `in_scope` can match either against an item without a second parameter.
    return seat.prd_id or seat.line_id or ""


def seat_line(db: Session, agent_id: str | None) -> str:
    """The maintenance line this agent's seat is scoped to, or "" (GRPH-1685).

    "" under a PRD-limited key (GRPH-1973): `seat_scope` answers the key's PRD there, and a
    line here would hand `claim_cluster` the line pool instead.
    """
    if not agent_id:
        return ""
    from app.security import authz

    if authz.agent_key_prd(db, agent_id):
        return ""
    agent = db.get(Agent, agent_id)
    if agent is None or not agent.enrolment_id:
        return ""
    seat = db.get(Enrolment, agent.enrolment_id)
    return (seat.line_id or "") if seat is not None else ""


def held_by_a_seat(db: Session, agent_id: str | None) -> bool:
    """Is this agent a SPAWNED CHILD rather than somebody's own session? (GRPH-832)

    Answered by whether it registered on an enrolment. A seat is minted for a child by a
    planner; a person's own agent — the one behind a Claude Code window, registered on a
    plain project key — has none. So this is the same lookup `seat_scope` makes, asking the
    other question that credential answers.

    NOT keyed on role. A worker role is what almost every agent holds, including the human's
    own, and refusing on it would stop a person doing ops work through their own tools —
    which is precisely the thing this is meant to leave possible.
    """
    if not agent_id:
        return False
    agent = db.get(Agent, agent_id)
    return bool(agent is not None and agent.enrolment_id)


class BoundOnlySeat(Exception):
    """This agent's seat was minted for one item and that item has left in_progress (GRPH-1089).

    Deliberately NOT a subclass of `OutOfScope`, for the reason `ReviewOnlySeat` gives. A skip
    loop would sweep the board and hand back an empty batch, and "nothing was ready" is the
    reassuring reading of "you were told to stop". The flag is opt-in: a seat minted without
    it reviews other items after its own, which is what a `gbfleet until` wave relies on.
    """


def _bound_only_item(db: Session, agent_id: str | None) -> tuple[Enrolment | None, Item | None]:
    """The seat and its bound row for an agent on a `bound_only` seat, else (None, None).

    The row may itself be None — a bound item that has been deleted — and the seat is still
    returned so the caller can say which item it was.
    """
    if not agent_id:
        return None, None
    agent = db.get(Agent, agent_id)
    if agent is None or not agent.enrolment_id:
        return None, None
    seat = db.get(Enrolment, agent.enrolment_id)
    if seat is None or not seat.bound_only or not seat.item_id:
        return None, None
    return seat, db.get(Item, seat.item_id)


def reclaimable_bound_item(db: Session, agent_id: str | None, *,
                           lease_seconds: int = DEFAULT_LEASE_SECONDS) -> Item | None:
    """The bound item, when a `bound_only` seat may take it back right now (GRPH-1101).

    A lease lapse requeues the item to `next` with `claimed_by` empty — or leaves it
    `in_progress` under a stale lease until something rewrites it. Either way the seat's
    work is not delivered and nobody live holds it, so the seat may reclaim exactly this
    row. Review and done are delivered; a live lease, a blocker or a bounce pin for somebody
    else make it not this seat's to take.
    """
    _seat, bound = _bound_only_item(db, agent_id)
    if bound is None or bound.status in ("review", "done"):
        return None
    if not claimable(bound, lease_seconds=lease_seconds) or pinned_elsewhere(bound, agent_id):
        return None
    return bound


def bound_only_refusal(db: Session, agent_id: str | None, item: Item | None = None, *,
                       lease_seconds: int = DEFAULT_LEASE_SECONDS) -> str | None:
    """Why this seat may not take another item or another review, or None when it may.

    Only a seat minted `bound_only` is ever refused. For one, keyed on its bound item:

    - `in_progress` under this agent: None. The seat is doing the work it was minted for,
      and reviewing someone else's item is still allowed.
    - review or done: refused. The work is delivered; the run is over (GRPH-1089).
    - held under a live lease by another agent: refused, naming the holder.
    - reclaimable — requeued by a lease lapse, or a stale lease (GRPH-1101): refused for
      everything EXCEPT `item` being the bound row itself. The seat reclaims its own item
      and nothing else. `claim_next` resolves to it; see `reclaimable_bound_item`.
    - anything else (blocked, pinned to another agent): refused.

    An unbound seat, a seat without the flag, and an agent with no enrolment all read None
    and behave exactly as they did.

    The sentence is one, and every door says it: `claim_review`, `claim_next`, `claim_item`
    (which is where `claim_cluster`'s members and `next_cluster`'s neighbours claim), and
    `claim_cluster` itself, which returns the sentence before its loop. A door that does not
    consult this hands the seat more build work once the lease is dropped, because
    `_holds_bound_item` only matches a live `claimed_by` and `open_bound_item` returns None
    for review and done.
    """
    seat, bound = _bound_only_item(db, agent_id)
    if seat is None:
        return None
    doors = ("claim_review, claim_next, claim_item, claim_cluster and next_cluster are "
             "refused. ")
    if bound is None:
        return (
            f"this seat is bound_only to {seat.item_id}, which is gone. " + doors
            + "Exit — that is the normal end of a bound-only run, not a failure."
        )
    if bound.status == "in_progress" and bound.claimed_by == agent_id:
        return None
    if bound.status in ("review", "done"):
        return (
            f"this seat is bound_only to {bound.key}, which has left in_progress "
            f"(status {bound.status}). " + doors
            + "Exit — that is the normal end of a bound-only run, not a failure."
        )
    # Not "left in_progress" (GRPH-1101). A lapsed lease is not a delivered item: before this
    # the seat was refused its OWN item and exited having changed nothing.
    if reclaimable_bound_item(db, agent_id, lease_seconds=lease_seconds) is not None:
        if item is not None and item.id == bound.id:
            return None
        return (
            f"this seat is bound_only to {bound.key}, which is back in {bound.status} with "
            "no live claimant — its lease lapsed. Reclaim it: claim_item on "
            f"{bound.key}, or claim_next, which resolves to it. Any other item, "
            "claim_review, claim_cluster and next_cluster are refused until it is delivered."
        )
    if bound.claimed_by and bound.claimed_by != agent_id:
        return (
            f"this seat is bound_only to {bound.key}, which is now held by "
            f"{bound.claimed_by}. " + doors
            + "Exit — the item is somebody else's to deliver."
        )
    return (
        f"this seat is bound_only to {bound.key}, which has left in_progress "
        f"(status {bound.status}) and cannot be reclaimed. " + doors
        + "Exit — that is the normal end of a bound-only run, not a failure."
    )


def bound_only_seat(db: Session, agent_id: str | None) -> bool:
    """Is this agent on a seat minted BOUND-ONLY (GRPH-1089)?

    Echoed on `register_agent`, always, so a child can tell "the flag is false" from "this
    server has never heard of it". The gate is `bound_only_refusal`; this only reports the
    flag, including while the bound item is still `in_progress` and the gate is silent.
    """
    if not agent_id:
        return False
    agent = db.get(Agent, agent_id)
    if agent is None or not agent.enrolment_id:
        return False
    seat = db.get(Enrolment, agent.enrolment_id)
    return bool(seat is not None and seat.bound_only)


def review_only_seat(db: Session, agent_id: str | None) -> bool:
    """Is this agent on a seat minted REVIEW-ONLY (GRPH-988)?

    Answered through the AGENT's enrolment rather than passed in, for the reason `seat_scope`
    gives: the caller that would pass it is the child, and the whole point is that the child
    does not get a vote. A supervisor told to build nothing mints these for the children it
    spawns to drain the review queue; without a server-side flag the only thing saying
    "review, do not build" was the child's prompt, which is not a control.

    NOT keyed on role. `reviewer` merged into `worker` in S3 (PRD-39) precisely so that one
    agent claims, builds and reviews, and the self-review ban is keyed on authorship — so a
    role check here would either refuse every worker (including a person's own agent, which
    `held_by_a_seat` exists to leave alone) or nothing at all. An agent with no enrolment
    reads False and behaves exactly as it did.
    """
    if not agent_id:
        return False
    agent = db.get(Agent, agent_id)
    if agent is None or not agent.enrolment_id:
        return False
    seat = db.get(Enrolment, agent.enrolment_id)
    return bool(seat is not None and seat.review_only)


def in_scope(item: Item, scope: str) -> bool:
    """Is this item inside `scope`? An empty scope admits everything, including PRD-less work.

    An item with no `prd_id` is OUTSIDE every non-empty scope, and that is a real cost rather
    than an oversight: most bug reports carry no PRD, so a scoped wave cannot reach them at
    all. GRPH-828 adds the second axis (a tag) so a wave can be scoped to work that was never
    part of a PRD. Until then the operator's choice is a scoped wave or a reachable backlog,
    and it is better that this is written down than discovered.
    """
    return not scope or scope in ((item.prd_id or ""), (item.line_id or ""))


def unready_reasons(item: Item) -> list[str]:
    """What a LINE item lacks before it may be claimed (GRPH-1685): any of `acceptance`
    (no parsed clause) and `touchpoints` (none). Empty for a ready item and for any item that
    is not on the line, whose readiness is the ordinary rules' business."""
    if not item.line_id:
        return []
    from app.services import fleet as fleet_svc

    missing = []
    if not fleet_svc.parse_acceptance(item.description or "")[0]:
        missing.append("acceptance")
    if not [t for t in (item.touchpoints or []) if str(t).strip()]:
        missing.append("touchpoints")
    return missing


def unready_line_items(db: Session, project_id: str | None) -> list[dict]:
    """`[{id, missing}]` for every open line item that is out of the claim pool for lacking an
    acceptance clause or a touchpoint. Empty means it looked and found none."""
    stmt = select(Item).where(Item.line_id.is_not(None),
                              Item.status.in_(("backlog", "next")),
                              Item.claimed_by.is_(None))
    if project_id:
        stmt = stmt.where(Item.project_id == project_id)
    out = []
    for it in db.scalars(stmt.order_by(Item.number)).all():
        missing = unready_reasons(it)
        if missing:
            out.append({"id": it.key, "missing": missing})
    return out


class AlreadyHolding(Exception):
    """This agent already holds a live claim, so it may not take a second (GRPH-504).

    PRD-17 D-g is one worker, one worktree. Two items in one worktree is two lots of work on
    one branch, which is the shape the whole cluster model exists to prevent — and it happens
    without anybody choosing it: `claim_next` stamped `built_by` every time it was called, and
    nothing looked at whether the caller was already holding something.

    FOUND BY CLEANING UP AFTER THE PRD-24 S7 WALK, where a confused local model was holding two
    items: the one it was working and a second it had claimed and never opened. The second was
    `in_progress`, invisible to the divvy, and stamped with an author who did nothing.
    """


def live_claim(db: Session, agent_id: str, *, lease_seconds: int = DEFAULT_LEASE_SECONDS) -> Item | None:
    """The item this agent is holding right now, or None.

    "Live" means exactly what the reclaim path means by it — a lease inside `lease_seconds` —
    and it is computed with the same comparison rather than a second one that could drift. An
    agent whose lease lapsed is holding nothing and must be able to claim again without an
    operator intervening, which is the whole reason the cutoff is not simply `claimed_by`.

    The reviewer's hold is `review_claimed_by`, a different column, and is deliberately not
    this: a reviewer holding a review claim may still be a worker elsewhere (GRPH-429).
    """
    cutoff = utcnow() - timedelta(seconds=lease_seconds)
    for item in db.scalars(select(Item).where(Item.claimed_by == agent_id)).all():
        if item.claimed_at is not None and _aware(item.claimed_at) >= cutoff:
            return item
    return None


def keys_named_in(text: str) -> list[str]:
    """Item-key tokens in `text`, in order, without duplicates.

    The grammar is the rendered key (`GRPH-1685`, `GBC-77`), not a prefix of a
    longer token. The fleet drain uses the same expression.
    """
    found: list[str] = []
    seen: set[str] = set()
    for match in _BLOCKER_KEY.finditer(text or ""):
        key = match.group(1)
        if key not in seen:
            seen.add(key)
            found.append(key)
    return found


def blocker_names_person_or_decision(text: str) -> bool:
    """A person or a decision, named in the blocker text. Those are left alone."""
    return bool(_PERSON_OR_DECISION.search(text or ""))


#: The refusal a blocker naming nothing it waits on raises (GRPH-1960).
BLOCKER_MUST_NAME_RULE = "build.blocker_names_what_it_waits_on"
#: A hold gbfleet writes and lifts itself (`[gbfleet dependency hold]`, `[gbfleet external
#: check hold]`): released by its writer when the merge or the check lands, so not a stale note.
_GBFLEET_HOLD = re.compile(r"\[gbfleet(?: [a-z ]+ hold|:no-progress)\]")


def refuse_unnamed_blocker(db: Session, item: Item, blocker: str | None,
                           tags: list | None = None) -> None:
    """Refuse a blocker written through `update_item` that names nothing it waits on.

    A blocker decides readiness on its own, so one tied to nothing goes stale: GRPH-1953's
    "Needs the `gban rules import` command ..." gated a drain for hours after the work
    merged. Accepted: empty (a clear), at least one existing item key (each becomes a
    `blocker` dependency link and releases through `release_when_named_blockers_done`), a
    person or decision named as `blocker_names_person_or_decision` reads it AND a step they
    take (GRPH-3352: "waiting on a person" alone names no next step), a typed wait
    (`wait:*` tag on the item as it will be), a blocking-fix filing, or a gbfleet hold its
    writer lifts (`_GBFLEET_HOLD`). The item's own key does not count. Raised before
    anything is written. Internal writers (decompose, parking, blocking-fix filing) call the
    service directly and are not this boundary.
    """
    text = (blocker or "").strip()
    if not text:
        return
    # A hold gbfleet writes and lifts itself carries its own next step: the writer releases
    # it when the merge or the check lands. Checked before the person words, because a hold
    # text may name a person and nothing else.
    if _GBFLEET_HOLD.search(text) or text.endswith(BLOCKING_FIX_BLOCKER_SUFFIX):
        return
    # gbfleet's merge and planner holds name the work in their fixed prefixes.
    if text.startswith(("needs a person: merge did not land",
                        "planner decision: duplicate or superseded")):
        return
    person_wait = blocker_names_person_or_decision(text)
    if person_wait and _blocker_states_a_step(text):
        return
    if not person_wait:
        from app.services.waits import WAIT_TAGS
        after_tags = tags if tags is not None else (item.tags or [])
        if any(str(t).lower() in WAIT_TAGS for t in after_tags):
            return
    named = keys_named_in(text)
    # The item's own key is not something it waits on: `record_blocker_dependencies` skips it.
    if any(keys.resolve_item(db, token) not in (None, item.id) for token in named):
        return
    own = [t for t in named if keys.resolve_item(db, t) == item.id]
    if own and len(own) == len(named) and not person_wait:
        raise Refused(
            409,
            f"{item.key}: a blocker must name what it waits on, and {item.key} cannot wait on "
            "itself — name another item key, a person or a decision and the step they take, "
            "file a typed wait (status=blocked with a wait:* tag), or file a blocking fix "
            "(create_item kind=fix, blocks=<this item>). Nothing was written.",
            rule_id=BLOCKER_MUST_NAME_RULE,
            hint="an item cannot wait on itself",
        )
    if person_wait:
        raise Refused(
            409,
            f"{item.key}: a blocker waiting on a person or a decision must say what they do "
            f"next — {text!r} names no step. Say the step ('a person installs 2026.12.88, "
            "then the drain continues'), name an item key (e.g. 'needs GRPH-12'), or file a "
            "typed wait (status=blocked with a wait:* tag). Nothing was written.",
            rule_id=BLOCKER_MUST_NAME_RULE,
            hint="say what the person does, not only that a person is needed",
        )
    named = [t for t in named if keys.resolve_item(db, t) != item.id]
    unknown = f" ({', '.join(named)} resolve to no item)" if named else ""
    raise Refused(
        409,
        f"{item.key}: a blocker must name what it waits on{unknown} — a note naming nothing "
        "cannot be released when that thing lands, so it gates the drain until somebody "
        "clears it by hand. Name an item key (e.g. 'needs GRPH-12'; each becomes a "
        "dependency and the blocker clears when they are all done), name a person or a "
        "decision and the step they take, file a typed wait (status=blocked with a wait:* "
        "tag), or file a blocking fix (create_item kind=fix, blocks=<this item>). Nothing "
        "was written.",
        rule_id=BLOCKER_MUST_NAME_RULE,
        hint="if the missing work has no item yet, file it, then name its key",
    )


def refuse_blocked_without_reason(db: Session, item: Item | None, *, status: str | None,
                                  blocker: str | None = None, tags: list | None = None,
                                  question: str | None = None) -> None:
    """Refuse marking a ticket blocked with nothing that says what moves it forward (GRPH-3352).

    Called at the agent and person boundaries (MCP `update_item`/`create_item`, REST
    PATCH/POST) before anything is written. `item` is the stored row on an update, None on
    a create. A reason is a blocker text, an unfinished dependency, a `wait:*` tag, or a
    question filed with `question` (its next step is answering it). A ticket already
    blocked keeps its status and stays editable: this asks only on the way IN, so legacy
    rows with no reason are not locked. Internal writers (decompose, parking, blocking-fix
    filing, gbfleet holds) call the service directly and are not this boundary.
    """
    if status != "blocked":
        return
    if item is not None and item.status == "blocked":
        return
    text = blocker if blocker is not None else (item.blocker if item is not None else "")
    if (text or "").strip():
        return
    after_tags = tags if tags is not None else ((item.tags if item is not None else []) or [])
    from app.services.waits import WAIT_TAGS
    if any(str(t).lower() in WAIT_TAGS for t in after_tags):
        return
    if (question or "").strip():
        return
    if item is not None and unfinished_dependency_ids(db, item):
        return
    who = item.key if item is not None else "a new item"
    raise Refused(
        409,
        f"{who}: blocked needs a reason — say what moves it forward. Add a blocker naming "
        "what it waits on (an item key, e.g. 'needs GRPH-12', or a person and the step they "
        "take, e.g. 'a person installs 2026.12.88, then the drain continues'), a wait:* tag, "
        "a dependency on the unfinished work (link_items type=dependency), or a question "
        "(question + options). Nothing was written.",
        rule_id=BLOCKER_MUST_NAME_RULE,
        hint="a ticket waiting on other tickets needs no extra text: link the dependency",
    )


def unfinished_dependency_ids(db: Session, item: Item) -> list[str]:
    """Dependency targets that exist and are not `done`. A missing row does not block."""
    ids = db.scalars(select(Link.b).where(
        Link.type == "dependency", Link.a == item.id)).all()
    open_ids: list[str] = []
    for dep_id in dict.fromkeys(ids):
        dep = db.get(Item, dep_id)
        if dep is not None and dep.status != "done":
            open_ids.append(dep_id)
    return open_ids


def _hold_live(item: Item) -> bool:
    if not item.claimed_by or item.claimed_at is None:
        return False
    cutoff = utcnow() - timedelta(seconds=DEFAULT_LEASE_SECONDS)
    claimed = _aware(item.claimed_at)
    return claimed is not None and claimed >= cutoff


def drop_stale_blocker_dependencies(db: Session, item: Item) -> int:
    """Remove this item's `blocker`-reason dependency links its blocker text no longer names.

    Links with any other reason are left alone (GRPH-1867).
    """
    named: set[str] = set()
    for token in keys_named_in((item.blocker or "").strip()):
        stored = keys.resolve_item(db, token)
        if stored:
            named.add(stored)
    stale = db.scalars(select(Link).where(
        Link.type == "dependency", Link.a == item.id,
        Link.reason == BLOCKER_DEP_REASON)).all()
    dropped = 0
    for link in stale:
        if link.b not in named:
            db.delete(link)
            dropped += 1
    return dropped


def record_blocker_dependencies(db: Session, item: Item) -> list[str]:
    """Link this item to every item its blocker text names (GRPH-1530).

    The free-text field is what a worker types; the link is what a later `done`
    can see. A person, a decision, a typed wait, and a blocking-fix filing are
    not this record — those already have their own release rules. Returns the
    stored ids linked, including ones that already had a dependency edge.
    """
    text = (item.blocker or "").strip()
    if (not text or blocker_names_person_or_decision(text)
            or text.endswith(BLOCKING_FIX_BLOCKER_SUFFIX)):
        return []
    from app.services import links as links_svc
    from app.services.waits import wait_tags_on
    if wait_tags_on(item):
        return []
    linked: list[str] = []
    for token in keys_named_in(text):
        stored = keys.resolve_item(db, token)
        if not stored or stored == item.id:
            continue
        other = db.get(Item, stored)
        if other is None:
            continue
        existing = db.scalar(select(Link).where(
            Link.type == "dependency", Link.a == item.id, Link.b == other.id))
        if existing is None:
            # GRPH-1867. A link that closes a cycle would stall the drain: skip it,
            # and say so on the item (GRPH-2114) so the skip is not silent.
            path = links_svc.dependency_path(db, other.id, item.id)
            if path is not None:
                detail = (f"blocker dependency on {other.key} skipped as a cycle: "
                          f"{links_svc.cycle_message(db, path, item.id, other.id)}")
                if not any((e or {}).get("detail") == detail for e in (item.evidence or [])):
                    item.evidence = append_evidence(item.evidence, [
                        {"kind": "note", "detail": detail}])
                continue
            db.add(Link(
                project_id=item.project_id, a=item.id, b=other.id,
                type="dependency", reason=BLOCKER_DEP_REASON, confidence=1.0,
            ))
        elif not (existing.reason or "").strip():
            existing.reason = BLOCKER_DEP_REASON
        linked.append(other.id)
    return linked


# ---- dependencies that can never clear (GRPH-2427) ---------------------------------------
# GBC-405 sat in `review` linked as blocked by GBC-485, a fix found during its own review that
# edits a file existing only on GBC-405's branch. Neither could move, nothing flagged it, and
# it held for seven hours. A cycle of explicit links is refused by `links.create_link`; these
# are the IMPLICIT reverse edges — the blocker cannot start until the blocked item lands — so
# a dependency across one is a cycle in all but the stored rows.

#: A blocker in one of these states with no holder is work nobody is able to take.
_UNTAKEABLE = ("backlog", "blocked")
_GLOB_CHARS = set("*?[")


def _branch_only_paths(db: Session, dependent: Item, blocker: Item) -> tuple[list[str], bool]:
    """The literal paths the blocker touches that only the dependent's unlanded work creates:
    named in both items' touchpoints, absent from the project's code map, which describes
    the base, and with the dependent's branch the only one cut. Returns `(paths, verifiable)`;
    with no code map at all nothing can say which files exist on the base, so `verifiable`
    is False rather than the list reading empty.

    A file missing from the base exists on the dependent's branch only if the dependent HAS
    one (GRPH-2458). With no branch on the dependent — or one on the blocker too — the file
    is in no branch anyone can point at, and a file the blocker declares that nobody has yet
    is one the blocker creates: exactly what makes the dependency clearable."""
    from app.models import CodeNode

    if dependent.status == "done":
        return [], True
    shared = sorted({p for p in (blocker.touchpoints or []) if isinstance(p, str)
                     and not (_GLOB_CHARS & set(p))} & set(dependent.touchpoints or []))
    projects = {dependent.project_id, blocker.project_id}
    if not db.scalar(select(CodeNode.id).where(CodeNode.project_id.in_(projects)).limit(1)):
        return [], False
    if not shared or not dependent.branch or blocker.branch:
        return [], True
    # A branch whose newest recorded build outcome for THAT branch is `nothing` holds no
    # file; one with work, or with no outcome recorded for it, still does (GRPH-3548).
    # A `nothing` for an older branch is not an outcome for the branch held now.
    if _last_build_outcome(dependent.evidence, dependent.branch) == "nothing":
        return [], True
    # A touchpoint names a file, a directory (`dir/`) or a symbol (`file::name`), and the code
    # map holds files and symbols (GRPH-2973). A directory is on the base when anything under
    # it is; a symbol when its file is. An exact `IN` read reported every directory missing.
    return [p for p in shared if not _described_on_base(db, projects, p)], True


def _described_on_base(db: Session, projects: set[str], touchpoint: str) -> bool:
    """Whether the code map of the base describes `touchpoint`, or anything it contains."""
    from app.models import CodeNode

    base = touchpoint.split("::", 1)[0].rstrip("/")
    if not base:
        return False
    return db.scalar(select(CodeNode.id).where(
        CodeNode.project_id.in_(projects),
        or_(CodeNode.path == touchpoint, CodeNode.path == base,
            CodeNode.path.startswith(base + "/", autoescape=True),
            CodeNode.path.startswith(base + "::", autoescape=True)),
    ).limit(1)) is not None


def _defect_on_base(db: Session, dependent: Item, blocker: Item) -> bool:
    """Whether a fix found during `dependent` can be built from the base (GRPH-3176).

    `found_during` says where a defect was SEEN. A trunk test that turns the finder's CI red
    is found during it and needs nothing from its branch. True only when that is shown: the
    fix declares touchpoints, the code map describes each one, and the finder declares none
    of them. A glob proves nothing, since it can match a file the finder's branch adds."""
    from app.services.clustering import why_match
    from app.services.fleet import areas_collide

    paths = [p for p in (blocker.touchpoints or []) if isinstance(p, str) and p.strip()]
    if not paths or any(_GLOB_CHARS & set(p) for p in paths):
        return False
    theirs = [p for p in (dependent.touchpoints or []) if isinstance(p, str)]
    # `why_match` as well: `areas_collide` lets a tests-folder glob and a test file it covers
    # share a drain (GRPH-1399), but the glob still declares that file.
    if areas_collide(paths, theirs) or any(why_match(p, t) for p in paths for t in theirs):
        return False
    projects = {dependent.project_id, blocker.project_id}
    return all(_described_on_base(db, projects, p) for p in paths)


def _cannot_start_reasons(db: Session, dependent: Item, blocker: Item) -> tuple[list[str], list[str]]:
    """Why `blocker` cannot start before `dependent` lands, and what could not be checked."""
    reasons: list[str] = []
    unverified: list[str] = []
    origin = db.scalar(select(Link.b).where(Link.a == blocker.id, Link.type == "found_during"))
    if origin == dependent.id and not _defect_on_base(db, dependent, blocker):
        reasons.append(f"{blocker.key} was filed found_during {dependent.key}, so its work "
                       f"builds on {dependent.key}'s unlanded branch")
    paths, verifiable = _branch_only_paths(db, dependent, blocker)
    if paths:
        reasons.append(f"{blocker.key} touches {', '.join(paths)}, which exist only on "
                       f"{dependent.key}'s branch (not in the code map of the base)")
    elif not verifiable:
        unverified.append("branch_only_touchpoints: the project has no code map, so which "
                          "files exist on the base could not be checked")
    return reasons, unverified


def unclearable_dependency(db: Session, dependent: Item, blocker: Item) -> tuple[list[str], list[str]]:
    """Why a new dependency `dependent` → `blocker` could never clear, and what was not
    checked (GRPH-2427). Empty reasons means the link is sound as far as was looked."""
    reasons, unverified = _cannot_start_reasons(db, dependent, blocker)
    if dependent.status in ("review", "done") and not _delivered(blocker):
        reasons.insert(0, f"{dependent.key} is already `{dependent.status}`: its work is "
                          f"built, and {blocker.key} would hold it there until it is done")
    return reasons, unverified


def refuse_unclearable_dependency(db: Session, dependent: Item, blocker: Item) -> list[str]:
    """Refuse `link_items(type="dependency")` for a link that can never clear. Returns the
    checks that could not run, so the caller can say so instead of reading as clean."""
    from app.services.links import DEPENDENCY_CYCLE_RULE

    reasons, unverified = unclearable_dependency(db, dependent, blocker)
    if reasons:
        raise Refused(
            409,
            f"a dependency {dependent.key} → {blocker.key} can never clear: "
            + "; ".join(reasons) + ". Nothing was written.",
            rule_id=DEPENDENCY_CYCLE_RULE,
            hint=(f"leave {blocker.key} unlinked (or link it the other way, {blocker.key} → "
                  f"{dependent.key}) and build it after {dependent.key} lands"),
        )
    return unverified


def _loaded_deadlock_pairs(db: Session, loaded: list[Item],
                           prd_id: str) -> list[tuple[Item, Item]]:
    """The review-item/open-blocker pairs with an end on `prd_id`, drawn from an item list
    the caller already holds plus one read of the links between them — no second read of
    `items` on the call that renders a PRD page (test_prd_denominator). An end the list does
    not carry is an item of another project; only then is it read, by id."""
    by_id = {i.id: i for i in loaded}
    ends = []
    if dependents := [i.id for i in loaded if i.prd_id == prd_id and i.status == "review"]:
        ends.append(Link.a.in_(dependents))
    if blockers := [i.id for i in loaded if i.prd_id == prd_id and i.status != "done"]:
        ends.append(Link.b.in_(blockers))
    if not ends:
        return []
    rows = {(a, b) for a, b in db.execute(
        select(Link.a, Link.b).where(Link.type == "dependency", or_(*ends))).all()}
    if missing := {x for pair in rows for x in pair} - set(by_id):
        by_id.update((i.id, i) for i in db.scalars(select(Item).where(Item.id.in_(missing))))
    pairs = []
    for a, b in sorted(rows):
        dep, blk = by_id.get(a), by_id.get(b)
        if dep is not None and blk is not None and dep.status == "review" \
                and blk.status != "done":
            pairs.append((dep, blk))
    return pairs


def dependency_deadlocks(db: Session, *, project_id: str | None = None,
                         prd_id: str | None = None, item_id: str | None = None,
                         loaded: list[Item] | None = None) -> list[dict]:
    """Items in `review` held by a dependency that cannot clear (GRPH-2427), naming both.

    A pair is a deadlock when the blocker is not done and either sits `backlog`/`blocked`
    with nobody holding it, or cannot start before the reviewed item lands (found during it
    and not shown to be on the base, or touching files only its branch creates). Scoped to a project, a PRD (either end on
    it) or one item (either end). Always a list: empty means it looked and found none.

    `loaded`, with `prd_id`, is the PRD's project's items as the caller already read them:
    the pairs are then drawn from that list, so coverage pays one link read and no second
    read of `items`."""
    from sqlalchemy.orm import aliased

    if loaded is not None and prd_id:
        pairs = _loaded_deadlock_pairs(db, loaded, prd_id)
    else:
        dep, blk = aliased(Item), aliased(Item)
        stmt = (select(dep, blk)
                .join(Link, (Link.a == dep.id) & (Link.type == "dependency"))
                .join(blk, blk.id == Link.b)
                .where(dep.status == "review")
                .where(blk.status != "done"))
        if project_id:
            stmt = stmt.where(or_(dep.project_id == project_id, blk.project_id == project_id))
        if prd_id:
            stmt = stmt.where(or_(dep.prd_id == prd_id, blk.prd_id == prd_id))
        if item_id:
            stmt = stmt.where(or_(dep.id == item_id, blk.id == item_id))
        pairs = [tuple(row) for row in db.execute(stmt.order_by(dep.id, blk.id)).all()]
    out: list[dict] = []
    seen: set[tuple[str, str]] = set()
    for a, b in pairs:
        if (a.id, b.id) in seen:
            continue
        seen.add((a.id, b.id))
        reasons: list[str] = []
        if b.status in _UNTAKEABLE and not b.claimed_by:
            reasons.append(f"{b.key} is `{b.status}` and nobody holds it")
        reasons += _cannot_start_reasons(db, a, b)[0]
        if reasons:
            out.append({
                "dependent": a.key, "dependent_status": a.status,
                "blocker": b.key, "blocker_status": b.status, "reasons": reasons,
                "detail": (f"deadlock: {a.key} (review) waits on {b.key} ({b.status}) — "
                           + "; ".join(reasons)),
            })
    return out


def flag_dependency_deadlocks(db: Session, item: Item) -> list[dict]:
    """Re-run the deadlock check for every dependency touching `item` after its status
    changed (GRPH-2427): a link that was sound when written is caught when it stops being
    sound. Each deadlock is noted once on the item in review, so it is on the record the
    reviewer and planner already read. Does not commit."""
    found = dependency_deadlocks(db, item_id=item.id)
    for d in found:
        target = item if item.key == d["dependent"] else db.get(
            Item, keys.resolve_item(db, d["dependent"]) or d["dependent"])
        if target is None:
            continue
        if not any((e or {}).get("detail") == d["detail"] for e in (target.evidence or [])):
            target.evidence = append_evidence(target.evidence, [
                {"kind": "note", "detail": d["detail"]}])
    return found


def _delivered(dep: Item) -> bool:
    """`done` with no resolution: a closure (superseded, duplicate) is stored `done`
    but delivered nothing, so it satisfies no blocker (GRPH-2021, as GRPH-2017)."""
    return dep.delivered


def _on_base(dep: Item) -> bool:
    """Delivered, and the work is on the base (GRPH-2574).

    `_delivered` is done with no resolution. That is not enough when an open PR has
    no merge receipt: `sign_off` writes `done` while the PR is still open, and a
    drain would cut the dependent from a base that lacks the work.
    """
    from app.services.fleet import work_on_base
    return work_on_base(dep)


def _wait_label(dep: Item) -> str:
    """How an unmet dependency is named in a refusal: a closure says what it was."""
    if dep.status == "done" and not dep.delivered:
        kind = (dep.resolution or {}).get("kind") or "resolved"
        return (f"{dep.key} (closed {kind} without delivering: re-point the blocker "
                "at the replacement work)")
    if dep.delivered and not _on_base(dep):
        return (f"{dep.key} (done, no merge recorded for its pull request: the Merger "
                "records it, or a project owner does with an owner close naming the merge "
                "commit)")
    return dep.key


def _satisfied_blocker_keys(db: Session, item: Item) -> list[str] | None:
    """Keys this blocker waits on, when every one of them is on the base.

    None means leave the blocker alone: it names a person or a decision, it is a
    typed wait or a blocking-fix filing, a named token is not a done item, an open
    PR has not landed, or it names nothing this rule can see.
    """
    text = (item.blocker or "").strip()
    # GRPH-1958. `backlog` too: a planner parks a blocked item there once its
    # dependencies are linked, and a guard on blocked/next left that blocker forever.
    if not text or item.status not in ("blocked", "next", "backlog"):
        return None
    if blocker_names_person_or_decision(text) or text.endswith(BLOCKING_FIX_BLOCKER_SUFFIX):
        return None
    from app.services.waits import wait_tags_on
    if wait_tags_on(item):
        return None
    targets: dict[str, Item] = {}
    for token in keys_named_in(text):
        stored = keys.resolve_item(db, token)
        if not stored:
            return None
        other = db.get(Item, stored)
        if other is None:
            return None
        targets[other.id] = other
    link_ids = db.scalars(select(Link.b).where(
        Link.type == "dependency", Link.a == item.id,
        Link.reason == BLOCKER_DEP_REASON)).all()
    for dep_id in dict.fromkeys(link_ids):
        dep = db.get(Item, dep_id)
        if dep is None:
            return None
        targets.setdefault(dep.id, dep)
    if not targets or not all(_on_base(dep) for dep in targets.values()):
        return None
    return [dep.key for dep in targets.values()]


def clear_satisfied_blocker(db: Session, item: Item, *, commit: bool = True) -> bool:
    """Clear a blocker whose named dependencies are all done, and say why.

    `blocked` returns to `next` (or stays `in_progress` on a live lease). A
    `next` or `backlog` item keeps its status; dropping the text is what makes it ready.
    """
    names = _satisfied_blocker_keys(db, item)
    if not names:
        return False
    shown = ", ".join(names)
    item.evidence = append_evidence(item.evidence, [{
        "kind": "note",
        "detail": f"blocker cleared: {shown} done",
    }])
    item.blocker = ""
    if item.status == "blocked":
        if _hold_live(item):
            item.status = "in_progress"
        else:
            # GRPH-3485. Nobody is here to name a type, so a new task with none goes to
            # backlog and says why. Its type is not guessed.
            landing = next_or_held(item)
            if landing != "next":
                item.evidence = append_evidence(item.evidence, [held_note()])
            item.status = landing
    if commit:
        db.commit()
        db.refresh(item)
    return True


#: Statuses a blocker may not sit on without `blocked` (GRPH-1961).
UNBLOCKED_OPEN_STATUSES = ("backlog", "next")

#: Moving from `blocked` to one of these settles the old blocker: cleared or refused. `review`
#: is here and not above (GRPH-3029) because a blocker written on a review row is a person-only
#: step that holds it; only the one carried over from `blocked` is stale.
LEAVING_BLOCKED_STATUSES = (*UNBLOCKED_OPEN_STATUSES, "in_progress", "review")


class BlockerDisagrees(ValueError):
    """Status and blocker would disagree after this write (GRPH-1961)."""


def blocker_open_waits(db: Session, item: Item, text: str) -> list[str]:
    """What `text`, written as this item's blocker, still waits on.

    A typed wait tag, a named item that is not `done`, and a `blocker`-reason
    dependency link to an open item each count. Empty means nothing open is named.
    """
    waits: list[str] = []
    from app.services.waits import wait_tags_on
    waits.extend(f"typed wait {t}" for t in wait_tags_on(item))
    seen: set[str] = set()
    for token in keys_named_in((text or "").strip()):
        stored = keys.resolve_item(db, token)
        other = db.get(Item, stored) if stored else None
        if other is None or other.id == item.id or other.id in seen:
            continue
        seen.add(other.id)
        if not _on_base(other):
            waits.append(_wait_label(other))
    link_ids = db.scalars(select(Link.b).where(
        Link.type == "dependency", Link.a == item.id,
        Link.reason == BLOCKER_DEP_REASON)).all()
    for dep_id in dict.fromkeys(link_ids):
        if dep_id in seen:
            continue
        dep = db.get(Item, dep_id)
        if dep is not None and not _on_base(dep):
            seen.add(dep.id)
            waits.append(_wait_label(dep))
    return waits


def _blocker_text_satisfied(db: Session, item: Item, text: str) -> bool:
    """True when `text` names items and every one is on the base: GRPH-1530 clears it."""
    text = (text or "").strip()
    if (not text or blocker_names_person_or_decision(text)
            or text.endswith(BLOCKING_FIX_BLOCKER_SUFFIX)):
        return False
    from app.services.waits import wait_tags_on
    if wait_tags_on(item):
        return False
    tokens = keys_named_in(text)
    if not tokens:
        return False
    for token in tokens:
        stored = keys.resolve_item(db, token)
        other = db.get(Item, stored) if stored else None
        if other is None or not _on_base(other):
            return False
    return True


class BlockerAlreadySatisfied(BlockerDisagrees):
    """The blocker being written names only done items: it would clear at once (GRPH-2348)."""


def _named_done_keys(db: Session, item: Item, text: str) -> list[str]:
    """Keys of the items `text` names, other than `item` itself, in order of mention."""
    shown: list[str] = []
    for token in keys_named_in(text):
        stored = keys.resolve_item(db, token)
        other = db.get(Item, stored) if stored else None
        if other is not None and other.id != item.id and other.key not in shown:
            shown.append(other.key)
    return shown


def reconcile_blocker_status(db: Session, item: Item, fields: dict) -> tuple[dict, str]:
    """Keep `status` and `blocker` in agreement on this write (GRPH-1961).

    Returns the fields to write and the blocker text this call clears, if any.
    Raises `BlockerDisagrees` before anything is written.

    1. Leaving `blocked` for `backlog`/`next`/`in_progress`/`review` with the blocker untouched: refused,
       naming the blocker, while it waits on an open item or a typed wait.
       Otherwise the blocker clears in the same call and the caller writes a note.
    2. A non-empty blocker on a `backlog`/`next` item: the item becomes `blocked`.
       Refused when the same call asks for `backlog`/`next` explicitly.
    3. A blocker naming only done items, on a `blocked`/`backlog`/`next` item: refused
       (`BlockerAlreadySatisfied`, GRPH-2348). GRPH-1530 would clear it after commit
       and the call would answer success on a write it had undone.
    """
    asked_status = fields.get("status")
    new_status = asked_status if asked_status is not None else item.status
    blocker_given = fields.get("blocker") is not None
    current = (item.blocker or "").strip()
    if (item.status == "blocked" and new_status in LEAVING_BLOCKED_STATUSES
            and not blocker_given and current):
        open_waits = blocker_open_waits(db, item, current)
        if open_waits:
            raise BlockerDisagrees(
                f"{item.key} cannot move from blocked to {new_status}: its blocker "
                f"{current!r} still waits on {', '.join(open_waits)}. Clear the "
                "blocker in the same call (blocker=\"\") or leave it blocked")
        return {**fields, "blocker": ""}, current
    if (item.status == "in_progress" and asked_status in UNBLOCKED_OPEN_STATUSES
            and not blocker_given and current):
        # GRPH-3358: a live blocker on an in_progress task cannot ride along to next/backlog.
        raise BlockerDisagrees(
            f"{item.key} cannot move from in_progress to {asked_status} with blocker "
            f"{current!r} still set. Send status=blocked, or clear the blocker "
            "(blocker=\"\") in the same call")
    incoming = (fields.get("blocker") or "").strip() if blocker_given else ""
    if (incoming and new_status in ("blocked", *UNBLOCKED_OPEN_STATUSES)
            and _blocker_text_satisfied(db, item, incoming)):
        # GRPH-2348. GRPH-1530 would clear this blocker right after the commit, so the
        # call would answer 200 with the item unblocked and nothing saying why.
        done_keys = _named_done_keys(db, item, incoming)
        raise BlockerAlreadySatisfied(
            f"{item.key}: blocker {incoming!r} names only items that are already done "
            f"({', '.join(done_keys)}), so it would be released at once and the item "
            "would not be blocked. Nothing was written. Name the open work it waits on "
            "(file it first if it has no item), a person or a decision, or a typed wait")
    if incoming and new_status in UNBLOCKED_OPEN_STATUSES:
        if asked_status is not None:
            raise BlockerDisagrees(
                f"{item.key} cannot be {asked_status} with blocker {incoming!r}: a "
                "blocker on a backlog or next item is a blocked item. Send "
                "status=blocked, or no blocker")
        return {**fields, "status": "blocked"}, ""
    return fields, ""


def release_dependency_only_block(db: Session, item: Item) -> bool:
    """Release a `blocked` item that only its dependency links were holding (GRPH-3552).

    An empty blocker leaves `clear_satisfied_blocker` nothing to clear, so such a row stayed
    `blocked` with nothing blocking it. Links of every reason count, including hand-made ones.
    It needs at least one link and every linked item on the base: a row with no link, a typed
    wait, or a dependency that is missing, closed without delivering or not yet merged stays.
    """
    if item.status != "blocked" or (item.blocker or "").strip():
        return False
    from app.services.waits import wait_tags_on
    if wait_tags_on(item):
        return False
    dep_ids = dict.fromkeys(db.scalars(select(Link.b).where(
        Link.type == "dependency", Link.a == item.id)).all())
    deps = [db.get(Item, dep_id) for dep_id in dep_ids]
    if not deps or not all(dep is not None and _on_base(dep) for dep in deps):
        return False
    item.evidence = append_evidence(item.evidence, [{
        "kind": "note",
        "detail": f"unblocked: every dependency done ({', '.join(d.key for d in deps)})",
    }])
    if _hold_live(item):
        item.status = "in_progress"
    else:
        # GRPH-3485. As in `clear_satisfied_blocker`: nobody is here to name a type, so a
        # new task with none goes to backlog and says why. Its type is not guessed.
        landing = next_or_held(item)
        if landing != "next":
            item.evidence = append_evidence(item.evidence, [held_note()])
        item.status = landing
    db.commit()
    db.refresh(item)
    return True


def release_when_named_blockers_done(db: Session, finished: Item) -> list[str]:
    """After `finished` reaches `done`, clear blockers that named only done items.

    Covers a dependency link and a blocker text that mentions the key. A person,
    a decision, a typed wait, and a blocking-fix filing are left to their own
    rules (GRPH-1530, GRPH-1772). A `blocked` dependent with no blocker text is
    released once all its dependencies are on the base (GRPH-3552).
    """
    if finished.status != "done":
        return []
    candidate_ids = list(db.scalars(select(Link.a).where(
        Link.type == "dependency", Link.b == finished.id)).all())
    key = (finished.key or "").strip()
    if key:
        mentioned = db.scalars(select(Item.id).where(
            Item.blocker.is_not(None), Item.blocker.contains(key))).all()
        candidate_ids.extend(mentioned)
    released: list[str] = []
    for dep_id in dict.fromkeys(candidate_ids):
        if dep_id == finished.id:
            continue
        item = db.get(Item, dep_id)
        if item is None:
            continue
        if clear_satisfied_blocker(db, item) or release_dependency_only_block(db, item):
            released.append(item.id)
    return released


def claim_next(
    db: Session, agent_id: str, project_id: str | None = None,
    lease_seconds: int = DEFAULT_LEASE_SECONDS, skip: list[str] | None = None,
) -> Item | None:
    """Atomically assign the best ready item to `agent_id` and move it to in_progress.

    Concurrency-safe: the UPDATE guard means only one caller wins a given row, so two agents
    never claim the same item. Returns the claimed item, or None if nothing is ready.

    Skips an item bounced back to somebody else while its pin holds (PRD-17 D-f). The author
    still has the worktree, the branch and the review comment in context; handing that to a
    cold agent throws away precisely what cluster assignment exists to preserve. The pin
    LAPSES rather than binding forever — an author who never comes back is the common case,
    and a hard pin would strand the item.

    Skips an item whose last bounce named a tier above the one this agent declared
    (GRPH-1647). `gbfleet until` already re-seats that item; a claim that does not read the
    tier puts a cheap worker back on it. An agent that declared no tier is not skipped.
    """
    # What the caller has already declined this call-round (GRPH-429). Releasing an item does
    # not advance the queue — the released item is top-scored again, so a claim/release loop
    # returns it forever; measured at eight for eight. An agent that cannot take the head of
    # the queue could reach nothing behind it, in either role.
    #
    # Caller-supplied rather than remembered server-side: a decline is a fact about this
    # agent's turn, not about the item, and storing it would mean deciding when it expires.
    declined = {s for s in (skip or [])}
    # GRPH-3109. Defense in depth behind the MCP dispatcher: an arbiter key is limited to one
    # question and takes no work, whatever route reached this service.
    from app.models import ApiKey
    _agent = db.get(Agent, agent_id)
    _key = db.get(ApiKey, _agent.api_key_id) if _agent is not None and _agent.api_key_id else None
    if _key is not None and _key.arbiter_seat_id:
        raise Refused(403, "an arbiter key is limited to one question and cannot claim work",
                      rule_id="keys.arbiter_limited")
    # GRPH-1955. An archived project takes no claims. Refused, not filtered to None, for the
    # reason GRPH-988 gives below: "nothing was ready" would be the reassuring wrong answer.
    from app.services import projects as projects_svc
    projects_svc.refuse_if_archived(db, project_id, "claim_next")
    # GRPH-988. Refused BEFORE any candidate is considered, and refused rather than filtered
    # to an empty result. The scope and `reach=deploy` checks below SKIP a candidate because
    # the caller asked for "whatever is next" and the next one may be fine; here no candidate
    # can ever be fine, so a sweep that returned None would answer "nothing was ready" — the
    # reassuring reading, and the one that sent a reviewer supervisor's child home believing
    # the board was empty when the truth is that it was forbidden. Checked first of all
    # because it is a property of the SEAT: unlike a held lease, no wait and no release makes
    # the answer different.
    if review_only_seat(db, agent_id):
        raise ReviewOnlySeat(REVIEW_ONLY_REFUSAL)
    # GRPH-1089. Same shape as the review-only check, and checked BEFORE the live-lease
    # refusal below. A bound child that has just moved its item to review still holds that
    # lease, so `AlreadyHolding` would answer first and the reason would name the lease
    # instead of the binding — and deleting this check would then leave the suite green,
    # because the lease refusal looks like a refusal. The binding is a property of the SEAT:
    # no release makes the answer different once the item has left in_progress.
    #
    # GRPH-1101. Before the refusal: a seat whose lease lapsed and whose item was requeued
    # asks for "whatever is next", and the only answer it may have is its own item. Unless
    # it declined it this round — then the refusal says why there is nothing else.
    own = reclaimable_bound_item(db, agent_id, lease_seconds=lease_seconds)
    if own is not None and own.id not in declined and own.key not in declined:
        return claim_item(db, own.id, agent_id, lease_seconds=lease_seconds)
    if reason := bound_only_refusal(db, agent_id, lease_seconds=lease_seconds):
        raise BoundOnlySeat(reason)
    # ONE AT A TIME (GRPH-504). Checked before any candidate is considered, so a caller that
    # already holds something is refused rather than quietly given a second item to abandon.
    held = live_claim(db, agent_id, lease_seconds=lease_seconds)
    if held is not None:
        raise AlreadyHolding(
            f"{agent_id} already holds {held.key} — call `release_item` on it before "
            "claiming another. One worker, one worktree (PRD-17 D-g): a second item claimed "
            "into the same tree is two lots of work on one branch.\n"
            # GRPH-809: the verb, by name. The refusal said "release it" and left the reader
            # to find the tool, and `update_item` LOOKS like the way — it moves the status and
            # leaves `claimed_by` exactly where it was, so an agent that moved its item on
            # believes it let go and is refused again with the same sentence.
            "Moving it with `update_item` does NOT release it: the status changes and the "
            "claim stays."
        )
    # The seat's scope, resolved ONCE for the whole sweep rather than per candidate: it is a
    # property of the caller, and reading it inside the loop would be a query per item.
    scope = seat_scope(db, agent_id)
    seated = held_by_a_seat(db, agent_id)
    # Resolved once: the tier is a property of the caller, and reading it per candidate
    # would be a query per item for an answer that cannot change mid-sweep.
    from app.services import fleet as fleet_svc
    declared_tier = fleet_svc.agent_declared_tier(db, agent_id)
    for cand in _ready_candidates(db, project_id, lease_seconds):
        if cand.id in declined or cand.key in declined:
            continue
        # Filtered, not refused. An empty result here is the ordinary "nothing ready" — the
        # caller asked for whatever was next, and outside its scope there was nothing. The
        # refusal belongs to `claim_item`, where the caller named the item it wanted.
        if not in_scope(cand, scope):
            continue
        # GRPH-832, same reasoning: the caller asked for "the next thing", so a `deploy` item
        # is skipped rather than refused. The one it named is where the sentence belongs.
        if (cand.reach or "repo") == "deploy" and seated:
            continue
        if pinned_elsewhere(cand, agent_id):
            continue
        # PRD-62 S4: capacity routing. Skipped like the pin, for the same reason: the caller
        # asked for "whatever is next" and the next may be held for a runner with headroom.
        if routing_svc.held_back(db, cand, agent_id):
            continue
        # GRPH-1647. Skipped, like the pin: the caller asked for whatever is next, and the
        # next item may not be the one a bounce held for a higher tier. The empty reply
        # names what was skipped (`below_needs_tier`); a bare None would say the board
        # was empty. An undeclared tier is not below, so it is not skipped.
        if fleet_svc.tier_is_below(declared_tier, fleet_svc.bounce_needs_tier(cand)):
            continue
        claimed = _try_claim(db, cand, agent_id)
        if claimed is not None:
            routing_svc.record_claim(db, claimed, agent_id)
            return claimed
        # Lost the race for this candidate — try the next.
    return None


def _try_claim(db: Session, cand: Item, agent_id: str) -> Item | None:
    """Atomically claim `cand` for `agent_id`. Optimistic-concurrency guard: only win the row
    if `claimed_by` is still what we observed (None for fresh, the stale holder for a reclaim),
    so two agents never take the same item. Dialect-safe — no time math in SQL."""
    stmt = update(Item).where(Item.id == cand.id)
    stmt = (
        stmt.where(Item.claimed_by.is_(None))
        if cand.claimed_by is None
        else stmt.where(Item.claimed_by == cand.claimed_by)
    )
    # `built_by` is written HERE and nowhere else, and never CLEARED — which is not the same
    # as never changed, and the comment used to read as if it were. A later claimant overwrites
    # it, so this is the CURRENT builder rather than the first one. That is what the self-review
    # ban needs (the agent who wrote the code now is the one who must not pass it), and it does
    # mean an item passed between agents keeps only its most recent author. Observed on the
    # walk: after the bounce pin lapsed and a second worker took FA-12, `built_by` moved with it.
    # The reservation is SPENT by the claim, whoever made it. It exists to give the author
    # first refusal on work they still have in context; once anybody holds the item there is
    # nothing left to reserve. Leaving it set outlived its meaning in a way that reads as
    # current: `built_by` moves to the new holder while `bounce_pinned_to` still names the old
    # author, so `get_item_details` renders a live reservation for an agent that does not hold
    # the item — a wrong answer to the question the field exists to answer.
    # ONE timestamp for both, so "nothing has been written since the claim" is an equality
    # rather than a race against the flush clock. `updated_at` is otherwise stamped by
    # `onupdate` a few microseconds after `claimed_at` is computed here, which made the
    # untouched case indistinguishable from a worked one (GRPH-434).
    now = utcnow()
    values = dict(claimed_by=agent_id, claimed_at=now, assignee=agent_id,
                  built_by=agent_id, status="in_progress", updated_at=now,
                  bounce_pinned_to=None, bounce_pinned_until=None)
    # PRD-17 D3 says this column IS the handoff: "Where the work landed. Travels to the
    # reviewer, who otherwise cannot see the diff." It existed and nothing ever filled it, so
    # a reviewer handed an item had no pointer to the branch carrying the work and read the
    # base branch instead — measured on the deployed instance, where a branch sitting on the
    # remote at 8778e9dd was reported as "absent from the reviewed tree" (GRPH-752).
    #
    # Derived, not asked for. The child already registers with its branch, so the server knows
    # it; an instruction to set it is one more thing a child can forget, which is how the two
    # links before this one broke (#639, #641). It moves with the claimant for the same reason
    # `built_by` does — the work will land on THIS agent's branch — but an agent that reports
    # no branch never CLEARS one, because losing the pointer is the defect, not the fix.
    claimant = db.get(Agent, agent_id)
    branch = ((claimant.branch if claimant is not None else "") or "").strip()
    if branch:
        values["branch"] = branch
    stmt = stmt.values(**values)
    if db.execute(stmt).rowcount == 1:
        db.commit()
        # Holding a lease outranks having been dismissed: the roster must never hide work.
        from app.services import fleet as fleet_svc
        fleet_svc.restore_on_work(db, agent_id)
        db.expire_all()
        item = db.get(Item, cand.id)
        # GRPH-2976. The claim above is a raw UPDATE, the one item write that never flushes the
        # row, so the stage recorder's flush hook cannot see it. Recorded here at the claim's
        # own time instead.
        flow_stages_svc.record(db, item, at=now)
        fleet_svc.record_item_author_keys(db, item)
        # Recording the registered key is not work. An ORM commit would let
        # onupdate move updated_at past claimed_at, and a claim-and-release
        # would keep built_by (GRPH-434). Write the snapshot in a core UPDATE
        # that pins updated_at to the claim's own timestamp.
        keys = item.author_keys
        db.expire(item, ["author_keys", "updated_at"])
        db.execute(
            update(Item)
            .where(Item.id == item.id)
            .values(author_keys=keys, updated_at=now)
        )
        db.commit()
        stamp_baseline_at_start(db, item)
        # PRD-35 D7: every claim path ends here, so this is the one place a delegation is
        # linked (a declared child) or superseded (anyone else).
        from app.services import delegation as delegation_svc
        delegation_svc.on_claim(db, item, agent_id)
        return item
    db.commit()
    return None


def stamp_baseline_at_start(db: Session, item: Item) -> None:
    """Record which agreed intent this item's work started against (GRPH-242).

    Written once and never overwritten: the question it answers is "what was agreed when
    work began", and restamping on a later claim would erase exactly the mismatch the
    in-flight hold is derived from. An item with no PRD, or on a PRD with no baseline, has
    no agreed intent to have started against and stays NULL.

    The same call stamps the contracts the item is starting against (GRPH-2580),
    once, and commits when either stamp was written. An item with no PRD still
    commits a contract stamp; one with neither writes nothing.
    """
    if item is None:
        return
    wrote = False
    if not item.baseline_at_claim and item.prd_id:
        from app.models import Prd
        from app.services import prds as prd_svc  # local: prds imports this module

        # The item's own project's PRD when it holds that stored id: by id alone this stamped
        # the newest baseline of whichever project shares it (GRPH-2830).
        own = db.get(Prd, (item.project_id, item.prd_id)) is not None
        base = prd_svc.baseline_of(
            db, item.prd_id, project_id=item.project_id if own else None)
        if base is not None:
            item.baseline_at_claim = base.version
            wrote = True
    if item.contract_at_start is None:
        from app.services import project_links as project_links_svc
        if project_links_svc.stamp_started(db, item):
            wrote = True
    if wrote:
        db.commit()


def pinned_elsewhere(item: Item, agent_id: str) -> bool:
    """Is this item reserved for a DIFFERENT agent right now?

    Lives here, beside every claim path, because it used to live inside one of them: only
    `claim_next` consulted the pin, so `claim_cluster` and `next_cluster` — which claim through
    `claim_item` — handed a bounced item to a stranger while its author's reservation was still
    live. Verified on the fleet: an item pinned with 592 seconds remaining, taken by another
    agent through `claim_cluster`. A guarantee that holds on one of three paths is not one.
    """
    from app.services import fleet as fleet_svc

    holder = fleet_svc.bounce_pin_holder(item)
    return holder is not None and holder != agent_id


def claim_item(db: Session, item_id: str, agent_id: str, lease_seconds: int = DEFAULT_LEASE_SECONDS) -> Item | None:
    """Claim one specific item if it's currently claimable. Used to grab a related cluster.

    **The scope gate lives here and in `claim_next`, and nowhere else** (GRPH-827). These two
    are the only writes that put an item into a holder's hands, so every path above them —
    `claim_cluster`'s members, `next_cluster`'s neighbours, the bound seat's item at
    registration — inherits the rule instead of restating it. A rule restated per tool is a
    rule that one tool will be added without. The review-only seat gate (GRPH-988) lives in
    exactly the same two places for exactly that reason.

    `OutOfScope` rather than `None`: see the class. A caller that treats the refusal as a lost
    race will loop through every candidate in the project and take none of them, which is a
    slow way to say what one sentence says.
    """
    cutoff = utcnow() - timedelta(seconds=lease_seconds)
    it = db.get(Item, keys.resolve_item(db, item_id) or item_id)
    if it is not None:  # GRPH-1955: every claim path inherits this, like the scope gate
        from app.services import projects as projects_svc
        projects_svc.refuse_if_archived(db, it.project_id, f"claiming {it.key}")
    if it is None or not _is_claimable(it, cutoff) or pinned_elsewhere(it, agent_id):
        return None
    from app.services import collision as collision_svc
    holds = collision_svc.update_ticket_holds(db, it.project_id)
    if holds and collision_svc.item_held_by_update_ticket(
            it, holds, repo=item_repo(db, it)):
        return None
    # GRPH-1530. The cluster pool keeps a stale in_progress row even when a dependency
    # is still open (collision.clusters_for_project includes every claimable
    # in_progress item, ready or not). None, like the other "not claimable" answers:
    # the cluster loop tries the next member and still reserves the area from the one
    # it does claim. A fresh backlog/next row is not this case — claim_next and that
    # pool's ready() filter already withhold it, and refusing it here also refuses an
    # explicit claim of a named item. The seed's AL-12 depends on AL-08, which is not
    # done, and a lease test that claims it by id is not a handout.
    stale_reclaim = (
        it.status == "in_progress"
        and it.claimed_by is not None
        and it.claimed_at is not None
        and _aware(it.claimed_at) < cutoff
    )
    if stale_reclaim and unfinished_dependency_ids(db, it):
        return None
    # GRPH-988, and first among the seat checks: the seat's KIND is the one fact here that no
    # wait, release or retry can change, so it is the one worth answering before anything that
    # can. `claim_next` says the same sentence; see REVIEW_ONLY_REFUSAL.
    if review_only_seat(db, agent_id):
        raise ReviewOnlySeat(REVIEW_ONLY_REFUSAL)
    # GRPH-1089. Beside the review-only check, and for the same reason it lives in
    # `claim_next`: this is the write `claim_cluster`'s members and `next_cluster`'s
    # neighbours share. A check that exists only on `claim_next` leaves both open once the
    # bound item has left in_progress — `_holds_bound_item` stops matching when the lease is
    # released, and `open_bound_item` below returns None for review and done. Raised rather
    # than returned as None, for the reason `ReviewOnlySeat` gives: None is "not claimable".
    #
    # Passed the candidate, because the bound item itself is the one claim that must land
    # while it is `next`: registration claims it through here, and so does a seat taking it
    # back after its lease lapsed (GRPH-1101). Refusing that refuses the seat's only job. A
    # different item is the hole the bounce reproduced.
    if reason := bound_only_refusal(db, agent_id, it, lease_seconds=lease_seconds):
        raise BoundOnlySeat(reason)
    if (it.reach or "repo") == "deploy" and held_by_a_seat(db, agent_id):
        # GRPH-832. The reported escape was SELF-CLAIMED, not delegated: the ops item was the
        # highest-scored row in the project, so it sat at the top of every worker's queue and
        # a child took it on its own. A refusal that only guarded `delegate` would have missed
        # the path the incident actually used.
        raise ReachesOutsideTheRepo(
            f"{it.key} is declared `reach=deploy` — it acts on a running system, and you are "
            "a spawned child with a worktree and a shell. Leave it; a person does this one."
        )
    # GRPH-948. A seat bound to one item delivers that item on its own branch. A second claim
    # while the first is open puts two items in one worktree, and from there into one salvage
    # commit and one PR — the reported one carried four items and needed four fix PRs.
    bound = open_bound_item(db, agent_id)
    if bound and bound != it.key:
        raise BoundSeatBusy(
            f"this seat is bound to {bound}, which is not in review or done. One branch "
            f"carries one item: move {bound} to review before claiming {it.key}.")
    scope = seat_scope(db, agent_id)
    if not in_scope(it, scope):
        raise OutOfScope(
            f"{it.key} is not part of {scope}, and this seat was minted for {scope}. "
            f"The wave that provisioned you is scoped; ask it for more work rather than "
            f"taking work it did not choose."
            + ("" if it.prd_id else
               f" ({it.key} carries no PRD at all, so no scoped wave can reach it.)"))
    # PRD-62 S4: held for a runner with headroom. None, like the pin above — not a lost race.
    if routing_svc.held_back(db, it, agent_id):
        return None
    # GRPH-1647. Raised, not None: None is "lost the race" or "not claimable", and a
    # caller that treats a tier refusal as one of those retries or reports the item held.
    # The message names `needs_tier`. An undeclared tier does not raise — see `tier_block`.
    if block := tier_block(db, it, agent_id):
        raise block
    claimed = _try_claim(db, it, agent_id)
    if claimed is not None:
        routing_svc.record_claim(db, claimed, agent_id)
    return claimed


def heartbeat(db: Session, item_id: str, agent_id: str,
              lease_seconds: int = DEFAULT_LEASE_SECONDS) -> Item | None:
    """Extend the lease on a claimed item. Returns the item, or None if the agent isn't the holder.

    Also recomputes area-reservation expiry for this agent and this item (P30 D5).
    `claimed_at` alone left reservations dying at the original `lease_seconds` while
    the worker was still building. The server clock is the one that moves `expires_at`.
    """
    from app.services import fleet as fleet_svc

    item = db.get(Item, keys.resolve_item(db, item_id) or item_id)
    if item is None or item.claimed_by != agent_id:
        return None
    now = utcnow()
    item.claimed_at = now
    fleet_svc.extend_reservations(
        db, agent_id=agent_id, item_id=item.id, now=now, lease_seconds=lease_seconds)
    db.commit()
    db.refresh(item)
    return item


def _record_handback(db: Session, item: Item, agent_id: str, reason: str | None,
                     *, review: bool) -> None:
    """Record a hold handed back UNDECIDED, on the item (GRPH-991).

    This is the control behind "an unreadable revision is not a bounce". A reviewer whose fetch
    of the branch 404s has two verbs, and until now the manifest advertised one of them:
    `bounce`, which returns the item to `next` AND writes `outcome="bounced"` into the builder's
    cell of the preference matrix — so a supervisor that had not published the branch yet was
    charged to the vendor that built the work. GRPH-987's fleet brief tells a reviewer NOT_YET
    instead, but a sentence in a prompt is not a control: the server has to make the
    non-punitive outcome reachable and legible, or the punitive one stays the default.

    Deliberately NOT a `harness.record_review_verdict` value. `_recompute_check` treats every
    verdict that is not `bounced` as a sign-off, so a third verdict in there would certify an
    undecided review as a confirmed one — the absence reading as clean, wearing the clothes of
    the thing that removes it. Nor a `delegation.on_outcome`: an outcome CLOSES the attempt, and
    this attempt has not ended, it has been handed to somebody else.

    Written as `evidence`, not a new column: it is a receipt about the work, which is what that
    field already holds, and it is the first thing the next reviewer reads. `review_takes` is
    left alone on purpose — it counts takes without a verdict, and this is one of them.
    """
    text = (reason or "").strip()
    if not text:
        # Optional, and stays optional. A reviewer that correctly refused an item (its own work,
        # say) has no reason to give, and requiring one would send it back to the only verb that
        # does not ask — `bounce`, the punitive one. The count survives either way.
        return
    detail = f"{'NOT YET' if review else 'RELEASED'} ({agent_id}): {text}"
    if review:
        # GRPH-1830: the head and acceptance this verdict was given on, so the review queue
        # can stop re-issuing an item nobody can move on until one of them changes.
        from app.services import fleet as fleet_svc
        detail += fleet_svc.not_yet_suffix(item)
    item.evidence = append_evidence(item.evidence, [{"kind": "note", "detail": detail}])


def release_refusal(db: Session, item_id: str) -> tuple[str, str]:
    """(message, hint) when `release_item` returned None because the caller holds nothing.

    The message keeps the words ``not the lease holder``. gbfleet classifies a moved lease
    by that phrase, and a reword that drops it turns a non-event into a wave failure.

    What the old hint did not do is name anyone. ``another agent holds it`` reads as a live
    holder whether `claimed_by` is empty, points at a row that is gone, or points at an
    agent the roster already calls offline. Those are different next steps, and the
    reassuring one — someone is on it — is the one a planner takes when the child has exited
    (GRPH-1057).

    The offline word is `fleet.sweep_offline`, the predicate `requeue_offline_items` uses,
    so the hint cannot describe a holder the sweep will release as still working, or the
    reverse. A missing Agent row is not that predicate: the sweep never sees it.
    """
    from app.services import fleet as fleet_svc

    item = db.get(Item, keys.resolve_item(db, item_id) or item_id)
    if item is None:
        return (
            f"not the lease holder for {item_id!r}",
            "no such item; search_items for a valid id",
        )
    label = item.key
    holder = item.claimed_by or ""
    if not holder:
        review = item.review_claimed_by or ""
        if review:
            return (
                f"not the lease holder for {label!r}: no build lease; review held by {review}",
                "release_item hands a review hold back only for the agent that holds it",
            )
        return (
            f"not the lease holder for {label!r}: nobody holds it",
            "claimed_by is empty, so there is no lease to hand back. fleet_status's offline "
            "sweep and retire_wave only release a lease an agent still holds",
        )
    agent = db.get(Agent, holder)
    if agent is None:
        return (
            f"not the lease holder for {label!r}: claimed_by {holder} has no agent row",
            "the offline sweep only releases holders it can find on the roster, so "
            "fleet_status will not clear this. It needs a person to clear claimed_by",
        )
    bound = agent.enrolment_id is not None
    if fleet_svc.sweep_offline(db, agent):
        hint = (
            f"{holder} is offline. fleet_status runs the offline sweep "
            f"(requeue_offline_items), which releases what that agent holds once the "
            f"item lease has lapsed; a lease still inside its window is kept"
        )
        if bound:
            hint += ". A planner force-releases that bound seat with retire_wave"
        return (
            f"not the lease holder for {label!r}: held by {holder}, who is offline",
            hint,
        )
    state = fleet_svc.presence_state(agent)
    if state == "quarantined":
        hint = (
            f"{holder} is quarantined. The offline sweep does not release a quarantined holder"
        )
        if bound:
            hint += ". A planner force-releases the bound seat with retire_wave"
        return (
            f"not the lease holder for {label!r}: held by {holder}, who is quarantined",
            hint,
        )
    hint = f"{holder} is {state} and holds the lease; only that agent can release_item"
    if bound:
        hint += (
            ". A planner force-releases the bound seat with retire_wave, which does not "
            "wait for the holder to go offline"
        )
    return (
        f"not the lease holder for {label!r}: held by {holder} ({state})",
        hint,
    )


def heartbeat_refusal(db: Session, item_id: str) -> tuple[str, str]:
    """(message, hint) when `heartbeat` returned None because the caller holds no lease.

    The old answer was one fixed sentence, "another agent holds the lease", whatever the row
    said. On an item with `claimed_by` empty that is false, and it sent a worker whose lease
    the offline sweep had released home believing somebody else was building (GRPH-2497).
    An empty lease says so and says what clears it. A named holder reuses `release_refusal`,
    which already tells a live holder from an offline or missing one. The words
    ``not the lease holder`` stay: gbfleet classifies a moved lease by them.
    """
    item = db.get(Item, keys.resolve_item(db, item_id) or item_id)
    if item is not None and not item.claimed_by:
        label = item.key
        return (
            f"not the lease holder for {label!r}: no one holds the lease on {label}",
            f"claimed_by is empty (status {item.status}). Claim it again — claim_item on "
            f"{label}, or claim_next — before building further; nobody else is on it",
        )
    return release_refusal(db, item_id)


#: The rule `claim_for_in_progress` refuses under (GRPH-2497).
IN_PROGRESS_HOLDER_RULE = "fleet.in_progress_has_a_holder"
#: The rule `refuse_held_touchpoints` refuses under (GRPH-2497).
TOUCHPOINTS_HELD_RULE = "fleet.touchpoints_respect_held_areas"


def claim_for_in_progress(db: Session, item_id: str, caller: str) -> Item | None:
    """An agent's `update_item(status=in_progress)` on an item nobody holds (GRPH-2497).

    The write used to move the status and claim nothing, so the row read `in_progress` with
    no holder: `_is_claimable` refuses it (not next/backlog, no stale lease), no drain picks
    it up, `heartbeat` refuses it, and a bound_only seat is told its item "left in_progress"
    while the status it reports is in_progress. Either the caller takes the lease, through
    `claim_item` and every gate it carries, or the call is refused before anything is written.

    Returns the claimed item, or None when nothing needed doing (the item already has a
    holder, or does not exist — the update reports that). Raises `Refused` otherwise.
    """
    item = db.get(Item, keys.resolve_item(db, item_id) or item_id)
    if item is None or item.claimed_by:
        return None
    label = item.key
    if item.status in ("next", "backlog"):
        claimed = claim_item(db, item.id, caller)
        if claimed is not None:
            return claimed
        reason = "it is not claimable by you right now (blocked, pinned, held back or not ready)"
    else:
        reason = (f"it is `{item.status}` with no holder, which no claim path takes. Move it "
                  f"to next (update_item status=next), then claim_item on {label}")
    raise Refused(
        409,
        f"{label} has no lease holder, and setting status=in_progress would leave it in "
        f"progress with nobody holding it: {reason}",
        rule_id=IN_PROGRESS_HOLDER_RULE,
        hint="claim_next or claim_item takes the lease and moves the status in one write",
        target=("item", item.id))


def refuse_held_touchpoints(db: Session, item_id: str, caller: str,
                            touchpoints: list | None) -> None:
    """Refuse a touchpoint add that collides with another agent's live reservation (GRPH-2497).

    Only for the caller's OWN claimed item: the areas it is about to edit. The check is the
    one `claim_cluster` makes — `fleet.hard_collide` against active reservations held by other
    agents on other items — so a path a cluster claim could not take, a touchpoint add cannot
    slip in either. Raised before any write, so the claim and the stored list stand as they
    were. Paths already declared on the item are not re-checked.
    """
    from app.services import fleet as fleet_svc

    item = db.get(Item, keys.resolve_item(db, item_id) or item_id)
    if item is None or not caller or item.claimed_by != caller or not touchpoints:
        return
    have = set(item.touchpoints or [])
    new = [t for t in touchpoints if isinstance(t, str) and t.strip() and t not in have]
    if not new:
        return
    hards = fleet_svc.project_hard_areas(db, item.project_id)
    for r in fleet_svc.active_reservations(db, item.project_id):
        if r.agent_id == caller or r.item_id == item.id:
            continue
        overlap = fleet_svc.hard_collide(new, [r.area], hards)
        if overlap:
            other = db.get(Item, r.item_id)
            held = other.key if other is not None else r.item_id
            raise Refused(
                409,
                f"{', '.join(overlap)} is reserved by {r.agent_id} for {held}, so it was not "
                f"added to {item.key}. Your claim on {item.key} stands",
                rule_id=TOUCHPOINTS_HELD_RULE,
                hint=f"wait for {r.agent_id} to deliver or release {held}, or leave that path "
                     "out of this item",
                target=("item", item.id))


def release_item(db: Session, item_id: str, agent_id: str, to_status: str = "next",
                 reason: str | None = None) -> Item | None:
    """Give a claimed item back to the queue. Returns the item, or None if not the holder.

    Also drops the item's area reservations (PRD-17 D-d). They expire lazily anyway, but an
    area held for the rest of a lease that nobody is editing is a cluster the divvy will not
    hand out — so the fleet would idle for up to ten minutes on work that had already stopped.

    `reason` is recorded on the item either way it is handed back, so the argument is never
    silently dropped — see `_record_handback`.
    """
    from app.services import fleet as fleet_svc

    item = db.get(Item, keys.resolve_item(db, item_id) or item_id)
    if item is None:
        return None

    # A REVIEW claim is a hold too, and until now only a worker could hand one back — so a
    # reviewer that correctly refused an item (its own work, say) was stuck holding it for a
    # full lease while `claim_review` handed it the same item on every call (GRPH-429).
    # Releasing whichever hold the caller actually has keeps one release verb instead of two.
    #
    # It returns BEFORE `on_outcome` and before any verdict, which is what makes it the
    # non-punitive path (GRPH-991): the item stays in `review` for the next reviewer and
    # nothing at all is written about its builder.
    if item.review_claimed_by == agent_id and item.claimed_by != agent_id:
        item.review_claimed_by = None
        item.review_claimed_at = None
        _record_handback(db, item, agent_id, reason, review=True)
        db.commit()
        db.refresh(item)
        return item

    if item.claimed_by != agent_id:
        return None
    if to_status == "done":
        # `item.status = to_status` is not `.status = "done"`, so the original ratchet
        # missed this writer (GRPH-543 bounce). Releasing is handing work back, not
        # completing — that is update_item / sign_off.
        raise MissingAttestation(
            f"{item.key} cannot move to done via release_item: `done` needs an "
            "`attestation` receipt naming the adapter, the commit it binds to, and at "
            "least one predicate that passed — written by a key with the `gate` scope "
            "(CI, or a reviewer via sign_off), not by handing the lease back"
        )
    # Asked BEFORE the reservations are released, because releasing them destroys the
    # evidence the guard below needs (GRPH-435).
    reserved = fleet_svc.holds_reservation(db, agent_id=agent_id, item_id=item.id)
    fleet_svc.release_reservations(db, item_id=item.id)
    # An item in `review` has been handed in: the attempt is finished and waits on a verdict.
    # Handing back the build lease afterwards (gbfleet reap at child exit) must not close it as
    # `released` — `on_outcome` keeps the FIRST outcome, so that would pre-empt the `signed_off`
    # / `bounced` the reviewer writes (GRPH-1226). Only unfinished work handed back is released.
    if item.status != "review":
        from app.services import delegation as delegation_svc
        delegation_svc.on_outcome(db, item, "released")
    # AUTHORSHIP IS NOT EARNED BY CLAIMING (GRPH-434). `built_by` is written at claim and never
    # cleared, which is right — releasing a lease must not destroy the record of who made the
    # thing (GRPH-376/377). But an agent that claimed, wrote nothing and handed the item back
    # made nothing, and stamping it anyway had two costs: the item named an author who never
    # opened it, and `independent()` then barred that agent from ever REVIEWING what it
    # declined. With no way to claim a specific item, claim-and-release is the only way to see
    # what the queue holds, so the mechanism punished the only available move.
    #
    # "Wrote nothing" is decided by the clock rather than by judgement: `updated_at` moves on
    # any write to the row, so an untouched item still carries the timestamp it had when the
    # lease was taken. A single substantive write — a status move, touchpoints, evidence —
    # keeps the authorship, which is what the ban needs.
    # ...and `updated_at` is not the whole story (GRPH-435). `claim_cluster` — the primary
    # claim path since GRPH-380 made the all-in-one posture claim through the divvy — records
    # its work as AREA RESERVATIONS, rows carrying this agent and this item, written by the
    # act of taking it. They do not touch `items.updated_at`, so the clock read an untouched
    # item and cleared the authorship of an agent that had demonstrably taken the work. With
    # `built_by` NULL, `independent()` had nothing to refuse and that same agent could sign
    # the item off: a walk around the self-review ban through the ordinary claim path.
    #
    # `heartbeat` and `link_items` also leave `updated_at` alone and are deliberately NOT
    # counted. A heartbeat is about the agent's liveness rather than the item, and linking two
    # items is work but not necessarily work on this one. The reservation is different in
    # kind: the row names this agent and this item and nothing else.
    #
    # A git commit is the third place work hides (GRPH-1116). It does not touch this row, so
    # the clock still says "wrote nothing" after the sha landed, and clearing `built_by` here
    # is what lets the planner who next moves the item to review become the author. The
    # supervisor records the sha once — it may not call `update_item` — and `committed_by`
    # is that note. A note naming a different agent does not save the holder who is leaving.
    if (item.built_by == agent_id and item.claimed_at
            and item.updated_at <= item.claimed_at and not reserved
            and not committed_by(item.evidence, agent_id)):
        item.built_by = None
        from app.services import fleet as fleet_svc
        fleet_svc.record_item_author_keys(db, item)
    # AFTER the authorship decision, never before: a handback note is a write to `evidence`, so
    # it moves `updated_at`, and the test above reads `updated_at` to decide whether this agent
    # wrote anything at all. Recording first would let an agent that claimed, typed a reason and
    # wrote no code keep the authorship — and with `built_by` set, `independent()` bars it from
    # reviewing the item it just handed back (GRPH-434/435).
    # GRPH-3581. The sweep and the drain both release a red or timed-out CI wait through here.
    # The sentence is the rework brief the next builder reads, so it also lands on
    # `bounce_reason`. Any other reason stays a handback only: a release is not a bounce.
    text = (reason or "").strip()
    if text and ci_wait_release_reason(text) and not (item.bounce_reason or "").strip():
        item.bounce_reason = text
    _record_handback(db, item, agent_id, reason, review=False)
    item.claimed_by = None
    item.claimed_at = None
    item.assignee = ""
    if item.status == "in_progress" and to_status in STATUSES:
        item.status = to_status  # done refused above via MissingAttestation
    db.commit()
    db.refresh(item)
    return item
