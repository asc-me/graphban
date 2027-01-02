"""Delegation as a ledger fact (PRD-35): the brief, the record, the requested tier.

A fleet delegates in four harnesses and, before this, recorded it in none of them. The
only trace was `Agent.parent_agent_id`, written when the child registered — so a child that
died before registering left the parent looking idle and the item looking ready. That is
the absence-reads-as-clean class, and this table is the third state for it: `expired`, a
delegation nothing ever claimed.

Three parties, one shape (D1), copied from `propose_allocation` / `assign_role`:

- **The server states.** `brief` is what a delegate must be told, produced from the item.
  It SUGGESTS a lane and a tier and names the evidence (`basis`) for each. It never rates
  the item's difficulty — the only signal the server has is what happened last time.
- **The harness executes.** `delegate` writes what the delegator asked for; the spawn is
  invisible here and nothing pretends otherwise. `lane` and `tier` are REQUIRED with no
  default, because a default is the server choosing (D5).
- **The delegate declares.** At link time the claimant's `capabilities.model` / `.tier`
  are copied beside what was requested. A mismatch is a row, never a refusal (D8).

Linking is lineage-only (D7): a claim by anyone but a declared child of the delegator
closes the delegation as `superseded`. A child is declared two ways, and the row says
which (`linked_by`): `parent`, it registered with `parent_agent_id` because it runs inside
the delegator's turn; or `seat`, it registered on an enrolment the delegator minted, which
is how a SPAWNED process is a child — `register_agent` tells a spawned process not to
declare a parent, because that field feeds review independence and a process is
independent. A stranger's claim is not evidence the child arrived, and a record that said
`claimed` would hide the parent's silence.

States (D9): `open`, `claimed`, `finished`, `expired`, `closed`. `open`/`claimed`/`expired`
are derived from the row and the clock. `closed` and `finished` are STORED, at the event
that produced them (a withdrawal, a stranger's claim, a bounce, a sign-off): a historical
attempt's outcome cannot be reproduced from the item's current state once a later attempt
has moved it, and an `attempts` history that re-derived every row from today's item would
say "signed off" about the attempt that bounced.
"""
# area: fleet
from __future__ import annotations

import contextvars
import copy
import fnmatch
import logging
import re
import threading
import time
from datetime import datetime, timedelta, timezone
from typing import TYPE_CHECKING, Any

from sqlalchemy import func, or_, select
from sqlalchemy.orm import Session

from app.errors import Refused
from app.models import Agent, Delegation, Enrolment, Item, MemoryShard, Project
from app.security import authz
from app.services import harness as harness_svc
from app.services.harness import WINDOW_DAYS

if TYPE_CHECKING:
    from app.services import prioritization

logger = logging.getLogger(__name__)

LANES = ("frontend", "backend", "mixed")
#: Ordered: `cheap < frontier < s` (GRPH-P118). `s` is above frontier — Fable, Sol, high effort.
TIERS = ("cheap", "frontier", "s")
#: What sent a delegation to `s` (GRPH-P118): a frontier attempt that failed, or a planner who
#: asked for it, or repeated red CI at frontier (`red_ci`, GRPH-3210). Never `decider` or `holdout` — the scorer does not choose S, so the savings
#: report (GRPH-P117), which counts those two, never counts an S attempt.
S_BASES = ("escalation", "planner", "red_ci")
#: The tag a planner puts on an item it knows is S-class work (GRPH-P118): its first
#: delegation suggests `s` with basis `planner`, and the tier scorer is not asked.
S_TAG = "tier:s"
#: An attempt at one of these tiers that failed ON THE WORK escalates to `s`.
#: `s` itself is here. A lost lease (`released`), a gbfleet delivery bounce (CI red,
#: conflict with the base, no PR / no commits, stale base), and a block that wrote no
#: commit while a dependency was still open (GRPH-3288) keep the tier that was asked.
#: Owner decision 2026-12-23: S retries are capped at 2 finished unsigned attempts per item.
#: Only attempts that failed on the work count toward that cap (GRPH-2902).
ESCALATES_TO_S = ("frontier", "s")
FAILURE_WORK = "work"
FAILURE_DELIVERY = "delivery"
#: GRPH-3288. A block that wrote no commit while a dependency was still open.
#: Stored on the delegation when the block is written. Re-reading the item's
#: evidence later would count the attempt once a retry commits on the same branch.
#: Not a bounce class: `FAILURE_CLASSES` is what a reviewer may pass, and this
#: value is only written here.
FAILURE_DEPENDENCY = "dependency"
FAILURE_CLASSES = (FAILURE_WORK, FAILURE_DELIVERY)
S_ATTEMPT_CAP = 2
#: Refusal detail key that `gbfleet until` matches as `s_attempt_cap=`.
S_CAP_FIELD = "s_attempt_cap"
#: The one option on the cap wait. Any answer lifts the cap for the attempts it listed.
S_CAP_ALLOW = f"allow {S_ATTEMPT_CAP} more S attempts"
#: GRPH-3210. Red CI verdicts on this many different heads, each naming a failing test, while
#: the item ran at one tier ask for the next tier up. One red head does not.
RED_HEADS_TO_RAISE = 2
#: The basis of that suggestion, stored as `Delegation.tier_basis` when it is followed.
RED_CI_BASIS = "red_ci"
#: The mark gbfleet writes on the first line of a red-CI bounce or hold note, only when a job
#: that ran to its end named a failing test (`gbfleet.until_merge.red_head_mark`). A killed
#: job, a conflict and a third-party check carry no mark, so they never count.
RED_HEAD_MARK = re.compile(r"\[gbfleet red head ([0-9a-f]{7,40}) names a failing test\]")
#: The server's own red-CI bounce (`fleet.bounce_on_red_hold`), whose reason is CI's receipt.
_RED_HOLD_HEAD = re.compile(r"gbfleet CI red: suite_green failed at ([0-9a-f]{7,40}), ")
#: What CI's receipt says when it names the failing tests (`fleet.CI_RED_CAUSE_MARKS`).
_RED_HOLD_NAMES = "first failing tests: "
#: The start of the note gbfleet writes when a later red head reopens the item unbounced.
RED_HOLD_NOTE = "gbfleet.review_ci_red:"
#: GRPH-2778. The drain handed the child a base from before the dependency merged, and
#: the child blocked asking for a re-cut. That is the drain's stale slot, not a failed
#: attempt: it is recorded, and it does not escalate the next tier.
STALE_BASE_OUTCOME = "stale_base"
STATES = ("open", "claimed", "finished", "expired", "closed")
BASES = ("none", "bounced", "blocked", "released", "previous", "fidelity")
CLOSE_REASONS = ("withdrawn", "superseded")
OUTCOMES = ("signed_off", "bounced", "blocked", "released", STALE_BASE_OUTCOME)
CHECKLISTS = ("mcp_tool", "migration", "frontend", "docs")


#: GRPH-2824. The tail of the blocker gbfleet writes when the remote refuses the drain's own
#: token for a finished branch (`gbfleet.until_merge.PUSH_HOLD_MARK`). The work is built and
#: unreviewed, so the attempt has not ended: it stays open for the sign-off or bounce to come.
PUSH_HOLD_MARK = "[gbfleet push hold]"


def push_hold_block(text: str) -> bool:
    """True when a block is the drain's, for a branch its token may not push."""
    return PUSH_HOLD_MARK in (text or "")


def stale_base_block(text: str) -> bool:
    """True when a block says the drain handed the child a base that predates the merge.

    The incident's child wrote that a person had to re-cut the branch from current main.
    "stale base" is the same fact said in the words the acceptance uses. A block about
    the work itself does not match, and still escalates.
    """
    low = " ".join((text or "").lower().split())
    if "stale base" in low or "stale slot" in low:
        return True
    recut = "re-cut" in low or "recut" in low
    return recut and ("current main" in low or "origin/main" in low)
UNDECLARED = "undeclared"

#: D17: the brief's caps. Response size never touches the manifest ceiling.
SUMMARY_MAX = 600
LESSONS_MAX = 5
#: P91 D8: adopted guidance in a brief. Each entry is capped by its filing (`TEXT_MAX`).
GUIDANCE_MAX = 3
NOTE_MAX = 200
#: PRD-38 D10 / PRD-41 D15: `measured_for_lane` plus `capabilities` stay inside this
#: serialised bound. A result payload that grows quietly costs every spawn's context.
MEASURED_FOR_LANE_MAX = 4
BRIEF_MEASURED_BOUND = 400
LAYERS = ("project", "org", "platform", "prior")
#: D19: the board carries everything open plus this many closed/finished/expired per
#: delegator, inside the feed's retention window. Older history is on the item.
BOARD_CLOSED_MAX = 10


class DelegationRefused(Exception):
    """A `delegate` call the server will not write. `code` is the MCP error class."""

    def __init__(self, message: str, *, code: str = "conflict", hint: str | None = None,
                 detail: dict | None = None) -> None:
        super().__init__(message)
        self.code = code
        self.hint = hint
        self.detail = detail or {}


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _aware(dt: datetime | None) -> datetime | None:
    if dt is None:
        return None
    return dt.replace(tzinfo=timezone.utc) if dt.tzinfo is None else dt


# ---- the suggestions (D5, D6) ---------------------------------------------------------------

#: GRPH-1496: the path classes the lane and the task class read, as globs. The defaults are
#: Graphban's own layout, so a project that never sets `plan.path_classes` reads what it always
#: did. `*` matches across `/` (fnmatch), so `*alembic/versions*` is the old substring test.
PATH_CLASSES_DEFAULT: dict[str, list[str]] = {
    "frontend": ["web", "web/**"],
    "migration": ["*alembic/versions*", "*models/__init__*", "*app/models/*"],
    "mcp_tool": ["*mcp_server.py"],
    "docs": ["*.md", "docs/**"],
}


def _glob_match(path: str, glob: str) -> bool:
    return fnmatch.fnmatchcase(path, glob.replace("**", "*"))


def _first_glob(path: str, globs: list[str]) -> str | None:
    return next((g for g in globs if _glob_match(path, g)), None)


def _norm(path: str) -> str:
    return path.strip().lstrip("./")


def _classes(classes: dict | None) -> dict[str, list[str]]:
    out = {k: list(v) for k, v in PATH_CLASSES_DEFAULT.items()}
    for k, v in (classes or {}).items():
        if k in out and isinstance(v, list):
            out[k] = [g for g in v if isinstance(g, str)]
    return out


def lane_for(touchpoints: list | None, classes: dict | None = None) -> dict:
    """Lane from touchpoints only (D6): a path in the `frontend` class alone is `frontend`;
    anything else is `backend`; both is `mixed`. `basis` names the paths that decided it — for
    `mixed`, all of them, because either half alone would have given a different answer.
    `matched` names the frontend globs that matched (GRPH-1496)."""
    globs = _classes(classes)["frontend"]
    paths = [t for t in (touchpoints or []) if isinstance(t, str) and t.strip()]
    hits = {p: _first_glob(_norm(p), globs) for p in paths}
    web = [p for p in paths if hits[p]]
    other = [p for p in paths if not hits[p]]
    matched = list(dict.fromkeys(hits[p] for p in web))
    if web and other:
        return {"value": "mixed", "basis": web + other, "matched": matched}
    if web:
        return {"value": "frontend", "basis": web, "matched": matched}
    return {"value": "backend", "basis": other, "matched": []}


def checklist_match(touchpoints: list | None, classes: dict | None = None
                    ) -> tuple[str | None, list[str]]:
    """The AGENTS.md task class and the globs that matched it (GRPH-1496). `(None, [])` when
    nothing matches — the brief says so rather than guessing a class."""
    cls = _classes(classes)
    paths = [t for t in (touchpoints or []) if isinstance(t, str)]
    for name in ("migration", "mcp_tool"):
        hits = [g for g in (_first_glob(p, cls[name]) for p in paths) if g]
        if hits:
            return name, list(dict.fromkeys(hits))
    if paths:
        fe = [_first_glob(_norm(p), cls["frontend"]) for p in paths]
        if all(fe):
            return "frontend", list(dict.fromkeys(fe))
        docs = [_first_glob(p, cls["docs"]) for p in paths]
        if all(docs):
            return "docs", list(dict.fromkeys(docs))
    return None, []


def checklist_for(touchpoints: list | None, classes: dict | None = None) -> str | None:
    """Which AGENTS.md task class the item falls under, from its touchpoints."""
    return checklist_match(touchpoints, classes)[0]


def _fleet():
    from app.services import fleet as fleet_svc  # fleet imports this module
    return fleet_svc


#: GRPH-P105 D3: the share of first delegations the decider would send to `frontier` that
#: still ask `cheap`, so cheap outcomes keep being labelled for recalibration.
HOLDOUT_PERCENT = 10
TIER_JOB = "delegation.tier"
TIER_QUESTION_KEY = "first_attempt"


def _tier_questions() -> list:
    from app.providers import noul

    return [noul(
        TIER_QUESTION_KEY,
        "a cheap-tier child's first attempt on this item will be signed off",
        true="a cheap-tier child's first attempt is signed off",
        false="a cheap-tier child's first attempt is bounced, released or blocked",
    )]


def _tier_state(db: Session, item: Item, *, scorer_cheap_model: str | None = None) -> dict:
    """D3's state: the item as stored now — nothing averaged, nothing from an estimate.

    A tier scorer's state (GRPH-P107 D3) carries the item's own kind, fidelity, tags, PRD and
    line membership, project and the cheap model too; a head's state is unchanged."""
    from app.services import harness, rule_toggles

    classes = rule_toggles.path_classes(db, item.project_id)
    touchpoints = [t for t in (item.touchpoints or []) if isinstance(t, str) and t.strip()]
    state = {
        "title": item.title or "",
        "description": item.description or "",
        "touchpoints": list(item.touchpoints or []),
        "task_class": harness.task_class(item, db),
        "lane": lane_for(touchpoints, classes)["value"],
        "size_band": harness.size_band(item),
        "effort": int(item.effort or 0),
    }
    if scorer_cheap_model is not None:
        state.update({
            "kind": item.kind or "", "fidelity": item.fidelity or "",
            "tags": list(item.tags or []), "prd": bool(item.prd_id),
            "line": bool(item.line_id), "project": item.project_id or "",
            "cheap_model": scorer_cheap_model,
        })
    return state


def in_holdout(item_key: str) -> bool:
    """Stable per item: a hash of its permanent key, never of anything that changes."""
    import hashlib

    digest = hashlib.sha256((item_key or "").encode("utf-8")).digest()
    return int.from_bytes(digest[:4], "big") % 100 < HOLDOUT_PERCENT


def _cheap_models(db: Session, project_id: str | None) -> set[str]:
    from app.services import fleet_matrix

    return fleet_matrix.models_for_tier(db, project_id, "cheap")


#: Seconds spent in the named phases of the brief currently being built.
#: None unless `get_item_details` is timing that one call (GRPH-2639). A caller
#: outside that window records nothing.
brief_phases: contextvars.ContextVar[dict | None] = contextvars.ContextVar(
    "brief_phases", default=None)


class _brief_phase:
    """Add this block's wall time onto `brief_phases[name]`, when a timer is set."""

    def __init__(self, name: str) -> None:
        self.name = name
        self.started = 0.0

    def __enter__(self) -> "_brief_phase":
        self.started = time.perf_counter()
        return self

    def __exit__(self, *_exc: object) -> bool:
        phases = brief_phases.get()
        if phases is not None:
            phases[self.name] = phases.get(self.name, 0.0) + (time.perf_counter() - self.started)
        return False


#: GRPH-2796. How long a brief goes without asking again after the decider failed on this
#: item in this state. `decide_stored` keeps every ANSWER, abstentions included, for good, keyed
#: on the head and the item's state; a failure stores nothing, so each brief of the item
#: waited out the same timeout. Short, because a decider that comes back should be used.
DECIDER_FAILURE_HOLD_S = 60.0
_decider_failures: dict[tuple[str, str, str], float] = {}


def _decider_tier(db: Session, item: Item) -> dict | None:
    """The `delegation.tier` decider's suggestion for a first delegation, or None.

    None means "today's rule": no decider, an ungated or uncalibrated head, a tier map whose
    cheap model is not the one the head was calibrated against (D4), an unreachable decider,
    or an answer inside the abstain band. Every one of those is stored or silent, never an
    error to the caller (G5)."""
    from app.providers import llm_meter
    from app.services import platform as platform_svc

    try:
        resolved = platform_svc.resolve_decider(db, item.project_id, TIER_JOB)
        if not platform_svc.decider_gate_passed(resolved):
            return None
        cfg = resolved.role_config or {}
        calibrated = cfg.get("cheap_model")
        if not calibrated or calibrated not in _cheap_models(db, item.project_id):
            return None
        thresholds = cfg.get("thresholds") or {}
        accept, reject = thresholds.get("accept"), thresholds.get("reject")
        if accept is None or reject is None:
            return None
        state = _tier_state(
            db, item, scorer_cheap_model=calibrated if resolved.provider_id == "tier_scorer"
            else None)
        asked = (item.id, resolved.model or "", platform_svc.decider_state_hash(state))
        if _decider_failed_recently(asked):
            return None
        try:
            with llm_meter.llm_context(feature=TIER_JOB, project_id=item.project_id or ""):
                row, reused = platform_svc.decide_stored(
                    db, resolved, TIER_JOB, state, _tier_questions(),
                    abstains=lambda a: not (
                        a.get(TIER_QUESTION_KEY, {}).get("value") is not None
                        and (float(a[TIER_QUESTION_KEY]["value"]) >= accept
                             or float(a[TIER_QUESTION_KEY]["value"]) <= reject)))
        except Exception:
            with _measured_cache_lock:
                _decider_failures[asked] = _cache_clock()
            raise
        if not reused:
            db.commit()
        if row.abstained:
            return None
        p = float(row.answer[TIER_QUESTION_KEY]["value"])
    except Exception:  # noqa: BLE001 — a decider outage must not fail a brief
        logger.exception("tier decider failed for %s", getattr(item, "key", "?"))
        return None
    head = resolved.model or ""
    if p >= accept:
        return {"value": "cheap", "basis": "decider", "probability": p, "head": head}
    if in_holdout(item.key):
        return {"value": "cheap", "basis": "holdout", "probability": p, "head": head}
    return {"value": "frontier", "basis": "decider", "probability": p, "head": head}


def _decider_failed_recently(asked: tuple[str, str, str]) -> bool:
    """Whether the decider failed on `asked` inside the hold. Lapsed entries are dropped here,
    so the dict holds one minute of failures and not one per item ever read."""
    now = _cache_clock()
    with _measured_cache_lock:
        for key in [k for k, at in _decider_failures.items()
                    if now - at >= DECIDER_FAILURE_HOLD_S]:
            del _decider_failures[key]
        return asked in _decider_failures


def red_heads(text: str) -> set[str]:
    """The heads a red-CI record says failed a NAMED test, as 12-digit prefixes (GRPH-3210).

    Only the first line is read. gbfleet writes the mark there and the tests' own output on
    the lines after it, so a log that prints a mark cannot add a head."""
    first = (text or "").split("\n", 1)[0]
    heads = {h[:12] for h in RED_HEAD_MARK.findall(first)}
    held = _RED_HOLD_HEAD.search(first)
    if held and _RED_HOLD_NAMES in first:
        heads.add(held.group(1)[:12])
    return heads


def _red_heads_at_tier(db: Session, item: Item, previous: Delegation) -> set[str]:
    """Distinct red heads recorded since the item started running at `previous`'s tier.

    An attempt at another tier ends the run, so the reds that raised the tier are not counted
    again at the new one. A delegation nobody claimed built nothing and is passed over."""
    heads: set[str] = set()
    for row in reversed(attempts_for(db, item)):
        if not row.agent_id:
            continue
        if row.requested_tier != previous.requested_tier:
            break
        heads |= red_heads(row.bounce_reason)
    return heads


def _first_delegation_tier_basis(db: Session, item: Item,
                                 tier: str) -> tuple[str | None, str | None]:
    """(basis, head): `decider` or `holdout` when this is the item's first delegation ever and the tier the
    delegator asked is the one the `delegation.tier` decider suggested (D3); else None.

    Recorded so recalibration can tell a cheap outcome the decider chose (never a label) from
    a held-out one or one chosen by today's rule. A delegator who overrode the suggestion
    chose the tier themselves, so the decider did not route it. The answer store makes this a
    lookup, not a second decide, when the brief already asked. `head` is the scorer head that
    routed it (GRPH-2315); (None, None) when the decider did not route it.

    A later delegation records `red_ci` when it follows the brief's raise for repeated red CI
    (GRPH-3210). An `s` delegation always records a basis, one of `S_BASES` (GRPH-P118), and
    never `decider` or `holdout`: the scorer does not choose S."""
    if tier == "s":
        return _s_tier_basis(db, item), None
    if db.scalar(select(Delegation.id).where(Delegation.item_id == item.id).limit(1)):
        return (RED_CI_BASIS if _raised_by_red_ci(db, item, tier) else None), None
    suggested = tier_for(None, _fleet().bounce_needs_tier(item), db=db, item=item)
    if suggested.get("basis") in ("decider", "holdout") and suggested.get("value") == tier:
        return suggested["basis"], (suggested.get("head") or None)
    return None, None


def _s_tier_basis(db: Session, item: Item) -> str:
    """`escalation` when the item's latest FINISHED attempt was a frontier or S one that
    failed on the work (a reviewer bounce or a block); `red_ci` when repeated red CI at
    frontier is what the brief raised it for (GRPH-3210); else `planner` — whoever asked for S
    without that history chose it (GRPH-P118). A lost lease and a delivery bounce are not
    work failures (GRPH-2786). Rows with no outcome (withdrawn, superseded, expired, open)
    taught nothing, so a re-delegation after a withdraw still reads the failure behind it."""
    last = db.scalars(select(Delegation).where(
        Delegation.item_id == item.id,
        Delegation.outcome.is_not(None),
        # A stale-base block taught nothing about the work (GRPH-2778). The failure
        # behind it, if there is one, is still what escalates.
        Delegation.outcome != STALE_BASE_OUTCOME,
    ).order_by(Delegation.created_at.desc(), Delegation.id.desc()).limit(1)).first()
    if last is not None and last.requested_tier in ESCALATES_TO_S and _work_failure(last, db, item):
        return "escalation"
    if _raised_by_red_ci(db, item, "s"):
        return RED_CI_BASIS
    return "planner"


def _raised_by_red_ci(db: Session, item: Item, tier: str) -> bool:
    """Whether the brief suggests `tier` for this item because of repeated red CI."""
    history = attempts_for(db, item)
    if not history:
        return False
    suggested = tier_for(history[-1], _fleet().bounce_needs_tier(item), db=db, item=item)
    return suggested["value"] == tier and suggested["basis"] == RED_CI_BASIS


def marked_s(item: Item | None) -> bool:
    """Whether a planner marked this item S-class with the `tier:s` tag (GRPH-P118)."""
    if item is None:
        return False
    return any(isinstance(t, str) and t.strip().lower() == S_TAG for t in (item.tags or []))


def tier_for(previous: Delegation | None, needs: str | None = None, *,
             db: Session | None = None, item: Item | None = None) -> dict:
    """The suggestion, with its evidence. `none` when there is no history — cheap first.
    With `db` and `item`, an item with no previous delegation asks the `delegation.tier`
    decider (GRPH-P105 D3) after `needs` and the failure rule, and before the default.
    A prior work failure (a reviewer bounce or a block on the work) suggests one tier up.
    A lost lease, a delivery bounce, a stale-base block, a block whose stored
    `failure_class` is `dependency` (wrote no commit while a dependency was still
    open — GRPH-3288, recorded when the block was written), and any other prior attempt
    (withdrawn, superseded, expired) suggest what was asked last time, unless CI was red on
    `RED_HEADS_TO_RAISE` different heads at that tier, each naming a failing test: then one
    tier up, basis `red_ci`, with the heads in `red_heads` (GRPH-3210). `s` has no tier up.

    `needs` is the tier the last bounce NAMED (GRPH-933). It outranks every inference, and its
    basis is `needs_tier` so a harness can tell a reviewer's statement from a suggestion.

    GRPH-2786: a work failure at `frontier` or `s` suggests `s` with basis `escalation` (a
    cheap work failure still suggests `frontier`). A lost lease, a delivery bounce, a
    stale-base block, and a dependency-only block suggest the same tier, basis `previous`.
    S retries are capped at 2.
    An item a planner tagged `tier:s` starts at `s` with basis `planner`, and the decider
    is never asked for it."""
    if needs:
        return {"value": needs, "basis": "needs_tier"}
    if previous is None:
        if marked_s(item):
            return {"value": "s", "basis": "planner"}
        if db is not None and item is not None:
            with _brief_phase("decider"):
                suggested = _decider_tier(db, item)
            if suggested is not None:
                return suggested
        return {"value": "cheap", "basis": "none"}
    if _work_failure(previous, db, item):
        if previous.requested_tier in ESCALATES_TO_S:
            return {"value": "s", "basis": "escalation"}
        return {"value": "frontier", "basis": previous.outcome}
    # The rest say nothing about the work on their own: the drain's stale cut, a crash or a
    # handed-back lease (GRPH-2786), a delivery bounce (the stored class, not the reason
    # prose), a withdrawn or expired spawn. Same tier again, unless red CI keeps naming tests.
    if db is not None and item is not None and previous.requested_tier in TIERS[:-1]:
        heads = _red_heads_at_tier(db, item, previous)
        if len(heads) >= RED_HEADS_TO_RAISE:
            return {"value": TIERS[TIERS.index(previous.requested_tier) + 1],
                    "basis": RED_CI_BASIS, "red_heads": sorted(heads)}
    return {"value": previous.requested_tier, "basis": "previous"}


#: GRPH-2913. The lanes whose high-fidelity work does not start cheap.
FIDELITY_FLOOR_LANES = frozenset({"frontend"})


def fidelity_floor(suggested: dict, lane: str | None, item: Item | None) -> dict:
    """Raise a default `cheap` to `frontier` for a first-attempt high-fidelity frontend item.

    GRPH-2913. High-fidelity screen items built cheap passed review and did not match their
    design; rebuilt on frontier they did. Only the default (`basis: none`, no history and no
    decider answer) is raised, with basis `fidelity`, so the brief says which rule set the
    tier. A bounce's `needs_tier`, a planner's `tier:s`, the decider, and every later
    attempt keep their own suggestion and basis."""
    if (item is not None and (item.fidelity or "") == "high" and lane in FIDELITY_FLOOR_LANES
            and suggested.get("basis") == "none" and suggested.get("value") == "cheap"):
        return {**suggested, "value": "frontier", "basis": "fidelity"}
    return suggested


def _dependency_only_block(db: Session, item: Item, row: Delegation) -> bool:
    """GRPH-3288. Whether THIS block, at `row.finished_at`, wrote no commit while a
    dependency was still open.

    Called when the outcome is written (`on_outcome`), and the answer is stored as
    `failure_class=dependency`. A later read trusts that field. Re-running this against
    the item's evidence as it stands now would see a retry's commit and count the
    earlier block (the acceptance-3 bounce).

    The child found the work unbuildable because another item had not merged, recorded the
    dependency and blocked without changing code. Nothing about that attempt says the tier
    was too low — the same exemption the stale-base block has (GRPH-2778).

    "Wrote no commit" is the ledger's own reading of the evidence present now, which at
    the transition is the evidence present then: the branch was cut from the base and
    nothing yet says it got a commit (`items.cut_without_work`). Without that receipt the
    ledger cannot establish an empty branch, so the block is not exempted. A dependency
    counts as open at the attempt's end when it is not done, or its `done_at` falls
    after the attempt's `finished_at` (the dependency merged minutes later). A dependency
    already done when the attempt ended does not exempt it."""
    from app.models import Link
    from app.services import items as items_svc

    branch = (item.branch or "").strip()
    if not branch or not items_svc.cut_without_work(item.evidence, branch):
        return False
    ended = _aware(row.finished_at)
    dep_ids = db.scalars(select(Link.b).where(
        Link.type == "dependency", Link.a == item.id)).all()
    for dep_id in dep_ids:
        if dep_id == item.id:
            continue
        dep = db.get(Item, dep_id)
        if dep is None:
            continue
        done_at = _aware(dep.done_at)
        if done_at is None or (ended is not None and done_at > ended):
            return True
    return False


def _work_failure(row: Delegation, db: Session | None = None,
                  item: Item | None = None) -> bool:
    """True when this finished attempt failed on the work, so the next tier may escalate.

    A dependency-only block is not a work failure (GRPH-3288). That fact is the
    `failure_class` stored when the block was written, not a fresh read of the item:
    the item's evidence later gains the next attempt's commit, and reading it again
    would count the exempt block. `db` and `item` stay on the signature because every
    caller passes them; the classification no longer consults them.
    """
    del db, item
    if row.outcome == "blocked":
        return row.failure_class != FAILURE_DEPENDENCY
    if row.outcome == "bounced":
        return row.failure_class != FAILURE_DELIVERY
    return False


# ---- state (D9) ----------------------------------------------------------------------------

def state(row: Delegation, *, now: datetime | None = None) -> str:
    if row.closed_reason:
        return "closed"
    if row.outcome:
        return "finished"
    if row.agent_id:
        return "claimed"
    now = now or _now()
    created = _aware(row.created_at) or now
    if created + timedelta(seconds=int(row.lease_seconds or 0)) <= now:
        return "expired"
    return "open"


def _is_open(row: Delegation, *, now: datetime) -> bool:
    return state(row, now=now) == "open"


def _unlinked(row: Delegation) -> bool:
    """Open or expired: nothing has claimed it and nothing has closed it."""
    return not row.agent_id and not row.closed_reason and not row.outcome


def _declared(agent: Agent | None) -> tuple[str | None, str | None]:
    caps = (agent.capabilities or {}) if agent is not None else {}
    model = caps.get("model")
    tier = caps.get("tier")
    return (model if isinstance(model, str) and model else None,
            tier if isinstance(tier, str) and tier else None)


def row_dict(row: Delegation, *, item_key: str | None = None,
             now: datetime | None = None) -> dict:
    now = now or _now()
    st = state(row, now=now)
    created = _aware(row.created_at)
    declared_tier = row.declared_tier
    if row.agent_id and not declared_tier:
        declared_tier = UNDECLARED
    out: dict[str, Any] = {
        "id": row.id,
        "item": item_key or row.item_id,
        "state": st,
        "lane": row.lane,
        "requested_tier": row.requested_tier,
        "declared_tier": declared_tier,
        "declared_model": row.declared_model,
        # Only a declared tier can match or mismatch; `undeclared` is neither (D8).
        "mismatch": bool(row.agent_id and row.declared_tier
                         and row.declared_tier != row.requested_tier),
        "delegated_by": row.delegated_by,
        "agent_id": row.agent_id,
        "linked_by": row.linked_by,
        "outcome": row.outcome,
        "failure_class": row.failure_class,
        "bounce_reason": row.bounce_reason or "",
        "closed_reason": row.closed_reason,
        "closed_by": row.closed_by,
        "note": row.note or "",
        "capabilities_at_delegate": list(row.capabilities_at_delegate or []) or None,
        "created_at": created.isoformat() if created else None,
        "claimed_at": _aware(row.claimed_at).isoformat() if row.claimed_at else None,
        "age_seconds": max(0, int((now - created).total_seconds())) if created else None,
    }
    return out


# ---- the brief (D2) ------------------------------------------------------------------------

def _summary(description: str) -> str:
    text = (description or "").strip()
    first = text.split("\n\n", 1)[0].strip()
    return first[:SUMMARY_MAX]


def attempts_for(db: Session, item: Item) -> list[Delegation]:
    """Every delegation on the item that is no longer open, oldest first."""
    rows = db.scalars(select(Delegation).where(Delegation.item_id == item.id)
                      .order_by(Delegation.created_at, Delegation.id)).all()
    now = _now()
    return [r for r in rows if not _is_open(r, now=now)]


def _attempt(row: Delegation) -> dict:
    return {
        "requested_tier": row.requested_tier,
        "declared_model": row.declared_model,
        "declared_tier": (row.declared_tier or (UNDECLARED if row.agent_id else None)),
        "outcome": row.outcome,
        "state": state(row),
        "failure_class": row.failure_class,
        "bounce_reason": row.bounce_reason or "",
        # GRPH-3731: whether the text this attempt's child was sent is kept. The text itself
        # is read through `agent_instructions.for_delegation`.
        "instructions_recorded": bool(row.instructions_hash),
    }


def _pinned(item: Item) -> dict | None:
    from app.services import fleet as fleet_svc

    holder = fleet_svc.bounce_pin_holder(item)
    if holder is None:
        return None
    until = _aware(item.bounce_pinned_until)
    return {"to": holder, "until": until.isoformat() if until else None}


_TEST_SCOPE_BRIEF = {
    "agent_full": "run the full suites (both DB engines, frontend, fleet as touched) and record "
                  "them as receipts; the PR's CI is not required. A reviewer checks those "
                  "receipts.",
    "agent_and_pr": "run the full suites (both DB engines, frontend, fleet as touched); the "
                    "PR's CI runs them again and both are needed.",
    "agent_targeted": "run only the tests you wrote or changed, the module's existing tests and "
                      "the sabotage check; the PR's CI runs the full suites and its "
                      "`suite_green` on the head is the proof. A reviewer need not rerun them.",
}

# GRPH-1708. Named beside the test-scope line, not inside it — the modes share a prefix but
# only targeted and and_pr delegate CI proof to the supervisor.
_CI_HANDOFF_LINE = (
    "The supervisor opens the PR after you push; CI's `suite_green` is the Postgres proof. "
    "A missing local Postgres or `gh` is not a blocker."
)

_SCOPES_WITH_CI_HANDOFF = frozenset({"agent_targeted", "agent_and_pr"})


#: Stands in for `test_scope` in `_text` while `build.test_scope` is observing (GRPH-1778).
OBSERVING_NOTE = "observing"


def test_scope_line(mode: str, engines: list[str] | None = None) -> str:
    """GRPH-1405: one line naming the project's test-scope mode and what it asks of this
    builder or reviewer. Under `agent_full` it names the engines (GRPH-1429)."""
    line = f"Test scope: {mode} — {_TEST_SCOPE_BRIEF[mode]}"
    if mode == "agent_full" and engines:
        line += f" Engines: {', '.join(engines)}."
    return line


# GRPH-2641. Appended to every mode, so the mode still decides a code defect in the
# item's files. An operational problem the agent works around by hand (a read-only
# deploy key, a refused merge, a doctor message, a missing docs step) is filed too,
# or the next user hits it. Each mode carries its own copy: dropping it from one
# mode must leave the others intact.
_USER_COULD_HIT = (
    "A problem you work around while building (tooling, config, credentials, drains, docs) "
    "that a user could also hit is filed as a bug, even after a hand fix, naming what failed, "
    "why nothing surfaced it, and what check would have; a problem in Graphban itself goes "
    "upstream with `report_graphban_issue`, one this project's users could hit is filed in "
    "this project."
)

_FOUND_BUG_BRIEF = {
    "fix_in_build": "a bug in the files of this item is fixed on this item; a bug outside them "
                    "is a ticket. " + _USER_COULD_HIT,
    "file_ticket": "a bug found during the work is a new ticket, including a bug in this "
                   "item's files. " + _USER_COULD_HIT,
}


FIX_EXITS_LINE = (
    "Filing a fix: a defect has three exits — fix it on the item you hold (only when the "
    "found-bug mode is fix_in_build); file a blocking fix on the PRD (create_item kind=fix, "
    "prd_id, blocks=<an item on that PRD>; filing it releases that item to blocked if you "
    "hold it); or file a fix on the line (create_item kind=fix, line_id from "
    "get_context.maintenance_line.id). Scope is required: a fix with neither prd_id nor "
    "line_id is refused."
)


def found_bug_line(mode: str) -> str:
    """GRPH-1682: one line naming the project's found-bug mode."""
    return f"Found bug: {mode} — {_FOUND_BUG_BRIEF[mode]}"


def _text(item: Item, *, summary: str, touchpoints: list[str], blocked_by: list[str],
          checklist: str | None, lessons: list[dict], previous: dict | None,
          attempts: list[dict], test_scope: str | None = None,
          test_engines: list[str] | None = None,
          checklist_matched: list[str] | None = None, found_bug: str | None = None,
          answered: list[dict] | None = None, guidance: list[dict] | None = None,
          contract: dict | None = None, recheck: dict | None = None,
          specs: list[dict] | None = None) -> str:
    """Prose for a spawn prompt, derived from the fields and nothing else (D16). Deliberately
    excludes the lane and tier suggestions so a pasted brief cannot become the default."""
    lines = [f"Item {item.key}: {item.title}"]
    if summary:
        lines.append(summary)
    if touchpoints:
        lines.append("Touchpoints: " + ", ".join(touchpoints))
    else:
        lines.append("Touchpoints: none recorded")
    if blocked_by:
        lines.append("Blocked by: " + ", ".join(blocked_by))
    if checklist:
        basis = f"matched {', '.join(checklist_matched)}; " if checklist_matched else ""
        lines.append(f"Task class: {checklist} ({basis}follow that checklist in AGENTS.md)")
    if lessons:
        lines.append("Lessons: " + " | ".join(f"{l['id']}: {l['text']}" for l in lessons))
    if previous:
        prev = (f"Previous attempt: requested {previous['requested_tier']}, "
                f"declared {previous['declared_model'] or UNDECLARED}, "
                f"outcome {previous['outcome'] or previous['state']}")
        if previous.get("bounce_reason"):
            prev += f" — {previous['bounce_reason']}"
        lines.append(prev)
    # GRPH-1031. Standing, not a suggestion: the child used to refuse the item's own
    # earlier branch as foreign and rebuild from the base. Named here because the
    # instruction file is the other half, and a brief that never said so was how the
    # planner note was ignored.
    bounced_on = (item.branch or "").strip()
    if (item.bounce_reason or "").strip() and bounced_on:
        lines.append(_standing(item, bounced_on))
    for a in answered or []:
        if a.get("unanswered"):
            lines.append(f"Open question: {a['wait']} ({a['question']}) was closed with no "
                         "stored answer, so that question is still open.")
        else:
            lines.append(f"Answered {a['wait']}: {a['question']} -> {a['answer']}"
                         f" ({_answer_source_text(a)})")
    for g in guidance or []:
        lines.append(f"Guidance ({g['label']}, advisory): {g['text']}")
    if test_scope == OBSERVING_NOTE:
        # GRPH-1778: an observing brief-read rule is stated, not applied, and measures nothing.
        lines.append("Test scope: observing, not applied — the project is trying this rule "
                     "out; follow the default test scope. Nothing is measured for it.")
        lines.append(_CI_HANDOFF_LINE)
    elif test_scope:
        lines.append(test_scope_line(test_scope, test_engines))
        if test_scope in _SCOPES_WITH_CI_HANDOFF:
            lines.append(_CI_HANDOFF_LINE)
    if found_bug:
        lines.append(found_bug_line(found_bug))
    if contract is not None:
        # A filed item always says what the link's contract is. Omitting the
        # line would read as "there is no contract" when nobody looked.
        body = (contract.get("body") or "").strip() if contract.get("attached") else ""
        if body:
            lines.append("Contract:\n" + body)
        else:
            lines.append("Contract: " + (contract.get("reason") or "the link carries no contract"))
    if recheck is not None:
        # GRPH-2843. An item in review after a conflicted rebase: which hunks the
        # resolution changed, on which head, and the receipt's text with the diff.
        lines.append(recheck["text"])
        if recheck.get("detail"):
            lines.append(recheck["detail"])
    if specs:
        # GRPH-3263: the spawn text is what a builder is handed.
        bits = [f"{s['slug']} {s['base'] or 'none'} -> {s['version']}" for s in specs]
        lines.append("Specs this PRD changes: " + "; ".join(bits))
    lines.append(FIX_EXITS_LINE)
    if len(attempts) > 1:
        lines.append(f"Attempts so far: {len(attempts)}")
    return "\n".join(lines)


def _standing(item: Item, branch: str) -> str:
    """Where a bounced item's own prior work is (GRPH-1031, GRPH-2959).

    The item's `branch` is the last one a child registered. A rework cut from the base
    registers an empty one, and calling that the prior work sent the child to build on
    nothing. When the supervisor's own notes say the branch is empty, the branch and the
    commit an earlier attempt left are named instead.
    """
    from app.services import items as items_svc

    earlier = [(b, sha) for _i, b, sha in items_svc.branch_heads(item.evidence) if b != branch]
    if not earlier or not items_svc.cut_without_work(item.evidence, branch):
        return (f"Standing: `{branch}` is this item's own prior work after a bounce. "
                "Resume from that head (merged with the base). Do not refuse to merge it "
                "and do not rebuild from the base.")
    if "start over" in (item.bounce_reason or "").lower():
        return (f"Standing: `{branch}` was cut fresh from the base because the bounce says "
                "to start over. It carries none of the earlier attempt.")
    name, sha = earlier[-1]
    return (f"Standing: `{branch}` was cut from the base and holds none of this item's work. "
            f"The item's own prior work after a bounce is `{name}` at {sha}. Merge that "
            "commit into your branch first. Do not refuse to merge it and do not rebuild "
            "from the base.")


_SOURCE_QUOTE_MAX = 120


def _answer_source_text(a: dict) -> str:
    """Where an answered decision came from, for the brief text. An agent answer names its
    source kind, ref and quote (truncated); a person's answer names the user."""
    by = a.get("by") if isinstance(a.get("by"), dict) else {}
    src = a.get("source") if isinstance(a.get("source"), dict) else {}
    if by.get("agent") or src:
        parts = [f"source: {src.get('kind') or 'unknown'}"]
        if src.get("ref"):
            parts.append(str(src["ref"]))
        quote = str(src.get("quote") or "").strip()
        if len(quote) > _SOURCE_QUOTE_MAX:
            quote = quote[:_SOURCE_QUOTE_MAX].rstrip() + "…"
        text = " ".join(parts)
        return f'{text}, "{quote}"' if quote else text
    return f"answered by {by.get('user') or 'a person'} in Triage"


def answered_decisions(ctx: prioritization.Context, item: Item) -> list[dict]:
    """P75 D5: each `wait:decision` this item depends on that has a stored answer. A done wait
    with no stored answer reads `unanswered`: that question is still open. `ctx` is the brief's,
    which has already read the item's dependencies."""
    out: list[dict] = []
    for wid in dict.fromkeys(ctx.deps.get(item.id, [])):
        w = ctx.item(wid)
        if w is None or not w.decision or "wait:decision" not in {
                str(t).lower() for t in w.tags or []}:
            continue
        ans = w.decision.get("answer")
        q = w.decision.get("question", "")
        if ans:
            by = ans.get("by")
            if not isinstance(by, dict):
                by = {"user": by or ""}
            out.append({"wait": w.key, "question": q,
                        "answer": ans.get("text") or ans.get("choice") or "",
                        "by": by, "source": ans.get("source") or {}, "at": ans.get("at")})
        elif w.status == "done":
            out.append({"wait": w.key, "question": q, "unanswered": True,
                        "note": "this question is still open: the wait was closed with no answer"})
    return out


def brief(db: Session, item: Item, *, user_id: str | None = None) -> dict:
    from app.security import authz
    from app.services import fleet_profiles
    from app.services import items as items_svc
    from app.services import links as links_svc
    from app.services import prioritization
    from app.services import reach as reach_svc

    touchpoints = [t for t in (item.touchpoints or []) if isinstance(t, str) and t.strip()]
    ctx = prioritization.context_for_item(db, item)
    # A blocker may live in another project (GRPH-1063); one the user cannot read is named by
    # a placeholder, not its key. No user (an internal caller) sees every key.
    readable = authz.readable_project_ids(db, user_id) if user_id else None
    blockers = prioritization.blocked_by(ctx, item)
    ends = links_svc.Endpoints(db, blockers, readable, items=ctx.external)
    blocked_by = [ends.ref(d) for d in blockers]
    # GRPH-2579. Keys of linked-project dependencies whose work has not landed.
    # Always present: an empty list means this brief looked and found none. The
    # key stays out of `blocked_by`, which renders a far item the reader cannot
    # see as a placeholder (GRPH-1063). The drain names the wait from this field.
    cross_project_waits = prioritization.cross_project_waits(ctx, item)
    # Retired/rejected shards are not lessons (GRPH-1234).
    shards = db.scalars(select(MemoryShard).where(
        MemoryShard.item_id == item.id,
        MemoryShard.status.notin_(items_svc.HIDDEN_SHARD_STATUSES))
        .order_by(MemoryShard.id).limit(LESSONS_MAX)).all()
    lessons = [{"id": s.id, "text": s.text} for s in shards]
    history = attempts_for(db, item)
    prev_row = history[-1] if history else None
    previous = None
    if prev_row is not None:
        previous = {**_attempt(prev_row),
                    "bounce_reason": item.bounce_reason if prev_row.outcome == "bounced" else ""}
    attempts = [_attempt(r) for r in history]
    summary = _summary(item.description)
    from app.services import rule_toggles
    path_classes = rule_toggles.path_classes(db, item.project_id)
    if rule_toggles.observing_since(db, rule_toggles.PATH_CLASSES_RULE, item.project_id):
        # GRPH-1778: observing, not applied — the lane and checklist read today's globs.
        path_classes = {k: list(v) for k, v in rule_toggles.PATH_CLASSES_DEFAULT.items()}
    checklist, checklist_matched = checklist_match(touchpoints, path_classes)
    caps = capabilities_of(item)
    spend = item_spend(db, item.id)
    project = db.get(Project, item.project_id) if item.project_id else None
    policy = (project.fleet_policy or {}) if project is not None else {}
    policy_caps = policy.get("caps") if isinstance(policy, dict) else None
    if isinstance(policy_caps, dict) and policy_caps.get("period"):
        spend.update(period_spend(db, item.project_id, str(policy_caps["period"])))
    with _brief_phase("measured"):
        measured_lane = measured_for_lane(db, item, caps)
    mix = mix_counts(db, item.project_id)
    test_scope = rule_toggles.test_scope_mode(db, item.project_id)
    test_scope_text = test_scope
    if rule_toggles.observing_since(db, rule_toggles.TEST_SCOPE_RULE, item.project_id):
        test_scope_text = OBSERVING_NOTE  # GRPH-1778: stated "observing, not applied"
        test_scope = rule_toggles.TEST_SCOPE_DEFAULT
    test_engines = rule_toggles.test_scope_engines(db, item.project_id)
    found_bug = rule_toggles.found_bug_mode(db, item.project_id)
    answered = answered_decisions(ctx, item)
    from app.services import rule_proposals
    guidance = rule_proposals.adopted_for_stage(
        db, item.project_id, rule_proposals.STAGE_OF_STATUS.get(item.status, "Build"),
        GUIDANCE_MAX)
    contract = None
    if item.filed_from_project_id:
        from app.services import project_links as project_links_svc
        contract = project_links_svc.contract_for_filed_item(db, item)
    # GRPH-2843. Only an item in review has one: the brief a reviewer reads carries the
    # hunks a conflicted rebase changed. None is "no open recheck", looked for and absent.
    recheck = _fleet().recheck_brief(item)
    lane = lane_for(touchpoints, path_classes)
    # GRPH-3263: base and produced version of each spec this item's PRD changes.
    from app.services import documents as documents_svc
    specs = [{"slug": s["slug"], "base": s["base"], "version": s["version"]}
             for s in documents_svc.changed_specs_for_item(db, item)]
    out = {
        "item": item.key,
        "title": item.title,
        "summary": summary,
        "answered_decisions": answered,
        "recheck": recheck,
        # P91 D8: adopted advisory text for this item's stage. Not enforced.
        "guidance": guidance,
        "touchpoints": touchpoints,
        "blocked_by": blocked_by,
        "cross_project_waits": cross_project_waits,
        "ready": bool(items_svc.claimable(item)) and prioritization.ready(ctx, item),
        "checklist": checklist,
        "lessons": lessons,
        "lane": lane,
        # GRPH-832. Beside `lane` and `checklist` because it is the same kind of answer — a
        # reading of the item with the evidence that produced it — and a planner choosing what
        # to hand out reads all three in one place.
        "reach": reach_svc.describe(item.reach or reach_svc.REPO,
                                    reach_svc.signals(item.description)),
        "tier": fidelity_floor(
            tier_for(prev_row, _fleet().bounce_needs_tier(item), db=db, item=item),
            lane.get("value"), item),
        "previous": previous,
        "attempts": attempts,
        # GRPH-2449: the adapter session a rework resumes, read from the ledger so a drain
        # restarted between bounce and resume finds the exact one. None: start fresh.
        "session": harness_svc.session_for(db, item.id),
        "pinned": _pinned(item),
        "text": _text(item, summary=summary, touchpoints=touchpoints, blocked_by=blocked_by,
                      checklist=checklist, lessons=lessons, previous=previous,
                      attempts=attempts, test_scope=test_scope_text,
                      test_engines=test_engines, checklist_matched=checklist_matched, found_bug=found_bug,
                      answered=answered, guidance=guidance, contract=contract,
                      recheck=recheck, specs=specs),
        "test_scope": test_scope,
        "found_bug": found_bug,
        "specs": specs,
        # PRD-41 D5 / D15: the set the resolver will score, inside the measured_for_lane cap.
        "capabilities": caps,
        "measured_for_lane": measured_lane,
        "spend": spend,
        # GRPH-865: last-window matrix launches in this project. Always present so a missing
        # key cannot be mistaken for n=0. n=0 is unmeasured, not "everyone at 0%".
        "mix": mix,
        # PRD-37 D9: the caller's profile and the project's policy, for the supervisor that
        # resolves the tier. NOT in `text` — the spawn text carries no suggestion (PRD-35 D5).
        **fleet_profiles.attach(db, {}, user_id=user_id, project_id=item.project_id),
    }
    if contract is not None:
        out["contract"] = contract
    return out


def capabilities_of(item: Item | None) -> list[str]:
    """Touchpoints only — what `delegate` can know before there is a diff (D5)."""
    return list(harness_svc.capabilities(item))


# ---- PRD-37 D7 / PRD-41 D5: the measured axes, re-keyed on capability ----------------------

#: Seconds from claim to finish at which the latency axis reads 0. An hour is the PRD-36
#: child wall-clock default; a child that takes that long scored nothing on speed.
LATENCY_FLOOR_S = 3600


def item_spend(db: Session, item_id: str | None) -> dict:
    """Reported tokens on this item, for `caps.per_item_tokens`. Unreported is a count,
    never a zero spend."""
    from app.models import AttemptTelemetry

    if not item_id:
        return {"item_tokens": 0, "item_reported": 0, "item_finished": 0}
    rows = db.scalars(select(AttemptTelemetry).where(AttemptTelemetry.item_id == item_id)).all()
    tokens = reported = finished = 0
    for row in rows:
        if row.outcome is None and row.derived_at is None:
            continue
        finished += 1
        if row.tokens_in is not None or row.tokens_out is not None:
            reported += 1
            tokens += int(row.tokens_in or 0) + int(row.tokens_out or 0)
    return {"item_tokens": tokens, "item_reported": reported, "item_finished": finished}


#: D20 period lengths. A month is 30 days, not a calendar month — the cap is a budget,
#: not an accounting period, and a moving window is what the resolver can enforce.
PERIOD_DAYS = {"day": 1, "week": 7, "month": 30}

#: GRPH-865. Last N dated telemetry rows in the project, of any source. `n` is how many
#: of those were matrix-resolved; `unreported` is the rest. A mix controller wants a
#: recent window, not last-N matrix-only (which would ignore a stretch of explicit
#: adapter spawns and keep "correcting" a mix that is no longer happening).
MIX_WINDOW = 20


def period_spend(db: Session, project_id: str | None, period: str | None) -> dict:
    """Reported tokens on the project in the cap's window, for `caps.per_period_tokens`."""
    from app.models import AttemptTelemetry as T

    days = PERIOD_DAYS.get(period or "")
    if not project_id or not days:
        return {"period_tokens": 0, "period_reported": 0, "period_finished": 0}
    tokens, reported, finished = db.execute(select(
        func.sum(func.coalesce(T.tokens_in, 0) + func.coalesce(T.tokens_out, 0)),
        func.count(func.coalesce(T.tokens_in, T.tokens_out)),
        func.count(T.id),
    ).where(
        T.project_id == project_id,
        func.coalesce(T.derived_at, T.reported_at) >= _now() - timedelta(days=days),
        or_(T.outcome.is_not(None), T.derived_at.is_not(None)),
    )).one()
    return {"period_tokens": int(tokens or 0), "period_reported": reported,
            "period_finished": finished}


def mix_counts(db: Session, project_id: str | None, *, window: int = MIX_WINDOW) -> dict:
    """Recent launches in this project, for a mix to rank against (GRPH-865).

    `n` is matrix-resolved rows in the window. `unreported` is the rest (explicit flags,
    missing source, a launch post with no harness). Unreported is never folded into a
    zero share. n=0 is unmeasured — the resolver must not treat it as everyone at 0%.
    """
    from app.models import AttemptTelemetry as T

    empty = {"n": 0, "by_harness": {}, "unreported": 0}
    if not project_id or window <= 0:
        return empty
    when = func.coalesce(T.reported_at, T.derived_at)
    # Three columns of `window` rows. Loading every attempt the project ever ran, each with its
    # stored `resolution`, to keep twenty was part of every brief's cost (GRPH-2796).
    rows = db.execute(
        select(T.chosen_source, T.adapter_launched, T.chosen_winner)
        .where(T.project_id == project_id, when.is_not(None))
        .order_by(when.desc(), T.id).limit(window)).all()
    by_harness: dict[str, int] = {}
    n = unreported = 0
    for row in rows:
        if (row.chosen_source or "") != "matrix":
            unreported += 1
            continue
        harness = (row.adapter_launched or "").strip() or (row.chosen_winner or "").split(":", 1)[0]
        if not harness:
            unreported += 1
            continue
        n += 1
        by_harness[harness] = by_harness.get(harness, 0) + 1
    return {"n": n, "by_harness": by_harness, "unreported": unreported}


def _n_from_band(band: str | None) -> int:
    """The lower bound of a snapshot n-band, so the floor check has a number."""
    text = (band or "").replace("–", "-").replace("+", "")
    for part in text.replace("<", "").split("-"):
        digits = "".join(c for c in part if c.isdigit())
        if digits:
            return int(digits)
    return 0


def _cell_out(vendor: str, model: str, capability: str, layer: str, cell: dict) -> dict:
    durations = sorted(cell.get("durations") or [])
    latency = None
    if durations:
        mid = len(durations) // 2
        median = durations[mid] if len(durations) % 2 else (durations[mid - 1] + durations[mid]) / 2
        latency = {"value": round(max(0.0, min(1.0, 1.0 - median / LATENCY_FLOOR_S)), 3),
                   "n": len(durations), "median_seconds": round(median, 1)}
    finished = cell["finished"]
    reported = cell.get("tokens_reported") or 0
    signed_off_reported = cell.get("signed_off_reported") or 0
    tokens_in = cell.get("tokens_in") or 0
    tokens_out = cell.get("tokens_out") or 0
    coverage = (reported / finished) if finished else 0.0
    if reported and coverage >= harness_svc.COST_COVERAGE and signed_off_reported:
        cost = {"comparable": True, "reported": reported, "finished": finished,
                "tokens_to_signoff": round((tokens_in + tokens_out) / signed_off_reported, 1),
                "tokens_in": tokens_in, "tokens_out": tokens_out}
    else:
        cost = {"comparable": False, "reported": reported, "finished": finished,
                "reason": f"not comparable: {reported} of {finished} attempts reported tokens"}
    out = {
        "vendor": vendor, "model": model, "capability": capability, "layer": layer,
        "quality": {"value": round(cell["passed"] / finished, 3) if finished else 0.0,
                    "n": finished},
        "latency": latency,
        "bands": {name: {"value": round(v["passed"] / v["n"], 3), "n": v["n"]}
                  for name, v in sorted((cell.get("bands") or {}).items())},
        "cost": cost,
    }
    if cell.get("binary_version"):
        out["binary_version"] = cell["binary_version"]
    if cell.get("inherited_from"):
        out["inherited_from"] = cell["inherited_from"]
    if cell.get("n_band"):
        out["n_band"] = cell["n_band"]
    return out


def _add_attempt(cell: dict, *, passed: bool, signed_off: bool, band: str, duration: float | None,
                 tokens_in: int | None, tokens_out: int | None) -> None:
    cell["finished"] += 1
    cell["passed"] += int(passed)
    b = cell["bands"].setdefault(band, {"n": 0, "passed": 0})
    b["n"] += 1
    b["passed"] += int(passed)
    if duration is not None:
        cell["durations"].append(duration)
    if tokens_in is not None or tokens_out is not None:
        cell["tokens_reported"] += 1
        cell["tokens_in"] += int(tokens_in or 0)
        cell["tokens_out"] += int(tokens_out or 0)
        if signed_off:
            cell["signed_off_reported"] += 1


def _empty_cell() -> dict:
    return {"finished": 0, "passed": 0, "durations": [], "bands": {},
            "tokens_in": 0, "tokens_out": 0, "tokens_reported": 0, "signed_off_reported": 0}


#: GRPH-2792. A warm `measured` / `probe_suggestions` re-reads this watermark and
#: returns the memo. Rollups, priors and harness constants are not in the watermark;
#: they are picked up when the memo is older than this. Each API worker has its own
#: dict — nothing here is shared across processes, and a stale worker is still correct
#: once an attempt finishes or the ceiling passes.
MEASURED_CACHE_CEILING_S = 60.0

_measured_cache: dict[tuple, tuple[tuple, float, list]] = {}
_measured_cache_lock = threading.Lock()


def _cache_clock() -> float:
    return time.monotonic()


def forget_measured_cache() -> None:
    """Drop the process-local memos. Tests restore one database template per test, so
    two tests can share a watermark; the suite calls this between them."""
    with _measured_cache_lock:
        _measured_cache.clear()
        _decider_failures.clear()


def _attempt_watermark(db: Session, project_id: str | None) -> tuple:
    """One statement: max id, max finish time, and count for finished delegations and
    for derived attempt-telemetry rows.

    `max(id)` alone does not move on every insert — both id columns are random strings,
    so a new row often sorts below the current max. The count does. `finished_at` lives
    on the delegation; telemetry's finish mark is `derived_at` (indexed with the project).
    """
    from app.models import AttemptTelemetry

    d_pred = [Delegation.outcome.is_not(None)]
    t_pred = [AttemptTelemetry.derived_at.is_not(None)]
    if project_id:
        d_pred.append(Delegation.project_id == project_id)
        t_pred.append(AttemptTelemetry.project_id == project_id)

    def sub(*cols, model, pred):
        return select(*cols).select_from(model).where(*pred).scalar_subquery()

    row = db.execute(select(
        sub(func.max(Delegation.id), model=Delegation, pred=d_pred),
        sub(func.max(Delegation.finished_at), model=Delegation, pred=d_pred),
        sub(func.count(Delegation.id), model=Delegation, pred=d_pred),
        sub(func.max(AttemptTelemetry.id), model=AttemptTelemetry, pred=t_pred),
        sub(func.max(AttemptTelemetry.derived_at), model=AttemptTelemetry, pred=t_pred),
        sub(func.count(AttemptTelemetry.id), model=AttemptTelemetry, pred=t_pred),
    )).one()
    return tuple(str(v) for v in row)


def _memoised(key: tuple, db: Session, project_id: str | None, compute) -> list:
    """Return the memo for `key` while its watermark holds and it is inside the ceiling.

    The watermark is read on every call, including a hit. The aggregate that builds the
    matrix runs only on a miss.
    """
    mark = _attempt_watermark(db, project_id)
    now = _cache_clock()
    with _measured_cache_lock:
        hit = _measured_cache.get(key)
    if hit is not None and hit[0] == mark and (now - hit[1]) < MEASURED_CACHE_CEILING_S:
        return copy.deepcopy(hit[2])
    value = compute()
    stored = copy.deepcopy(value)
    with _measured_cache_lock:
        _measured_cache[key] = (mark, now, stored)
    return value


def _is_block_attempt(item: Item | None, tel) -> bool:
    """Whether a delegation was of a whole block (GRPH-2840). Its pieces are what is
    measured: `harness.in_a_cell`. The description answers for a row with no telemetry."""
    from app.services import blocks

    if tel is not None and tel.grain is not None:
        return tel.grain == harness_svc.GRAIN_BLOCK
    return item is not None and blocks.is_block(item.description or "")


def _piece_attempts(db: Session, project_id: str | None, cutoff: datetime) -> list:
    """Finished attempts at one piece of a block, inside the window. They have no delegation,
    because a subagent has no seat, so the delegation read above never sees them."""
    from app.models import AttemptTelemetry

    stmt = select(AttemptTelemetry).where(
        AttemptTelemetry.grain == harness_svc.GRAIN_PIECE,
        AttemptTelemetry.derived_at.is_not(None))
    if project_id:
        stmt = stmt.where(AttemptTelemetry.project_id == project_id)
    return [t for t in db.scalars(stmt) if _aware(t.derived_at) >= cutoff]


def measured(db: Session, project_id: str | None, *, window_days: int | None = None) -> list[dict]:
    """What finished attempts say, keyed on vendor × model × binary_version × capability.

    GRPH-2792: memoised in this process per (project_id, window) while the attempt
    watermark is unchanged, for at most MEASURED_CACHE_CEILING_S. A hit re-reads the
    watermark and does not rebuild the matrix. Each API worker keeps its own memo.
    """
    days = WINDOW_DAYS if window_days is None else window_days
    return _memoised(
        ("measured", project_id, days), db, project_id,
        lambda: _measured_uncached(db, project_id, window_days=window_days))


def _measured_uncached(db: Session, project_id: str | None, *,
                       window_days: int | None = None) -> list[dict]:
    """The matrix rebuild. `measured` holds the result; callers use that.

    PRD-41 D3/D5: lane and tier left the key; binary_version stayed (criterion 25). Each
    cell names which layer produced it (`project | org | platform | prior`) so a score
    assembled from four sources cannot hide which one decided. `bands` stay inside the
    cell (PRD-38 D9). Cost is tokens to a signed-off outcome, bounced included,
    suppressed below 80% reporting (D16).

    The project layer is aggregated live from finished delegations so a test that writes
    a row sees it without waiting on a roll. Probe attempts (`sampled=probe`) are
    excluded: D7 / criterion 27 — a probe cell under n=5 feeds no D5 layer, and
    pooling them with natural traffic is how a page split still lied to the resolver.
    Org and platform layers read rollup tables when they exist; an instance with
    neither emits project cells only. A declared version change keeps the previous
    version's cell and emits it again as `prior` labelled with the new version —
    pooling versions into one cell is the sabotage.
    """
    from app.models import (AttemptTelemetry, CapabilityPrior, HarnessRollup,
                            PlatformRollup, Project)

    cutoff = _now() - timedelta(days=WINDOW_DAYS if window_days is None else window_days)
    stmt = select(Delegation).where(Delegation.outcome.is_not(None))
    if project_id:
        stmt = stmt.where(Delegation.project_id == project_id)
    rows = [r for r in db.scalars(stmt).all() if (_aware(r.finished_at) or cutoff) >= cutoff]
    cells: dict[tuple[str, str, str, str], dict] = {}
    agents: dict[str | None, Agent | None] = {}
    items: dict[str | None, Item | None] = {}
    telemetry: dict[str, Any] = {}
    tel_rows = []
    if rows:
        tel_rows = db.scalars(select(AttemptTelemetry).where(
            AttemptTelemetry.delegation_id.in_([r.id for r in rows]))).all()
    for t in tel_rows:
        if t.delegation_id:
            telemetry[t.delegation_id] = t
    agent_ids = {r.agent_id for r in rows if r.agent_id}
    if agent_ids:
        agents.update({a.id: a for a in db.scalars(
            select(Agent).where(Agent.id.in_(agent_ids))).all()})
    item_ids = {r.item_id for r in rows if r.item_id}
    if item_ids:
        items.update({i.id: i for i in db.scalars(
            select(Item).where(Item.id.in_(item_ids))).all()})
    versions: dict[tuple[str, str], list[str]] = {}
    for row in rows:
        agent = agents.get(row.agent_id)
        declared = (agent.capabilities or {}) if agent is not None else {}
        vendor = declared.get("vendor") if isinstance(declared.get("vendor"), str) and declared.get("vendor") else UNDECLARED
        model = row.declared_model or ("" if vendor != UNDECLARED else UNDECLARED)
        item = items.get(row.item_id)
        tel = telemetry.get(row.id)
        if tel is not None and tel.sampled == "probe":
            continue
        if _is_block_attempt(item, tel):
            continue
        cap_list = list(tel.capabilities or []) if tel is not None else capabilities_of(item)
        if not cap_list:
            cap_list = [harness_svc.FAMILY_OTHER]
        band = harness_svc.size_band(item)
        claimed, finished_at = _aware(row.claimed_at), _aware(row.finished_at)
        duration = ((finished_at - claimed).total_seconds()
                    if claimed and finished_at and finished_at >= claimed else None)
        tin = tel.tokens_in if tel is not None else None
        tout = tel.tokens_out if tel is not None else None
        version = (tel.binary_version if tel is not None else None) or ""
        if version:
            versions.setdefault((vendor, model), [])
            if version not in versions[(vendor, model)]:
                versions[(vendor, model)].append(version)
        for cap in harness_svc.with_e1(cap_list):
            key = (vendor, model, version, cap)
            cell = cells.setdefault(key, _empty_cell())
            passed = harness_svc._cell_passed(cap, row.outcome, tel.tool_errors if tel else None)
            _add_attempt(cell, passed=passed, signed_off=row.outcome == "signed_off",
                         band=band, duration=duration, tokens_in=tin, tokens_out=tout)
            if version:
                cell["binary_version"] = version
    for tel in _piece_attempts(db, project_id, cutoff):
        for cap in harness_svc.with_e1(tel.capabilities):
            _add_attempt(
                cells.setdefault((tel.vendor or UNDECLARED, tel.model or "", "", cap),
                                 _empty_cell()),
                passed=harness_svc._cell_passed(cap, tel.outcome, tel.tool_errors),
                signed_off=tel.outcome == "signed_off", band=tel.size_band or "M",
                duration=tel.claim_to_finish_s, tokens_in=tel.tokens_in,
                tokens_out=tel.tokens_out)
    out = [_cell_out(v, m, c, "project", cell)
           for (v, m, _ver, c), cell in sorted(cells.items())]

    # Org layer: other projects in the same org, from rollups. Absent when there is no org
    # or no sibling traffic — not a zero.
    if project_id:
        project = db.get(Project, project_id)
        org_id = getattr(project, "org_id", None) if project is not None else None
        if org_id:
            siblings = [p.id for p in db.scalars(select(Project).where(
                Project.org_id == org_id, Project.id != project_id)).all()]
            if siblings:
                week_cut = harness_svc.week_of(cutoff)
                org_cells: dict[tuple[str, str, str], dict] = {}
                for roll in db.scalars(select(HarnessRollup).where(
                        HarnessRollup.project_id.in_(siblings))).all():
                    if roll.week < week_cut:
                        continue
                    key = (roll.vendor, roll.model, roll.capability)
                    cell = org_cells.setdefault(key, _empty_cell())
                    natural = roll.finished - (getattr(roll, "probe", 0) or 0)
                    passed = harness_svc.rollup_passed(roll)
                    if passed is None:
                        continue
                    cell["finished"] += max(natural, 0)
                    cell["passed"] += min(passed, max(natural, 0))
                    cell["tokens_in"] += roll.tokens_in or 0
                    cell["tokens_out"] += roll.tokens_out or 0
                    cell["tokens_reported"] += roll.tokens_reported
                    cell["signed_off_reported"] += roll.signed_off_reported or 0
                    b = cell["bands"].setdefault(roll.size_band, {"n": 0, "passed": 0})
                    b["n"] += max(natural, 0)
                    b["passed"] += min(passed, max(natural, 0))
                    if roll.median_seconds is not None:
                        cell["durations"].extend([float(roll.median_seconds)] * max(roll.finished, 1))
                out.extend(_cell_out(v, m, c, "org", cell)
                           for (v, m, c), cell in sorted(org_cells.items()) if cell["finished"])

    week_cut = harness_svc.week_of(cutoff)
    plat_cells: dict[tuple[str, str, str], dict] = {}
    for roll in db.scalars(select(PlatformRollup).where(PlatformRollup.week >= week_cut)).all():
        # E1 on protocol passes, as the project and org layers score it. An E1 row from
        # before they were stored is left out whole.
        passed = harness_svc.rollup_passed(roll)
        if passed is None:
            continue
        key = (roll.vendor, roll.model, roll.capability)
        cell = plat_cells.setdefault(key, _empty_cell())
        cell["finished"] += roll.finished
        cell["passed"] += passed
        b = cell["bands"].setdefault(roll.size_band, {"n": 0, "passed": 0})
        b["n"] += roll.finished
        b["passed"] += passed
    out.extend(_cell_out(v, m, c, "platform", cell)
               for (v, m, c), cell in sorted(plat_cells.items()) if cell["finished"])

    # Fetched snapshot (self-hosted): D5's platform layer when this instance has no
    # in-process overlay. A local cell at the floor already sits in `out` as project
    # and outranks these.
    if not plat_cells:
        for prior in db.scalars(select(CapabilityPrior)).all():
            n = _n_from_band(prior.n_band)
            cell = _empty_cell()
            cell["finished"] = n
            cell["passed"] = int(round((prior.rate or 0.0) * n)) if n else 0
            item = _cell_out(prior.vendor, prior.model, prior.capability, "platform", cell)
            item["n_band"] = prior.n_band
            item["snapshot_at"] = prior.snapshot_at
            item["source"] = prior.source
            if prior.binary_version:
                item["binary_version"] = prior.binary_version
            out.append(item)

    # Inherited prior: a newer binary_version with no cell of its own yet still has the
    # previous version's rate, labelled so it cannot be mistaken for a measurement of the
    # new binary (criterion 25).
    for (vendor, model), seen in versions.items():
        if len(seen) < 2:
            continue
        # The last-seen version on a live row is "current"; anything else is previous.
        current = seen[-1]
        previous = seen[-2]
        for cell in list(out):
            if (cell["vendor"], cell["model"], cell["layer"]) != (vendor, model, "project"):
                continue
            if cell.get("binary_version") == previous:
                inherited = dict(cell)
                inherited["layer"] = "prior"
                inherited["inherited_from"] = previous
                inherited["binary_version"] = current
                out.append(inherited)

    return out


def finished_by_model(db: Session, project_id: str | None, *,
                      window_days: int | None = None) -> dict[tuple[str, str], dict]:
    """`{(vendor, model): {runs, signed_off}}` — DISTINCT finished delegations per pair.

    The same rows `measured()` reads for its project layer: outcome set, inside the window,
    probe attempts excluded, vendor taken from the agent's declared capabilities and model
    from the delegation, plus one run per finished attempt at a piece of a block (a
    block's own delegation is left out, as there). `measured()` emits a cell per
    capability, so summing its cells counts a delegation once per capability it carries;
    this counts it once. A pair with no finished delegation is ABSENT, never a zero.
    """
    from app.models import AttemptTelemetry

    cutoff = _now() - timedelta(days=WINDOW_DAYS if window_days is None else window_days)
    stmt = select(Delegation).where(Delegation.outcome.is_not(None))
    if project_id:
        stmt = stmt.where(Delegation.project_id == project_id)
    rows = [r for r in db.scalars(stmt).all() if (_aware(r.finished_at) or cutoff) >= cutoff]
    pieces = _piece_attempts(db, project_id, cutoff)
    if not rows and not pieces:
        return {}
    # Probes, and whole blocks: a block is measured on its pieces (GRPH-2840).
    skipped = set(db.scalars(select(AttemptTelemetry.delegation_id).where(
        AttemptTelemetry.delegation_id.in_([r.id for r in rows]),
        or_(AttemptTelemetry.sampled == "probe",
            AttemptTelemetry.grain == harness_svc.GRAIN_BLOCK))).all())
    agent_ids = {r.agent_id for r in rows if r.agent_id}
    agents = ({a.id: a for a in db.scalars(select(Agent).where(Agent.id.in_(agent_ids))).all()}
              if agent_ids else {})
    out: dict[tuple[str, str], dict] = {}
    for row in rows:
        if row.id in skipped:
            continue
        agent = agents.get(row.agent_id)
        declared = (agent.capabilities or {}) if agent is not None else {}
        vendor = declared.get("vendor") if isinstance(declared.get("vendor"), str) and declared.get("vendor") else UNDECLARED
        model = row.declared_model or ("" if vendor != UNDECLARED else UNDECLARED)
        agg = out.setdefault((vendor, model), {"runs": 0, "signed_off": 0})
        agg["runs"] += 1
        agg["signed_off"] += 1 if row.outcome == "signed_off" else 0
    for tel in pieces:
        agg = out.setdefault((tel.vendor or UNDECLARED, tel.model or ""),
                             {"runs": 0, "signed_off": 0})
        agg["runs"] += 1
        agg["signed_off"] += 1 if tel.outcome == "signed_off" else 0
    return out


def measured_for_lane(db: Session, item: Item, caps: list[str]) -> list[dict]:
    """At most four compact cells for the item's capabilities, inside BRIEF_MEASURED_BOUND.

    Re-keyed on capability (D15). A below-floor cell appears only when no above-floor cell
    exists for that capability. Dropped from the end if the serialised payload would
    overflow the bound — the bound is the feature, not a hint.
    """
    import json

    wanted = [c for c in caps if c][:MEASURED_FOR_LANE_MAX]
    if not wanted:
        return []
    cells = [c for c in measured(db, item.project_id) if c.get("layer") == "project"
             and c.get("capability") in wanted]
    by_cap: dict[str, dict] = {}
    for cell in cells:
        cap = cell["capability"]
        prev = by_cap.get(cap)
        if prev is None or cell["quality"]["n"] > prev["quality"]["n"]:
            by_cap[cap] = cell
    compact = []
    for cap in wanted:
        cell = by_cap.get(cap)
        if cell is None:
            continue
        n = cell["quality"]["n"]
        compact.append({
            "vendor": cell["vendor"], "model": cell["model"], "capability": cap,
            "signed_off": round(cell["quality"]["value"] * n), "n": n,
            "below_floor": n < harness_svc.FLOOR,
        })
        if len(compact) >= MEASURED_FOR_LANE_MAX:
            break
    while compact and len(json.dumps({"capabilities": wanted, "measured_for_lane": compact},
                                     separators=(",", ":")) ) > BRIEF_MEASURED_BOUND:
        compact.pop()
    return compact


def probe_suggestions(db: Session, project_id: str | None) -> list[dict]:
    """A declared vendor/model/binary_version that is new, or newly versioned, is a probe
    suggestion. A supervisor-side release that leaves those three unchanged is not
    (criterion 25). Nothing here starts a probe — S3 does that.

    GRPH-2792: memoised like `measured`, per project, on the same attempt watermark and
    ceiling. This read has no window; the key is the project.
    """
    return _memoised(
        ("probe", project_id), db, project_id,
        lambda: _probe_suggestions_uncached(db, project_id))


def _probe_suggestions_uncached(db: Session, project_id: str | None) -> list[dict]:
    """The probe-suggestion rebuild. `probe_suggestions` holds the result."""
    from app.models import AttemptTelemetry

    stmt = select(AttemptTelemetry).where(AttemptTelemetry.derived_at.is_not(None))
    if project_id:
        stmt = stmt.where(AttemptTelemetry.project_id == project_id)
    rows = db.scalars(stmt).all()
    by_pair: dict[tuple[str, str], dict[str, int]] = {}
    for row in rows:
        vendor, model = row.vendor or UNDECLARED, row.model or ""
        version = row.binary_version or ""
        pair = (vendor, model)
        by_pair.setdefault(pair, {})
        by_pair[pair][version] = by_pair[pair].get(version, 0) + 1
    out = []
    for (vendor, model), versions in sorted(by_pair.items()):
        if len(versions) == 1:
            version, n = next(iter(versions.items()))
            if n < harness_svc.FLOOR:
                out.append({"vendor": vendor, "model": model, "binary_version": version,
                            "trigger": "new_row", "n": n})
            continue
        ordered = sorted(versions.items(), key=lambda kv: kv[0])
        previous, current = ordered[-2], ordered[-1]
        if current[1] < harness_svc.FLOOR:
            out.append({"vendor": vendor, "model": model, "binary_version": current[0],
                        "trigger": "version_change", "n": current[1],
                        "inherited_from": previous[0]})
    return out


# ---- the write (D3, D14, D15) ---------------------------------------------------------------

def _open_rows(db: Session, item: Item) -> list[Delegation]:
    rows = db.scalars(select(Delegation).where(Delegation.item_id == item.id)).all()
    return [r for r in rows if _unlinked(r)]


def reach_refused_now(item: Item) -> bool:
    """Whether a delegation of `item` with no `acknowledge_reach` would be refused for reach
    as the item stands now (GRPH-2727)."""
    try:
        _refuse_by_reach(item, False)
    except Refused:
        return True
    return False


def _refuse_by_reach(item: Item, acknowledged: bool) -> str | None:
    """Two refusals, and they are not the same kind of thing (GRPH-832).

    **A `deploy` item is refused outright, and no argument gets past it.** That is a
    DECLARATION a signed-in person made — the field is unreachable from any agent credential —
    so overriding it here would be this code second-guessing the one input it can trust. An
    item-level reach acknowledgement does not override it either: the deploy check comes first.

    **Prose that reads like deployment asks, once.** That is a heuristic, and a heuristic must
    never be a boundary: it fires on descriptions of past incidents as readily as on
    instructions, because no reader of free text can tell "rotate the production key" from "a
    worker rotated the production key". So it costs a caller one deliberate argument, which is
    then on the record. Having to type it is the point, exactly as it is for `--allow psql` in
    the supervisor's PATH shim.

    A planner that is an agent CAN acknowledge its way through. What it cannot do is act
    without an acknowledgement existing, attributed, and readable afterwards. That is the
    honest extent of it.

    Returns the author of the item-level acknowledgement (GRPH-2727) when that is what let
    this delegation through, else None. The acknowledgement lives on the item, so a drain
    that never types `acknowledge_reach` still passes on a planner's recorded judgement — and
    the delegation records WHOSE judgement it used.
    """
    from app.services import reach as reach_svc

    if (item.reach or reach_svc.REPO) == reach_svc.DEPLOY:
        raise Refused(
            409,
            f"{item.key} is declared `reach=deploy`: it acts on a running system, and a "
            "delegated child gets a worktree and a shell. Do this one yourself.",
            rule_id="reach.deploy_not_delegable",
            hint="a person set this field and only a person can clear it; if the item is "
                 "really repository work, change its reach in the UI")
    if acknowledged:
        return None
    # Signals first. An acknowledgement is a judgement on prose that tripped the
    # heuristic. Honouring a leftover ack on text that does not trip would record
    # `reach_ack_by` for a delegation the ack did not let through.
    found = reach_svc.signals(item.description)
    if not found:
        return None
    ack = item.reach_ack if isinstance(item.reach_ack, dict) else None
    author = str(ack.get("by") or "").strip() if ack else ""
    if author:
        return author
    raise Refused(409, reach_svc.refusal(item.key, found),
                  rule_id="reach.acknowledge_signals",
                  hint="record an acknowledgement on the item (update_item ack_reach), "
                       "pass acknowledge_reach=true, or set the item's reach to deploy "
                       "in the UI")


def refuse_bound_collision(db: Session, *, agent: Agent, item: Item) -> None:
    """Refuse a bound seat whose areas someone else already holds (PRD-36 D13).

    A steered claim bypasses the divvy, so the collision check the divvy would have made
    happens here and names the holder. Writes nothing. Shared by `delegate(seat=true)` and
    `mint_enrolment(bound_only=true, item=...)` so the second door is not a way around the
    first (GRPH-1089).
    """
    from app.services import collision as collision_svc
    from app.services import fleet as fleet_svc

    areas, _ = collision_svc.touch_areas(db, item, item.project_id)
    taken = fleet_svc.active_reservations(db, item.project_id, now=_now())
    blocked = [r.area for r in taken if r.agent_id != agent.id]
    hards = fleet_svc.project_hard_areas(db, item.project_id)
    if fleet_svc.hard_collide(areas, blocked, hards):
        holders = sorted({r.agent_id for r in taken
                          if r.agent_id != agent.id
                          and fleet_svc.hard_collide(areas, [r.area], hards)})
        # Both sides of the collision, not only who holds it (GRPH-1399).
        pairs = fleet_svc.describe_pairs(fleet_svc.colliding_pairs(areas, blocked, hard=True,
                                                                  hard_areas=hards))
        raise DelegationRefused(
            f"{item.key}'s areas are reserved by {', '.join(holders)} ({pairs}); a bound "
            "seat would claim straight through that collision",
            hint="delegate another item, or delegate without a seat and let the divvy decide",
            detail={"held_by": ", ".join(holders), "areas": pairs})


def _predecessor_on_worktree(db: Session, *, agent: Agent, row: Delegation,
                             lease_seconds: int, now: datetime) -> bool:
    """Is `row` the open, unclaimed delegation of this caller's own previous run (GRPH-2117)?

    A service drain registers a NEW supervisor agent on every restart, so the run that
    delegated an item and the run that comes back to it are different ids on the same
    worktree. D14 only let the row's own delegator withdraw it, which left the restarted
    drain refused by itself until the lease ran out.

    The previous run counts as this caller when, and only when: the row is unclaimed (no
    child has linked to it); its delegator is a planner or all-in-one agent registered on
    the caller's own non-empty worktree; and that delegator has no live presence. A live
    planner's row, a row on another worktree, or a row a child has claimed is still refused.
    """
    from app.services import fleet as fleet_svc

    if row.agent_id or row.closed_reason or row.outcome:
        return False
    worktree = (agent.worktree or "").strip()
    if not worktree:
        return False
    prev = db.get(Agent, row.delegated_by)
    if prev is None or prev.id == agent.id:
        return False
    if (prev.worktree or "").strip() != worktree:
        return False
    if prev.project_id != agent.project_id:
        return False
    if prev.active_role not in ("planner", fleet_svc.ALL_IN_ONE):
        return False
    return fleet_svc.presence_state(prev, lease_seconds=lease_seconds, now=now) == "offline"


def withdraw(db: Session, *, agent: Agent, item: Item) -> str | None:
    """Close this caller's open delegation on `item` and open nothing (GRPH-1753).

    Re-delegating withdraws by replacement (D14). A spawn that raised never started a
    child, so there is nothing to replace the row with — and an open row blocks every
    later planner until the lease expires. Another agent's open row is still refused.
    """
    now = _now()
    rows = _open_rows(db, item)
    for row in rows:
        if row.delegated_by != agent.id and _is_open(row, now=now):
            age = int((now - (_aware(row.created_at) or now)).total_seconds())
            raise DelegationRefused(
                f"{item.key} already has an open delegation ({row.id}) from {row.delegated_by}, "
                f"{age}s old",
                hint="wait for it to expire; only its owner can withdraw it",
                detail={"delegation_id": row.id, "delegated_by": row.delegated_by,
                        "age_seconds": age})
    withdrew: str | None = None
    for row in rows:
        if row.delegated_by == agent.id and _is_open(row, now=now):
            row.closed_reason = "withdrawn"
            row.closed_at = now
            withdrew = row.id
    db.commit()
    return withdrew


def _s_cap_waits(db: Session, item: Item) -> list[Item]:
    """The S-cap waits this item depends on, oldest first. One is marked by the
    `s_attempt_cap` payload `_file_s_cap_wait` writes on its decision, not by its title."""
    from app.models import Link

    waits = db.scalars(select(Item).join(Link, Link.b == Item.id).where(
        Link.type == "dependency", Link.a == item.id,
    ).order_by(Item.created_at, Item.id)).all()
    return [w for w in waits if isinstance(w.decision, dict) and w.decision.get(S_CAP_FIELD)]


def _s_cap_wait_open(wait: Item) -> bool:
    return wait.status != "done" and not (wait.decision or {}).get("answer")


def _unsigned_s_attempts(db: Session, item: Item) -> list[Delegation]:
    """Finished S delegations on this item that failed on the work, oldest first.

    GRPH-2902: the cap uses the same split as the tier rule (`_work_failure`). A lost lease
    (`released`), a stale-base block, a bounce stored with `failure_class=delivery` (a
    conflict with the base, CI red outside the diff, a false-positive scan), and a block
    stored with `failure_class=dependency` (GRPH-3288 — no commit, and a dependency still
    open when that attempt ended) did not fail on the work, so they spend no capped
    attempt. The class is the one written at the block. A later commit on the branch
    does not reclassify the earlier row.

    An attempt an ANSWERED cap wait listed is not counted again: a person read it and
    allowed more, so the count restarts from that answer. Without this the answer
    changes nothing, and the next `delegate` files the same wait again."""
    allowed: set[str] = set()
    for wait in _s_cap_waits(db, item):
        if not _s_cap_wait_open(wait):
            allowed.update(wait.decision[S_CAP_FIELD].get("attempts") or [])
    rows = db.scalars(select(Delegation).where(
        Delegation.item_id == item.id,
        Delegation.requested_tier == "s",
        Delegation.outcome.is_not(None),
        Delegation.outcome != "signed_off",
    ).order_by(Delegation.created_at, Delegation.id)).all()
    return [row for row in rows if row.id not in allowed and _work_failure(row, db, item)]


def _attempt_listing(row: Delegation) -> str:
    model = row.declared_model or UNDECLARED
    reason = (row.bounce_reason or "").strip() or "—"
    return (f"{row.requested_tier} / {model} / {row.outcome} / {reason}")


def _file_s_cap_wait(db: Session, item: Item, attempts: list[Delegation]) -> Item:
    """Park the item on a wait:decision that lists the unsigned S attempts.

    A cap wait that is still open is reused: an item moved out of `blocked` by hand, with
    the question unanswered, is blocked on the same wait and no second one is filed."""
    from app.services import items as items_svc
    from app.services import links as links_svc

    wait = next((w for w in _s_cap_waits(db, item) if _s_cap_wait_open(w)), None)
    if wait is None:
        listing = "\n".join(f"- {_attempt_listing(row)}" for row in attempts)
        wait = items_svc.create_item(
            db,
            title=f"{item.key}: S attempt cap",
            description=(
                f"{item.key} has {len(attempts)} finished S delegations that were not "
                f"signed off (cap {S_ATTEMPT_CAP}).\n\n"
                f"Attempts (tier / model / outcome / bounce reason):\n{listing}\n\n"
                f"Answering this allows {S_ATTEMPT_CAP} more S attempts: the attempts "
                "listed here stop counting, and the item returns to `next`. The answer "
                "is shown in the item's brief. To stop the work, close the item and "
                "leave this unanswered."
            ),
            tags=["wait:decision"],
            status="blocked",
            project_id=item.project_id,
            question=(f"{item.key} has used its {S_ATTEMPT_CAP} S attempts without a "
                      f"sign-off. Allow {S_ATTEMPT_CAP} more?"),
            options=[S_CAP_ALLOW],
            prd_id=item.prd_id,
            commit=False,
        )
        # Which attempts this wait covers, by id: an answer lifts the cap for exactly these.
        wait.decision = {**(wait.decision or {}),
                         S_CAP_FIELD: {"attempts": [row.id for row in attempts]}}
        links_svc.create_link(
            db, a=item.id, b=wait.id, type_="dependency",
            reason="wait:decision", project_id=item.project_id)
    item.status = "blocked"
    item.blocker = wait.id  # the id, as `waits.attach_to_claim` stores it
    db.commit()
    db.refresh(wait)
    db.refresh(item)
    return wait


def _refuse_s_attempt_cap(db: Session, item: Item) -> None:
    """Refuse a delegation past the S cap and park the item on a wait (GRPH-2786).

    Called once the item is known to be claimable: an item somebody holds, or one already
    in review, is refused for that and is not moved to `blocked` under its holder."""
    attempts = _unsigned_s_attempts(db, item)
    if len(attempts) < S_ATTEMPT_CAP:
        return
    wait = _file_s_cap_wait(db, item, attempts)
    named = "; ".join(_attempt_listing(row) for row in attempts)
    raise DelegationRefused(
        f"{item.key} has reached the S attempt cap of {S_ATTEMPT_CAP}: {named}",
        hint=(f"answer {wait.key} before delegating again; "
              "the item is blocked on that wait"),
        # The attempts are in the message; repeating them here printed each one twice.
        detail={S_CAP_FIELD: S_ATTEMPT_CAP, "wait": wait.key},
    )


def delegate(db: Session, *, agent: Agent, item: Item, lane: str, tier: str,
             note: str = "", lease_seconds: int, seat: bool = False, api_key=None,
             wave: str | None = None,
             scope: str | None = None,
             acknowledge_reach: bool = False,
             bound_only: bool = False,
             batch_of: str | None = None) -> tuple[Delegation, str | None, str | None]:
    """Write what the delegator asked for. Claims nothing, spawns nothing. Returns the new
    row, the id of the caller's own open delegation it withdrew (PRD-35 D14), and the bound
    seat's enrolment code when `seat` was asked for (PRD-36 D2), else None.

    A bound seat is refused, before anything is written, when the item's touch areas are
    reserved by someone else (PRD-36 D13): a steered claim bypasses the divvy, so the
    collision check the divvy would have made happens here and names the holder.

    `batch_of` (GRPH-2495) names the delegation of the batch's SEED: this item's seat is then
    minted into that batch, for the seed's worker to redeem. The two seats' agents are one
    process, and `fleet.independent` reads it off the seats rather than a declared parent.
    """
    from app.services import fleet as fleet_svc
    from app.services import items as items_svc
    from app.services import projects as projects_svc

    projects_svc.refuse_if_archived(db, item.project_id, "delegate")  # GRPH-1955
    if lane not in LANES:
        raise DelegationRefused(f"lane must be one of {list(LANES)}", code="validation")
    if tier not in TIERS:
        raise DelegationRefused(f"tier must be one of {list(TIERS)}", code="validation")
    if item.status == "blocked" or item.blocker:
        raise DelegationRefused(
            f"{item.key} is blocked"
            + (f": {item.blocker}" if item.blocker else " (status blocked)"),
            hint="clear the blocker before delegating")
    reach_ack_by = _refuse_by_reach(item, acknowledge_reach)
    batch_seat = _batch_seat(db, agent=agent, item=item, batch_of=batch_of, seat=seat,
                             bound_only=bound_only) if batch_of else None
    if bound_only and not seat:
        # Before any write. A flag without a seat has nothing to store it on, and accepting
        # the delegation would look like the child had been bound when it had not.
        raise DelegationRefused(
            "bound_only needs a seat bound to this item: pass seat=true",
            code="validation")
    if item.claimed_by == agent.id:
        raise DelegationRefused(f"you hold {item.key}; release it or build it yourself",
                                hint="a delegation is for work you are not holding")
    if not items_svc.claimable(item, lease_seconds=lease_seconds):
        raise DelegationRefused(
            f"{item.key} is not ready: status {item.status}"
            + (f", held by {item.claimed_by}" if item.claimed_by else ""),
            hint="only a claimable item can be delegated")
    # Before the author's pin: a capped item is parked now, not after a lease of waiting.
    _refuse_s_attempt_cap(db, item)
    holder = fleet_svc.bounce_pin_holder(item)
    if holder is not None and holder != agent.id:
        # GRPH-1332. A seat is minted NEW for this delegation, so it can never be the pin's
        # holder: the lineage exemption (the author is the delegator's own child) admits a
        # re-delegation to that child, not a fresh seat. Offering the item to one only
        # spends a child start on a claim `pinned_elsewhere` refuses.
        if seat or lineage(db, db.get(Agent, holder), agent.id) is None:
            until = _aware(item.bounce_pinned_until)
            reserved = fleet_svc.bounce_pin_reserved_until(item)
            raise DelegationRefused(
                f"{item.key} is pinned to its author {holder} after a bounce",
                hint="wait for the pin to lapse (or the author to go offline), then delegate again",
                detail={"pinned_to": holder,
                        "pinned_until": until.isoformat() if until else None,
                        "reserved_until": reserved.isoformat() if reserved else None})
    now = _now()
    if seat:
        # The mint gate is the mint gate: whoever may call mint_enrolment may bind a seat.
        try:
            fleet_svc.check_tool_role(db, tool="mint_enrolment", api_key=api_key,
                                      agent_id=agent.id)
        except authz.Forbidden as e:
            # Typed, so the caller gets the rule and the refusal is recorded (GRPH-1197);
            # bare, it reached the dispatcher as plain `unauthorized`.
            raise Refused(403, str(e), rule_id="review.role_gated_tools", hint=e.hint,
                          target=("item", item.id)) from e
        refuse_bound_collision(db, agent=agent, item=item)
    tier_basis, tier_head = _first_delegation_tier_basis(db, item, tier)
    withdrew: str | None = None
    for row in _open_rows(db, item):
        if row.delegated_by == agent.id or _predecessor_on_worktree(
                db, agent=agent, row=row, lease_seconds=lease_seconds, now=now):
            # D14: the owner withdraws by re-delegating. Nothing else can know its child died.
            # GRPH-2117: a restarted drain on the same worktree is the same owner.
            row.closed_reason = "withdrawn"
            row.closed_at = now
            withdrew = row.id
            continue
        if _is_open(row, now=now):
            age = int((now - (_aware(row.created_at) or now)).total_seconds())
            raise DelegationRefused(
                f"{item.key} already has an open delegation ({row.id}) from {row.delegated_by}, "
                f"{age}s old",
                hint="wait for it to expire; only its owner can withdraw it",
                detail={"delegation_id": row.id, "delegated_by": row.delegated_by,
                        "age_seconds": age})
        # An expired one is left as it is: it stays the record of the spawn that never came.
    row = Delegation(
        id=_new_id(),
        project_id=item.project_id, item_id=item.id, delegated_by=agent.id,
        lane=lane, requested_tier=tier, note=(note or "")[:NOTE_MAX],
        created_at=now, lease_seconds=int(lease_seconds),
        # Recorded, not merely checked (GRPH-832): an acknowledgement nobody can look up
        # afterwards is a dialog box. This one has an author and a timestamp already.
        reach_acknowledged=bool(acknowledge_reach),
        # GRPH-2727: whose item-level acknowledgement let this through, when that — not the
        # delegator's own argument — is what `_refuse_by_reach` honoured.
        reach_ack_by=reach_ack_by,
        capabilities_at_delegate=capabilities_of(item),
        tier_basis=tier_basis, tier_head=tier_head,
    )
    db.add(row)
    db.commit()
    db.refresh(row)
    code: str | None = None
    if seat:
        _, code = fleet_svc.mint_enrolment_as(
            db, minter_id=agent.id, project_id=item.project_id, role="worker",
            api_key=api_key, wave=wave, item_id=item.id, delegation_id=row.id,
            # GRPH-827: the wave's scope, carried into the credential the child will hold.
            # EXPLICIT rather than inferred from `item.prd_id`, which was the tempting version:
            # inferring would give an unscoped wave a scope its operator never set, and the
            # complaint being answered is precisely that the operator's flag stopped being
            # true one process down. A scope nobody asked for is a different surprise, not
            # a smaller one.
            prd_id=scope or None,
            # GRPH-1089. Opt-in. Absent stays today's seat: the child reviews after it builds.
            bound_only=bound_only,
            # GRPH-2495. The seed's seat, or the batch that seat already belongs to.
            batch_of=(batch_seat.batch_of or batch_seat.id) if batch_seat else None)
    # GRPH-3731: keep the brief `_text` built for this handover. Rebuilding it later
    # (after evidence, the attempt's own state, PR notes) is a different text.
    try:
        from app.services import agent_instructions as instr_svc

        user_id = getattr(api_key, "user_id", None)
        instr_svc.remember_brief(row, brief(db, item, user_id=user_id).get("text"))
        db.commit()
    except Exception:  # noqa: BLE001 — a brief that cannot be kept must not refuse the delegate
        db.rollback()
        db.refresh(row)
    return row, withdrew, code


def _batch_seat(db: Session, *, agent: Agent, item: Item, batch_of: str, seat: bool,
                bound_only: bool) -> Enrolment:
    """The seed's seat for `batch_of`, the seed's delegation id, or refuse (GRPH-2495).

    Refused before anything is written. A batch is the caller's own: a delegation somebody
    else opened, or one in another project, cannot be named. It needs a seat on both sides,
    since the batch is read off the seats; and not bound-only, whose seat is refused every
    claim once its own item leaves in_progress, so no worker could take the rest through it.
    """
    if not seat:
        raise DelegationRefused("batch_of needs a seat for this item: pass seat=true",
                                code="validation")
    if bound_only:
        raise DelegationRefused("a batch mate's seat cannot be bound_only", code="validation")
    seed = db.get(Delegation, batch_of)
    if seed is None or seed.project_id != item.project_id or seed.delegated_by != agent.id:
        raise DelegationRefused(
            f"batch_of {batch_of!r} is not a delegation of yours in this project",
            hint="pass the delegation_id the seed's delegate call returned",
            code="validation")
    if seed.item_id == item.id:
        raise DelegationRefused("an item cannot be batched with itself", code="validation")
    found = db.scalars(select(Enrolment).where(Enrolment.delegation_id == seed.id)
                       .order_by(Enrolment.created_at)).first()
    if found is None:
        raise DelegationRefused(
            f"batch_of {batch_of!r} has no seat: delegate the seed with seat=true",
            code="validation")
    return found


def _new_id() -> str:
    import uuid

    return "dlg_" + uuid.uuid4().hex[:12]


# ---- the link (D7, D8) ----------------------------------------------------------------------

def lineage(db: Session, claimant: Agent | None, delegator_id: str) -> str | None:
    """How `claimant` is a child of `delegator_id`, or None. `parent` outranks `seat` only
    in the sense that it is checked first; both are the delegator's own declaration."""
    if claimant is None:
        return None
    if claimant.parent_agent_id == delegator_id:
        return "parent"
    if claimant.enrolment_id:
        seat = db.get(Enrolment, claimant.enrolment_id)
        if seat is not None and seat.minted_by == delegator_id:
            return "seat"
    return None


def on_claim(db: Session, item: Item, claimant_id: str) -> None:
    """Called after every successful claim, on all four paths (`_try_claim` is the one write
    point). Links a declared child; supersedes anyone else. Also ends any earlier linked
    attempt on this item whose lease was lost: the item is in someone else's hands now.

    Swallows: a delegation write must never fail the claim it describes.
    """
    try:
        now = _now()
        claimant = db.get(Agent, claimant_id)
        rows = db.scalars(select(Delegation).where(Delegation.item_id == item.id)).all()
        changed = False
        for row in rows:
            if _unlinked(row):
                how = lineage(db, claimant, row.delegated_by)
                if how:
                    model, tier = _declared(claimant)
                    row.agent_id = claimant_id
                    row.linked_by = how
                    row.declared_model = model
                    row.declared_tier = tier
                    row.claimed_at = now
                else:
                    row.closed_reason = "superseded"
                    row.closed_by = claimant_id
                    row.closed_at = now
                changed = True
            elif row.agent_id and row.agent_id != claimant_id and not row.outcome \
                    and not row.closed_reason:
                row.outcome = "released"
                row.finished_at = now
                changed = True
        if changed:
            db.commit()
        # GRPH-2840. A block's pieces are on the ledger from the moment somebody holds it.
        from app.services import blocks
        from app.services import pieces as pieces_svc

        if blocks.is_block(item.description or ""):
            pieces_svc.ensure(db, item)
            db.commit()
    except Exception:  # noqa: BLE001 — never fail the claim
        logger.exception("delegation: on_claim failed for %s", item.id)
        db.rollback()


def _with_red_heads(text: str, heads: set[str]) -> str:
    """`text` with a mark at its start for each head it does not already name."""
    marks = [f"[gbfleet red head {h} names a failing test]"
             for h in sorted(heads - red_heads(text))]
    return " ".join([*marks, text]).strip()


def on_red_hold(db: Session, item: Item, evidence: list | None) -> None:
    """Record a red head that reopened the item without a bounce (GRPH-3210).

    gbfleet bounces the first red head and only reopens the item for a later one, leaving a
    note. Evidence says nothing about which attempt built the head, so the mark is copied to
    the item's latest claimed delegation here, while that is still the attempt that built it.
    The attempt's outcome is left alone. Flushes; the caller's transaction commits.
    """
    heads: set[str] = set()
    for ev in evidence or []:
        detail = str(ev.get("detail") or "") if isinstance(ev, dict) else ""
        if detail.startswith(RED_HOLD_NOTE):
            heads |= red_heads(detail)
    if not heads:
        return
    row = db.scalars(select(Delegation).where(
        Delegation.item_id == item.id, Delegation.agent_id.is_not(None),
    ).order_by(Delegation.created_at.desc(), Delegation.id.desc()).limit(1)).first()
    if row is not None:
        row.bounce_reason = _with_red_heads(row.bounce_reason or "", heads)
        db.flush()


def on_outcome(db: Session, item: Item, outcome: str, *,
               failure_class: str | None = None,
               bounce_reason: str | None = None) -> None:
    """Record how a linked attempt ended (D9). Flushes; the caller's transaction commits.

    `failure_class` is stored on a bounce: `work` or `delivery`. Omitted on a bounce
    stores `work`, so a reviewer bounce that named no class still escalates. A delivery
    bounce must pass `delivery`; `tier_for` reads that field and does not match prose.
    """
    if outcome not in OUTCOMES:
        return
    try:
        now = _now()
        rows = db.scalars(select(Delegation).where(Delegation.item_id == item.id)).all()
        finished = []
        stored_class = None
        stored_reason = ""
        if outcome == "bounced":
            stored_class = (failure_class if failure_class in FAILURE_CLASSES
                            else FAILURE_WORK)
            stored_reason = (bounce_reason if bounce_reason is not None
                             else (item.bounce_reason or ""))
        elif outcome == "blocked":
            stored_class = FAILURE_WORK
        for row in rows:
            if row.agent_id and not row.outcome and not row.closed_reason:
                row.outcome = outcome
                row.finished_at = now
                # GRPH-3288. Classify from the evidence and the links as they stand NOW,
                # which is when the attempt ends, and store it. `finished_at` is set
                # first so the dependency's `done_at` is compared with this ending.
                # A later attempt's commit note must not be able to change the answer.
                klass = stored_class
                if (outcome == "blocked" and item is not None
                        and _dependency_only_block(db, item, row)):
                    klass = FAILURE_DEPENDENCY
                row.failure_class = klass
                if stored_reason:
                    row.bounce_reason = _with_red_heads(
                        stored_reason, red_heads(row.bounce_reason))
                finished.append(row)
        db.flush()
        # PRD-38 D1: the attempt record is derived HERE, at the event, for the same reason
        # `outcome` is stored here — an attempt's ending cannot be re-derived from the item
        # once a later attempt has moved it. Swallowed like the rest of this function: a
        # telemetry row must never fail the transition it describes.
        if finished:
            from app.services import harness as harness_svc

            for row in finished:
                harness_svc.derive(db, row)
            harness_svc.purge_unfinished(db, item.project_id)
    except Exception:  # noqa: BLE001 — never fail the transition
        logger.exception("delegation: on_outcome(%s) failed for %s", outcome, item.id)
    # GRPH-2840. The one call every ending passes through: a block's pieces end with it.
    from app.services import pieces as pieces_svc

    sent_back = bounce_reason if bounce_reason is not None else item.bounce_reason
    pieces_svc.on_block_outcome(db, item, outcome,
                                reason=(sent_back or "") if outcome == "bounced" else "")


# ---- the board (D11, D19) ------------------------------------------------------------------

def for_board(db: Session, project_id: str, *, now: datetime | None = None,
              retention_days: int | None = None) -> dict[str, dict]:
    """Per delegator: counts per state, the oldest open age, and a bounded row list.
    ONE query for the whole board. Agents with nothing are ABSENT — the board renders that
    as `delegations: null`, never `[]`."""
    now = now or _now()
    stmt = select(Delegation).where(Delegation.project_id == project_id)
    if retention_days is not None and retention_days > 0:
        cutoff = now - timedelta(days=retention_days)
        stmt = stmt.where(Delegation.created_at >= cutoff)
    rows = db.scalars(stmt.order_by(Delegation.created_at.desc(), Delegation.id.desc())).all()
    if not rows:
        return {}
    item_ids = {r.item_id for r in rows}
    items = {i.id: i for i in db.scalars(select(Item).where(Item.id.in_(item_ids))).all()}
    out: dict[str, dict] = {}
    for row in rows:
        g = out.setdefault(row.delegated_by, {
            **{s: 0 for s in STATES}, "oldest_open_seconds": None, "rows": [], "_closed": 0,
        })
        d = row_dict(row, item_key=(items[row.item_id].key if row.item_id in items else None),
                     now=now)
        g[d["state"]] += 1
        if d["state"] == "open":
            age = d["age_seconds"] or 0
            if g["oldest_open_seconds"] is None or age > g["oldest_open_seconds"]:
                g["oldest_open_seconds"] = age
            g["rows"].append(d)
        else:
            if g["_closed"] < BOARD_CLOSED_MAX:
                g["rows"].append(d)
            g["_closed"] += 1
    for g in out.values():
        g.pop("_closed", None)
    return out
