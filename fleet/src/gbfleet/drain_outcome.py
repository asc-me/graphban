"""Classify the end of a `--prd` cycle as drained, stalled or working (GRPH-P99 s1).

A pure function over the cycle's report fields and the PRD's open items, so it is
tested without a server. It decides nothing about notifying; it only names the state
and, for a stall, why each open item is not moving.
"""
from __future__ import annotations

import json
import math
import re
import statistics
from collections import Counter, defaultdict
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from graphlib import CycleError, TopologicalSorter
from pathlib import Path
from zoneinfo import ZoneInfo

DRAINED = "drained"
STALLED = "stalled"
WORKING = "working"
#: GRPH-2727. The drain's only remaining build items are reach-refused: a planner's
#: acknowledgement on the item or a person, not a retry, moves them. Finished for the PRD
#: watcher — the next queued PRD may start — but not drained: the items stay open and the
#: notice names them.
REACH_REFUSED = "reach_refused"
#: The exit `until --prd` takes when only reach-refused items remain (exit 0, like a wait).
REACH_REFUSED_EXIT = "reach-refused"

#: Exits that mean the PRD has nothing left to do.
_DRAINED_REASONS = frozenset({"no-open-items", "prd-closed"})
#: Exits that are stalled outright. `review-needs-person` (GRPH-1830) waits on a person: no
#: further cycle can move it, so it is a stall to report, not work in flight.
_STALLED_REASONS = frozenset({"stalled", "review-unsigned", "review-needs-person", "stuck",
                              "adapter-dead"})
#: The exit `until --prd` takes instead of `idle` while the PRD still has unfinished build
#: items (GRPH-1962). Unlike `idle`, a ready item does not make it `working`: the cycle
#: already looked and did not move it.
STUCK = "stuck"
#: The wait-line prefix `until.needs_person_line` writes (GRPH-1830).
NEEDS_PERSON = "review-needs-person: "
#: The tag `until` writes after `<item>: ` on a review row's wait line when that row waits on
#: CI, not a person (GRPH-2423, GRPH-1417): NOT YETs that only waited on `suite_green`, or a
#: CI run still going. The server releases it when CI answers on the head.
CI_WAIT = "review_waits_on_ci"
#: Exits that are stalled only when open build items remain.
_IDLE_REASONS = frozenset({"idle", "idle-with-waits"})


@dataclass(frozen=True)
class OpenItem:
    """One PRD item as the classifier needs it."""

    id: str
    status: str = "next"
    #: A walk or planner-only item: never a build item.
    walk: bool = False
    ready: bool = False
    #: Held by a live child (claimed, or its review is being read).
    live: bool = False
    #: The row's free-text `blocker` (GRPH-1945): what a person must do to clear it.
    blocker: str = ""
    #: Deliberately parked: a typed wait on a person (GRPH-1962). Not unfinished work.
    parked: bool = False
    #: What the server row says is missing for a build: `acceptance`, `touchpoints`.
    missing: tuple[str, ...] = ()
    #: Who holds it when `live` (claimed_by or review_claimed_by).
    held_by: str = ""
    #: The item's current head has a FAILED `suite_green` (GRPH-2104): "<sha12>: failing
    #: jobs: ...". Empty when the head is green, in progress, unattested or unknown.
    ci_red: str = ""


#: The predicate CI attests (`scripts/attest_ci.py`).
_SUITE = "suite_green"
_FAILING_JOBS = re.compile(r"failing jobs: ([^;]+)")


def _attestations(row: dict) -> list[dict]:
    return [e for e in row.get("evidence") or []
            if isinstance(e, dict) and e.get("kind") == "attestation"
            and str(e.get("commit") or "").strip()]


def _suite_rows(ev: dict) -> list[dict]:
    return [p for p in ev.get("predicates") or []
            if isinstance(p, dict) and p.get("name") == _SUITE]


def ci_red_on_head(row: dict) -> str:
    """`"<head sha12>: failing jobs: <jobs>"` when the item's CURRENT head has a failed
    `suite_green` and no passing one, else "" (GRPH-2104).

    The head is the row's `head_commit` when served, else the commit of its newest
    attestation: CI posts one (`ci_in_progress` first) at every head it runs on, so a push
    after a red run moves the head and the old failure stops answering for it. Read from the
    row alone, so the notice costs no second server read per item.
    """
    atts = _attestations(row)
    head = str(row.get("head_commit") or "").strip().lower()
    if not head and atts:
        head = str(atts[-1].get("commit")).strip().lower()
    if not head:
        return ""
    failed = ""
    for ev in atts:
        if str(ev.get("commit")).strip().lower() != head:
            continue
        for pred in _suite_rows(ev):
            if pred.get("passed"):
                return ""
            failed = str(pred.get("detail") or "") or "failed"
    if not failed:
        return ""
    m = _FAILING_JOBS.search(failed)
    jobs = m.group(1).strip() if m else "unnamed"
    return f"{head[:12]}: failing jobs: {jobs}"


#: The most of an item's blocker a stall reason carries (GRPH-1945).
BLOCKER_LIMIT = 200


def _short_blocker(text: str) -> str:
    flat = " ".join(str(text or "").split())
    if len(flat) <= BLOCKER_LIMIT:
        return flat
    return flat[:BLOCKER_LIMIT - 1].rstrip() + "\u2026"


@dataclass(frozen=True)
class Outcome:
    state: str
    #: item id -> why it is not moving. Filled for `stalled`, and for a `working` cycle whose
    #: only open items wait on CI (GRPH-2469), so the notice names the wait.
    reasons: dict[str, str] = field(default_factory=dict)


def _build_open(items: list[OpenItem]) -> list[OpenItem]:
    return [i for i in items if i.status != "done" and not i.walk]


def _ci_wait(item: OpenItem, review_waits: list[str]) -> str:
    """The CI wait line naming this review item, without its `<item>: ` prefix, or ""
    (GRPH-2469). A person's hold on the same item wins: it is not a CI wait."""
    if item.status != "review" or item.ci_red:
        return ""
    if any(w.startswith(f"{NEEDS_PERSON}{item.id}:") for w in review_waits):
        return ""
    for line in review_waits:
        if line.startswith(f"{item.id}: {CI_WAIT}"):
            return line.split(":", 1)[1].strip()
    return ""


#: GRPH-2912. The item tag that declares a touchpoint is a file the item creates:
#: `creates:fleet/src/gbfleet/newpkg/mod.py`. A drain delegates an item whose only
#: touchpoints are such files. A tag, not a touchpoint prefix: the touchpoint gate compares
#: touchpoints with the changed files, and a prefixed path would match none of them.
CREATES_TAG = "creates:"


def touchpoints_name_no_file(paths: list[str]) -> str:
    """The sentence when a touchpoint's top-level directory is in this repo and the path
    itself is not (GRPH-2701). The paths are in the sentence: a notice that only said a
    path was missing would send a planner looking for which one. The fix is in it too
    (GRPH-2912): a wrong path is corrected, a file the item creates is declared."""
    return (f"touchpoints name no file in this repo ({', '.join(str(p) for p in paths)}); "
            f"correct the path, or tag a file the item creates `{CREATES_TAG}<path>`")


def _missing_touchpoint_ids(rows: list[dict] | None) -> set[str]:
    return {str(r.get("item")) for r in rows or []
            if isinstance(r, dict) and r.get("item") and r.get("paths")}


def _no_file_reason(item_id: str, rows: list[dict] | None) -> str:
    for row in rows or []:
        if isinstance(row, dict) and str(row.get("item") or "") == item_id and row.get("paths"):
            return touchpoints_name_no_file(list(row["paths"]))
    return ""


def _reason_for(item: OpenItem, held: list[dict], dependency_holds: list[dict],
                review_waits: list[str], refused: list[dict], *,
                touchpoints_missing: list[dict] | None = None) -> str:
    for row in refused:
        if row.get("item") == item.id:
            return f"delegate refused: {row.get('reason') or 'refused'}"
    for row in dependency_holds:
        if row.get("item") == item.id:
            return f"held on dependency: {row.get('waiting_on') or 'unknown'}"
    for row in held:
        if item.id in (row.get("items") or []):
            who = ", ".join(str(h) for h in row.get("held_by") or []) or "unknown"
            because = "; ".join(str(b) for b in row.get("because") or [])
            return f"held by {who}" + (f" ({because})" if because else "")
    for line in review_waits:
        if line.startswith(f"{NEEDS_PERSON}{item.id}:"):
            return "needs a person: " + line[len(f"{NEEDS_PERSON}{item.id}:"):].strip()
    if item.status == "review" and item.ci_red:
        # GRPH-2104. A reviewer cannot sign a red head (`pr_ci_not_green`); a bounce can.
        return f"CI red on {item.ci_red} \u2014 bounce it to the builder"
    for line in review_waits:
        if line.startswith(f"{item.id}:"):
            return line.split(":", 1)[1].strip()
    if item.status == "review":
        return "in review, no live reviewer"
    # GRPH-2701. A path under a directory this repo has, that names no file, is why this
    # item is not moving. Said before the status fallback: "not ready: status backlog"
    # and "ready, not claimed this cycle" both read as ordinary, and that is how the
    # wrong path sat for hours.
    named = _no_file_reason(item.id, touchpoints_missing)
    if named:
        return named
    blocker = _short_blocker(item.blocker)
    if blocker:
        return f"not ready: {item.status}: {blocker}"
    if item.missing:
        return f"not ready: {item.status}: missing {', '.join(item.missing)}"
    if item.live:
        return f"held elsewhere: {item.status}, held by {item.held_by or 'unknown'}"
    if item.ready:
        return "ready, not claimed this cycle"
    return f"not ready: status {item.status}"


def reach_refused_ids(delegate_refused: list[dict] | None) -> set[str]:
    """The items whose delegation was refused for REACH (GRPH-2727).

    `_refusal_label` names a reach refusal `<event> (reach)` — the one an operator clears
    with an acknowledgement rather than a retry. Every other refusal keeps the server's
    sentence and is not this.
    """
    return {str(r.get("item")) for r in delegate_refused or []
            if isinstance(r, dict) and str(r.get("reason") or "").endswith("(reach)")}


def only_reach_refused(unfinished: dict[str, str] | set[str],
                       delegate_refused: list[dict] | None) -> bool:
    """Whether every remaining build item is reach-refused (GRPH-2727).

    Empty is not this: a PRD with nothing left is drained, not waiting on an
    acknowledgement. The quiet reading of an empty set must not name a state.
    """
    ids = reach_refused_ids(delegate_refused)
    return bool(unfinished) and all(i in ids for i in unfinished)


def unfinished(items: list[OpenItem], *, held: list[dict] | None = None,
               dependency_holds: list[dict] | None = None,
               review_waits: list[str] | None = None,
               delegate_refused: list[dict] | None = None,
               touchpoints_missing: list[dict] | None = None) -> dict[str, str]:
    """Every build item of the PRD that is neither done nor parked, and why (GRPH-1962).

    Empty means `until --prd` may exit `idle`: each item is done or waits on a person.
    Anything else is `stuck`. Reasons are read from the server rows, the same text a
    notice carries, so the notice and the exit agree.
    """
    # GRPH-2469. A review item waiting on CI is not stuck: CI answers on its own and the
    # server then hands it a reviewer.
    return {
        i.id: _reason_for(i, held or [], dependency_holds or [], review_waits or [],
                          delegate_refused or [], touchpoints_missing=touchpoints_missing)
        for i in _build_open(items)
        if not i.parked and not _ci_wait(i, review_waits or [])}


def classify(reason: str, items: list[OpenItem], *, spawned: int = 0,
             held: list[dict] | None = None,
             dependency_holds: list[dict] | None = None,
             review_waits: list[str] | None = None,
             delegate_refused: list[dict] | None = None,
             touchpoints_missing: list[dict] | None = None) -> Outcome:
    """Classify one cycle. `items` is every item of the PRD, done ones included."""
    open_items = _build_open(items)
    if reason in _DRAINED_REASONS or not open_items:
        return Outcome(DRAINED)
    # GRPH-2727. The exit `_finish` takes when only reach-refused items remain. Before the
    # spawned/live check: `spawned` counts the whole run, and a run that built other items
    # earlier still ends here once their work is done and only the refused items are left.
    # Parked items are not that remainder: `_finish` asks `unfinished`, which excludes them.
    # Counting a parked sibling here made the exit read `working`, and that notice clears
    # the alert the watcher is skipping on.
    active = [i for i in open_items if not i.parked]
    if reason == REACH_REFUSED_EXIT and not any(i.live for i in active) \
            and only_reach_refused({i.id for i in active}, delegate_refused):
        return Outcome(REACH_REFUSED, {
            i.id: _reason_for(i, held or [], dependency_holds or [],
                              review_waits or [], delegate_refused or [],
                              touchpoints_missing=touchpoints_missing)
            for i in active})
    if spawned or any(i.live for i in open_items):
        return Outcome(WORKING)
    # GRPH-2469. A review item whose hold only waits on CI is in flight, not stalled: once
    # `suite_green` lands on its head the next cycle gets it a reviewer. Its reason is still
    # carried, so the notice names the CI wait.
    on_ci = {i.id: _ci_wait(i, review_waits or []) for i in open_items}
    on_ci = {k: v for k, v in on_ci.items() if v}
    if on_ci and all(i.id in on_ci for i in open_items):
        return Outcome(WORKING, on_ci)
    if reason in _STALLED_REASONS or reason in _IDLE_REASONS:
        # A ready item whose touchpoints name no file here is not work this cycle can
        # claim. Counting it as working is the idle that never says why (GRPH-2701).
        named = _missing_touchpoint_ids(touchpoints_missing)
        if any(i.ready and i.id not in named for i in open_items) \
                and reason in _IDLE_REASONS and not delegate_refused:
            return Outcome(WORKING)
        reasons = {
            i.id: _reason_for(i, held or [], dependency_holds or [],
                              review_waits or [], delegate_refused or [],
                              touchpoints_missing=touchpoints_missing)
            for i in open_items}
        # GRPH-2727. A stall whose every non-parked open item is reach-refused is the
        # reach_refused state, whatever exit reason carried it here: no retry moves these
        # items, and the watcher reads the notice as finished for the PRD. Parked waits
        # are not that remainder (`unfinished` excludes them); naming them here would keep
        # the stall and the watcher would start the PRD again.
        parked = {i.id for i in open_items if i.parked}
        moving = {k: v for k, v in reasons.items() if k not in parked}
        if only_reach_refused(moving, delegate_refused):
            return Outcome(REACH_REFUSED, moving)
        return Outcome(STALLED, reasons)
    return Outcome(WORKING)


def scope_state(items: list[OpenItem], *, seated: bool = False, closed: bool = False,
                dependency_holds: list[dict] | None = None,
                review_waits: list[str] | None = None,
                delegate_refused: list[dict] | None = None,
                touchpoints_missing: list[dict] | None = None) -> Outcome:
    """One scope of a multi-scope drain, read while the drain keeps running (GRPH-2399).

    `classify` reads a whole run's exit; a drain does not exit when one scope runs dry, so
    this asks the question of the scope alone. `drained` (the scope may leave the drain): the
    PRD is closed, or every build item is done. `working`: a seat of this drain is on it
    (`seated`), or an open item is held by anyone (a live lease), ready to seat, or in review
    (unsigned work, which the drain staffs). Anything else is `stalled`, each open item
    named with why it is not moving — the same reasons a single-PRD notice carries.
    """
    open_items = _build_open(items)
    if closed or not open_items:
        return Outcome(DRAINED)
    refused = {str(r.get("item")) for r in delegate_refused or []}
    held = {str(r.get("item")) for r in dependency_holds or []}
    named = _missing_touchpoint_ids(touchpoints_missing)
    if seated or any(i.live or i.status == "review"
                     or (i.ready and i.id not in refused and i.id not in held
                         and i.id not in named)
                     for i in open_items):
        return Outcome(WORKING)
    reasons = {
        i.id: _reason_for(i, [], dependency_holds or [], review_waits or [],
                          delegate_refused or [], touchpoints_missing=touchpoints_missing)
        for i in open_items}
    # GRPH-2727. The same reading `classify` gives a single-PRD run. A watcher's PRDs share
    # one drain, so this is the only place its scopes' outcomes come from.
    parked = {i.id for i in open_items if i.parked}
    moving = {k: v for k, v in reasons.items() if k not in parked}
    if only_reach_refused(moving, delegate_refused):
        return Outcome(REACH_REFUSED, moving)
    return Outcome(STALLED, reasons)


#: GRPH-2118. Consecutive children of one adapter that exit without registering before the
#: drain calls that adapter dead for the run. One is a flake; three in a row is a vendor that
#: refuses every call (a 403 on the model), and every further spawn burns a seat to say so.
ADAPTER_DEAD_AFTER = 3
#: The exit `until` takes when every adapter it could spawn on is dead.
ADAPTER_DEAD = "adapter-dead"


@dataclass
class AdapterHealth:
    """Per-adapter never-registered streaks for one run (GRPH-2118).

    A registered child resets its adapter's streak; only CONSECUTIVE unregistered exits
    count. `dead` maps an adapter to the reason it was marked, and is never cleared within
    the run: the account that answered 403 three times does not start answering by itself.
    """

    after: int = ADAPTER_DEAD_AFTER
    streak: dict[str, int] = field(default_factory=dict)
    last_said: dict[str, str] = field(default_factory=dict)
    dead: dict[str, str] = field(default_factory=dict)
    #: GRPH-2665. Consecutive model-limit exits per (adapter, casefolded model), and the
    #: models this run is holding until the vendor's reset. A hold never writes `dead`:
    #: the other models on that adapter keep spawning.
    model_streak: dict[tuple[str, str], int] = field(default_factory=dict)
    limited: dict[tuple[str, str], "ModelHold"] = field(default_factory=dict)

    def registered(self, adapter: str) -> None:
        if adapter:
            self.streak[adapter] = 0

    def unregistered(self, adapter: str, said: str = "") -> str | None:
        """Count one exit. Returns the dead reason the first time the streak reaches `after`."""
        if not adapter:
            return None
        self.streak[adapter] = self.streak.get(adapter, 0) + 1
        if said:
            self.last_said[adapter] = said
        if adapter in self.dead or self.streak[adapter] < self.after:
            return None
        reason = dead_adapter_reason(adapter, self.last_said.get(adapter, ""),
                                     self.streak[adapter])
        self.dead[adapter] = reason
        return reason

    def is_dead(self, adapter: str) -> bool:
        return bool(adapter) and adapter in self.dead

    def note_model_limit(self, adapter: str, model: str, *, display: str = "",
                         reset_text: str = "", reset_at: datetime | None = None,
                         said: str = "") -> "ModelHold | None":
        """Count one model-usage-limit exit (GRPH-2665).

        The streak is per (adapter, model), never per adapter. At `after`, store the hold
        and return it the first time. A later exit for a model already held returns None
        and does not touch `dead`. An empty adapter or model is not a hold: that would
        read as every tier on the adapter being limited.
        """
        key_model = (model or "").casefold()
        if not adapter or not key_model:
            return None
        key = (adapter, key_model)
        if key in self.limited:
            return None
        self.model_streak[key] = self.model_streak.get(key, 0) + 1
        if self.model_streak[key] < self.after:
            return None
        hold = ModelHold(
            adapter=adapter,
            model=key_model,
            display=(display or model).strip() or key_model,
            reset_text=(reset_text or "").strip(),
            reset_at=reset_at,
            said=said,
        )
        self.limited[key] = hold
        return hold

    def model_unavailable(self, adapter: str, model: str,
                          now: datetime | None = None) -> bool:
        """True when `model` on `adapter` is held and the reset has not arrived.

        An empty lane model is not the limited model. A hold whose reset could not be
        read stays unavailable: treating it as free now is the quiet reading.
        """
        return self.matching_hold(adapter, model, now) is not None

    def matching_hold(self, adapter: str, model: str,
                      now: datetime | None = None) -> "ModelHold | None":
        if not adapter or not model:
            return None
        now = now or wall_now()
        for (held_adapter, held_model), hold in self.limited.items():
            if held_adapter != adapter or not model_matches(model, held_model):
                continue
            if hold.reset_at is None or now < hold.reset_at:
                return hold
        return None

    def release_expired(self, now: datetime | None = None) -> list["ModelHold"]:
        """Drop holds whose reset has arrived. An unreadable reset stays held."""
        now = now or wall_now()
        released: list[ModelHold] = []
        for key, hold in list(self.limited.items()):
            if hold.reset_at is not None and now >= hold.reset_at:
                released.append(hold)
                del self.limited[key]
                self.model_streak.pop(key, None)
        return released


def dead_adapter_reason(adapter: str, said: str, count: int = ADAPTER_DEAD_AFTER) -> str:
    """`qwen-code: [API Error: 403 Access to model denied...]` — the adapter and its own words."""
    said = _short_blocker(said)
    if said:
        return f"{adapter}: {said}"
    return f"{adapter}: {count} children in a row exited without registering and printed nothing"


# ---- GRPH-2665: one model's usage limit is not a dead adapter ----
#
# A claude child that prints `You've hit your Fable limit · resets Dec 20 at 8am
# (America/New_York)` has used up Fable. Sonnet and Opus on the same account still
# start. "session" is the account limit (GRPH-829), not a model name, and a line with
# no model name is not this either. The reset is parsed so the item can be offered
# again after it; a reset that cannot be read stays held, because "available now" is
# the reading an unreadable clock must not give.

_NOT_A_MODEL = frozenset({"session"})
_MODEL_LIMIT = re.compile(
    r"you['’]ve\s+hit\s+your\s+(?P<model>[A-Za-z][\w.+-]*)\s+limit\b"
    r"(?:\s*[·•|]\s*|\s+)resets\s+(?P<reset>.+?)\s*$",
    re.IGNORECASE,
)
_MONTHS = {name: index for index, name in enumerate(
    ("jan", "feb", "mar", "apr", "may", "jun", "jul", "aug", "sep", "oct", "nov", "dec"),
    start=1)}
_DATED_RESET = re.compile(
    r"(?P<mon>Jan|Feb|Mar|Apr|May|Jun|Jul|Aug|Sep|Oct|Nov|Dec)[a-z]*\s+"
    r"(?P<day>\d{1,2})\s+at\s+"
    r"(?P<hour>\d{1,2})(?::(?P<min>\d{2}))?\s*(?P<ampm>am|pm)"
    r"(?:\s*\((?P<tz>[A-Za-z0-9_./+-]+)\))?",
    re.IGNORECASE,
)
_CLOCK_RESET = re.compile(
    r"(?P<hour>\d{1,2})(?::(?P<min>\d{2}))?\s*(?P<ampm>am|pm)"
    r"(?:\s*\((?P<tz>[A-Za-z0-9_./+-]+)\))?",
    re.IGNORECASE,
)


def wall_now() -> datetime:
    """The clock a hold is compared to. Tests replace this; the drain does not."""
    return datetime.now(timezone.utc)


@dataclass(frozen=True)
class ModelLimit:
    """A vendor line that names one model and when that model comes back."""

    model: str
    reset_text: str
    #: None when the reset words could not be placed on a clock. The hold still stands.
    reset_at: datetime | None


@dataclass(frozen=True)
class ModelHold:
    """One adapter's model, unavailable until `reset_at` (or for this process)."""

    adapter: str
    #: Casefolded, the key the streak is stored under.
    model: str
    #: The vendor's own spelling (`Fable`).
    display: str
    reset_text: str
    reset_at: datetime | None
    said: str = ""


def model_matches(lane_model: str, limited_model: str) -> bool:
    """True when a tier's model is the limited one.

    Tokens, not a substring: `opus` does not match `fable`, and `claude-fable` does.
    An empty lane model matches nothing.
    """
    limited = (limited_model or "").casefold()
    if not limited or not (lane_model or "").strip():
        return False
    tokens = [tok for tok in re.split(r"[^a-z0-9]+", lane_model.casefold()) if tok]
    return limited in tokens


def parse_model_limit(text: str, *, now: datetime | None = None) -> ModelLimit | None:
    """The model and reset in a usage-limit line, or None when it is not one.

    `You've hit your session limit` is the account (GRPH-829), so the model name
    `session` is not a model. A line with no model name is not one either.
    """
    match = _MODEL_LIMIT.search(str(text or "").strip())
    if match is None:
        return None
    model = match.group("model")
    if model.casefold() in _NOT_A_MODEL:
        return None
    reset_text = match.group("reset").strip()
    return ModelLimit(model=model, reset_text=reset_text,
                      reset_at=_parse_reset(reset_text, now or wall_now()))


def hold_sentence(hold: ModelHold) -> str:
    """The notice: the model, and the vendor's reset or that it could not be read."""
    if hold.reset_at is None:
        when = "the reset could not be read"
        if hold.reset_text:
            when = f"{when} ({hold.reset_text})"
    else:
        when = hold.reset_text or hold.reset_at.isoformat()
    return f"{hold.display} on {hold.adapter} is at its usage limit until {when}"


def models_limited_view(health: AdapterHealth) -> dict[str, dict[str, dict]]:
    """`{adapter: {model: {model, reset, until, unreadable}}}` for the summary.

    Always built from the holds that were recorded. An empty dict means the run looked
    and is holding no model; a missing key would read the same way.
    """
    view: dict[str, dict[str, dict]] = {}
    for (adapter, model), hold in sorted(health.limited.items()):
        view.setdefault(adapter, {})[model] = {
            "model": hold.display,
            "reset": hold.reset_text if hold.reset_at is not None else "",
            "until": hold.reset_at.isoformat() if hold.reset_at is not None else "",
            "unreadable": hold.reset_at is None,
        }
    return view


def model_limits_path(state: Path | str | None) -> Path | None:
    """Where holds persist between `until` processes. None when the run has no state dir."""
    if not state:
        return None
    return Path(state) / "model-limits.json"


def load_model_limits(health: AdapterHealth, state: Path | str | None,
                      now: datetime | None = None) -> None:
    """Read holds written by an earlier process. A missing file is no holds.

    An expired hold is dropped on the way in, so the next process offers the item.
    A row whose reset cannot be placed is not a hold: this process would never be
    able to offer the item again, and the child that hits the limit will say so.
    """
    path = model_limits_path(state)
    if path is None or not path.is_file():
        return
    now = now or wall_now()
    try:
        got = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError, UnicodeError):
        return
    rows = got.get("holds") if isinstance(got, dict) else None
    if not isinstance(rows, list):
        return
    for row in rows:
        if not isinstance(row, dict):
            continue
        adapter = str(row.get("adapter") or "")
        model = str(row.get("model") or "").casefold()
        reset_at = _parse_iso(row.get("until"))
        if not adapter or not model or reset_at is None or now >= reset_at:
            continue
        key = (adapter, model)
        health.limited[key] = ModelHold(
            adapter=adapter, model=model,
            display=str(row.get("display") or model),
            reset_text=str(row.get("reset") or ""),
            reset_at=reset_at,
            said=str(row.get("said") or ""),
        )
        health.model_streak[key] = max(health.model_streak.get(key, 0), health.after)


def save_model_limits(health: AdapterHealth, state: Path | str | None) -> None:
    """Write the holds a later process must still honour. Best effort.

    A hold whose reset could not be read stays in this process only: persisting it
    would keep the item out of every later process with no clock that ends it.
    """
    path = model_limits_path(state)
    if path is None:
        return
    rows = []
    for (adapter, model), hold in sorted(health.limited.items()):
        if hold.reset_at is None:
            continue
        rows.append({
            "adapter": adapter,
            "model": model,
            "display": hold.display,
            "reset": hold.reset_text,
            "until": hold.reset_at.isoformat(),
            "said": hold.said,
        })
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps({"holds": rows}), encoding="utf-8")
    except OSError:
        pass


def _parse_iso(value) -> datetime | None:
    if not isinstance(value, str) or not value.strip():
        return None
    try:
        parsed = datetime.fromisoformat(value.strip())
    except ValueError:
        return None
    if parsed.tzinfo is None:
        return None
    return parsed


def _parse_reset(text: str, now: datetime) -> datetime | None:
    """A dated or clock-only vendor reset, in the zone the vendor named.

    The year is this year when that instant is still ahead, otherwise next year.
    A clock with no date is today in that zone, or tomorrow once it has passed.
    No zone, or a zone this interpreter does not know, is not a time.
    """
    dated = _DATED_RESET.search(text)
    if dated is not None:
        return _placed_reset(dated, now, with_date=True)
    clock = _CLOCK_RESET.search(text)
    if clock is not None:
        return _placed_reset(clock, now, with_date=False)
    return None


def _placed_reset(match: re.Match, now: datetime, *, with_date: bool) -> datetime | None:
    zone = _zone(match.group("tz"))
    clock = _clock_hm(match.group("hour"), match.group("min"), match.group("ampm"))
    if zone is None or clock is None:
        return None
    hour, minute = clock
    local_now = now.astimezone(zone)
    if not with_date:
        candidate = local_now.replace(hour=hour, minute=minute, second=0, microsecond=0)
        if candidate <= now:
            candidate += timedelta(days=1)
        return candidate
    month = _MONTHS.get(match.group("mon").casefold()[:3])
    if month is None:
        return None
    try:
        day = int(match.group("day"))
        candidate = datetime(local_now.year, month, day, hour, minute, tzinfo=zone)
    except ValueError:
        return None
    if candidate <= now:
        try:
            candidate = candidate.replace(year=candidate.year + 1)
        except ValueError:
            return None
    return candidate


def _zone(name: str | None) -> ZoneInfo | None:
    if not name or not str(name).strip():
        return None
    try:
        return ZoneInfo(str(name).strip())
    except (KeyError, ValueError, OSError):
        return None


def _clock_hm(hour: str, minute: str | None, ampm: str) -> tuple[int, int] | None:
    try:
        h = int(hour)
        m = int(minute or 0)
    except (TypeError, ValueError):
        return None
    if h < 1 or h > 12 or m > 59:
        return None
    mark = ampm.casefold()
    if mark == "pm" and h != 12:
        h += 12
    elif mark == "am" and h == 12:
        h = 0
    elif mark not in ("am", "pm"):
        return None
    return h, m


# ---- GRPH-2428: a drain that makes no progress stops and tells a person ----
#
# Seen on drain GBC-P24: about 80 passes in a row with the same summary (`review-unsigned`,
# `spawned: 3`, every child `touched: []`) at about $0.45 a pass, while the service reported
# `running`. GRPH-2426 fixed that cause and backs off fruitless passes; this is the backstop
# for any cause. A pass that spawned children and moved nothing counts one; any movement
# resets the count. At `NO_PROGRESS_AFTER` the drain stops spawning for the items involved,
# writes why on each of them and raises one notice.

#: Consecutive no-progress passes before the drain stops spawning for their items.
NO_PROGRESS_AFTER = 3
#: Marks a blocker this backstop wrote, so a person's own blocker is never overwritten and a
#: cleared blocker is read as "a person let it go again".
NO_PROGRESS_MARK = "[gbfleet:no-progress]"
#: The most refusal lines a record keeps.
_REFUSALS_KEPT = 10


@dataclass(frozen=True)
class PassFacts:
    """What one `until` pass did, as the counter needs it. Built by `until`; pure here."""

    spawned: int = 0
    #: Branches this pass measured with at least one changed file.
    commits: int = 0
    #: Merges this pass completed.
    merges: int = 0
    #: Children that claimed a build item: that claim moved the item to `in_progress`.
    build_claims: int = 0
    #: `{item: status}` read before the pass and after it. A status read that failed is
    #: absent from `after`, and then the pass is `unknown`, never "no change". An item with
    #: no `before` (first seen this pass) is compared with nothing.
    before: dict = field(default_factory=dict)
    after: dict = field(default_factory=dict)
    #: Items the pass was about: the rows its children were spawned for or held.
    items: tuple = ()
    #: What the server told the children (or the supervisor) when it refused them.
    refusals: tuple = ()
    tokens: int = 0
    unreported: int = 0


def progress_of(facts: PassFacts) -> list[str]:
    """The kinds of progress the pass made: `commit`, `merge`, `status`. Empty is none."""
    kinds = []
    if facts.commits:
        kinds.append("commit")
    if facts.merges:
        kinds.append("merge")
    if facts.build_claims or any(
            status and item in facts.after and facts.after[item] != status
            for item, status in facts.before.items()):
        # A sign-off is a status change (review -> done), so it is counted here.
        kinds.append("status")
    return kinds


def _unread(facts: PassFacts) -> bool:
    """A status the pass could not read afterwards: unknown, which is not "unchanged"."""
    return any(item not in facts.after for item in (*facts.items, *facts.before))


def no_progress_reason(stall: dict) -> str:
    """One sentence for the notice, the item blocker and `service status`."""
    n = int(stall.get("count") or 0)
    spend = stall.get("spend") or {}
    said = "; ".join(stall.get("refusals") or []) or "nothing the supervisor could read"
    unreported = int(spend.get("unreported") or 0)
    cost = f"{int(spend.get('tokens') or 0)} tokens over {int(spend.get('children') or 0)} " \
           "children" + (f" ({unreported} did not report)" if unreported else "")
    return (f"no progress for {n} passes in a row (no commit, sign-off, merge or status "
            f"change); spent {cost}; the children were told: {_short_blocker(said)}")


def note_pass(record: dict | None, facts: PassFacts, *,
              after: int = NO_PROGRESS_AFTER) -> tuple[dict, str]:
    """Count one pass into `record`. Returns `(new record, event)`.

    `event` is `progress` (count reset, and a stall is over), `counted`, `stalled` (this
    pass reached `after`: stop its items and notify, once) or `unchanged` (spawned nothing,
    spawned for no item it can name, or a status could not be read — none is evidence of no
    progress).

    The record: `count`, `items`, `refusals`, `spend` and `statuses` are the running count.
    `stall` is the stall in force (`count`, `items`, `refusals`, `spend`, `reason`): set by
    the pass that reaches `after`, dropped by progress. The count starts again from zero
    after a stall, so further passes that go nowhere on OTHER items stall again and stop
    those too. `stopped` (the items the drain no longer spawns for) is `until`'s to write
    and lift; it is carried through untouched, and progress elsewhere does not lift it.
    """
    old = dict(record or {})
    stopped = {"stopped": old["stopped"]} if old.get("stopped") else {}
    if progress_of(facts):
        return {"count": 0, **stopped}, "progress"
    if not facts.spawned or not facts.items or _unread(facts):
        return old, "unchanged"
    count = int(old.get("count") or 0) + 1
    items = list(old.get("items") or [])
    items += [i for i in facts.items if i not in items]
    refusals = list(old.get("refusals") or [])
    refusals += [r for r in facts.refusals if r and r not in refusals]
    refusals = refusals[-_REFUSALS_KEPT:]
    spend = dict(old.get("spend") or {})
    spend = {"tokens": int(spend.get("tokens") or 0) + int(facts.tokens or 0),
             "children": int(spend.get("children") or 0) + int(facts.spawned or 0),
             "unreported": int(spend.get("unreported") or 0) + int(facts.unreported or 0)}
    statuses = {**(old.get("statuses") or {}), **facts.after}
    if count < after:
        new = {"count": count, "items": items, "refusals": refusals, "spend": spend,
               "statuses": statuses, **stopped}
        if old.get("stall"):
            new["stall"] = old["stall"]
        return new, "counted"
    stall = {"count": count, "items": items, "refusals": refusals, "spend": spend}
    stall["reason"] = no_progress_reason(stall)
    return {"count": 0, "statuses": statuses, "stall": stall, **stopped}, "stalled"


def no_progress_blocker(stall: dict) -> str:
    """The blocker written on each stopped item. A person clears it to let the drain retry.

    It says "a person": the server refuses a blocker that names nothing it waits on
    (`build.blocker_names_what_it_waits_on`), and a blocker naming a person is never turned
    into a dependency on the item keys the quoted refusals happen to mention.
    """
    return (f"gbfleet stopped spawning for this item and it now waits on a person: "
            f"{stall.get('reason') or ''}. Clear this blocker (and move the item back to "
            f"next if it reads blocked) to let the drain try again. {NO_PROGRESS_MARK}")


def is_no_progress_blocker(blocker: str) -> bool:
    """Whether this backstop wrote the blocker."""
    return NO_PROGRESS_MARK in str(blocker or "")


#: What a stopped item's wait line says after its id.
_STOP_LINE = ": stopped: "


def stopped_items(record: dict | None) -> dict[str, str]:
    """`{item: wait line}` for the items the record keeps the drain from spawning for."""
    out: dict[str, str] = {}
    for item, entry in sorted(((record or {}).get("stopped") or {}).items()):
        why = entry.get("reason") if isinstance(entry, dict) else ""
        out[str(item)] = f"{item}{_STOP_LINE}{_short_blocker(why or 'no progress')}"
    return out


def is_stop_line(line: str) -> bool:
    """Whether `line` is a `stopped_items` wait line: the stop itself, not a refusal."""
    return _STOP_LINE in str(line or "")


# ---- GRPH-2457: where an item's time went, stage by stage ----
#
# Each pass reads the rows it touched and names the stage each is in. The time since the
# item was last seen is charged to the stage it was in THEN: what was true over that span is
# what the earlier read said, and the later read only says where it went next. Pure here;
# `until` reads the rows, supplies the clock and persists the record between processes.

WAITING_TO_BE_PICKED = "waiting_to_be_picked"
BUILDING = "building"
WAITING_ON_CI = "waiting_on_ci"
WAITING_FOR_REVIEWER = "waiting_for_reviewer"
REVIEWING = "reviewing"
WAITING_TO_MERGE = "waiting_to_merge"
#: The stages, in the order an item goes through them.
STAGES = (WAITING_TO_BE_PICKED, BUILDING, WAITING_ON_CI, WAITING_FOR_REVIEWER, REVIEWING,
          WAITING_TO_MERGE)
#: Merged: the item has left every stage, and its totals are final.
COMPLETE = "complete"
#: `done`, and no merger of this drain is going to merge it: the drain does not merge, its
#: merger gave the item up, or the item is not a merge candidate. Final like `COMPLETE`, and
#: said apart from it, so "waiting to merge 0s" is not read as a merge that took no time.
DONE_UNMERGED = "done_unmerged"
#: The readings after which an item is no longer tracked.
FINAL = (COMPLETE, DONE_UNMERGED)
#: A status no stage covers (`backlog`, `blocked`, `next` under a blocker): the item waits
#: on a person, and time there is charged to no stage.
PARKED = ""


def ci_green_on_head(row: dict) -> bool:
    """Whether the item's current head has a passing `suite_green` (the same head rule as
    `ci_red_on_head`). Unattested, in progress and red are all "not green"."""
    atts = _attestations(row)
    head = str(row.get("head_commit") or "").strip().lower()
    if not head and atts:
        head = str(atts[-1].get("commit")).strip().lower()
    if not head:
        return False
    return any(pred.get("passed")
               for ev in atts if str(ev.get("commit")).strip().lower() == head
               for pred in _suite_rows(ev))


def stage_of(row: dict, *, merged: bool = False, merging: bool = False) -> str:
    """The stage `row` is in, a `FINAL` reading, or `PARKED`.

    `merged`: its merge landed, by any route the caller can read (this drain's merger, or a
    merge receipt on the row). `merging`: a merger of this drain is still going to try. A
    `done` row with neither is `DONE_UNMERGED`, never `WAITING_TO_MERGE`: nothing here ends
    that wait, so it would be charged on every pass for ever.
    """
    status = str(row.get("status") or "")
    if status == "next":
        return PARKED if str(row.get("blocker") or "").strip() else WAITING_TO_BE_PICKED
    if status == "in_progress":
        return BUILDING
    if status == "review":
        if str(row.get("review_claimed_by") or "").strip():
            return REVIEWING
        return WAITING_FOR_REVIEWER if ci_green_on_head(row) else WAITING_ON_CI
    if status == "done":
        if merged:
            return COMPLETE
        return WAITING_TO_MERGE if merging else DONE_UNMERGED
    return PARKED


def note_stages(record: dict | None, seen: dict[str, str], now: float, *,
                verification: dict | None = None,
                ) -> tuple[dict, dict[str, dict[str, float]], list[dict]]:
    """Charge the time since each item was last seen to the stage it was in then.

    `seen` is `{item: reading}` for the items this pass read (an unread item is absent and
    keeps its last reading, so the next read charges the whole span). Returns
    `(new record, {item: {stage: seconds}} for this pass, [completed])`. A completed entry is
    `{item, completed_at, merged, totals}`; the newest also becomes the record's
    `last_completed`, and the item leaves the record.

    An item first seen this pass is charged nothing, and one first seen `FINAL` or `PARKED`
    is not tracked at all: there is nothing of it to report. A tracked item read `PARKED`
    keeps its totals and takes that reading, so the span up to this read goes to the stage
    it was in and the span after it goes to no stage.
    """
    old = dict(record or {})
    items = {k: dict(v) for k, v in (old.get("items") or {}).items() if isinstance(v, dict)}
    this_pass: dict[str, dict[str, float]] = {}
    completed: list[dict] = []
    for item, stage in sorted(seen.items()):
        entry = items.get(item)
        if entry is None:
            if stage in STAGES:
                items[item] = {"stage": stage, "at": float(now), "totals": {}}
            continue
        totals = dict(entry.get("totals") or {})
        was = str(entry.get("stage") or "")
        at = entry.get("at")
        span = max(0.0, float(now) - float(now if at is None else at))
        if was in STAGES and span:
            this_pass[item] = {was: span}
            totals[was] = float(totals.get(was) or 0) + span
        if stage in FINAL:
            items.pop(item, None)
            completed.append({"item": item, "completed_at": float(now),
                              "merged": stage == COMPLETE,
                              "totals": {s: totals[s] for s in STAGES if s in totals}})
            continue
        if stage not in STAGES and not totals:
            items.pop(item, None)      # parked with nothing measured: nothing to keep
            continue
        items[item] = {"stage": stage if stage in STAGES else PARKED, "at": float(now),
                       "totals": totals}
    new: dict = {"items": items}
    last = completed[-1] if completed else old.get("last_completed")
    if last:
        new["last_completed"] = last
    if verification is not None:
        # The caller moves this snapshot to the rotating log before persisting
        # stage totals. Keep only join keys, never a full receipt or review text.
        rows = verification["rows"]
        new["verification"] = {
            "at": now, "project_id": verification["project_id"],
            "ready": verification["ready"], "unread": verification["unread"],
            "items": {item: _verification_item(row) for item, row in rows.items()},
        }
        if verification.get("merged"):
            # Merged since the last pass: no row was read, the merger's verdict names the PR.
            new["verification"]["merged"] = dict(verification["merged"])
    return new, this_pass, completed


def _clock(seconds: float) -> str:
    """`1h02m03s`, `4m05s`, `6s`."""
    s = int(round(float(seconds or 0)))
    h, rest = divmod(s, 3600)
    m, s = divmod(rest, 60)
    if h:
        return f"{h}h{m:02d}m{s:02d}s"
    if m:
        return f"{m}m{s:02d}s"
    return f"{s}s"


def stage_totals_line(last: dict | None) -> str:
    """One line naming each stage's total for a completed item, in stage order, every stage
    named (0s included, so a missing stage reads as "took no time", not "not measured"). An
    item that ended at `done` without a merge says so: its merge wait was not measured."""
    if not last:
        return ""
    totals = last.get("totals") or {}
    parts = [f"{s.replace('_', ' ')} {_clock(totals.get(s) or 0)}" for s in STAGES]
    total = sum(float(totals.get(s) or 0) for s in STAGES)
    tail = f"total {_clock(total)}"
    if last.get("merged") is False:
        tail += "; done, not merged by this drain"
    return f"{last.get('item')}: {', '.join(parts)} ({tail})"


# ---- GRPH-2844: per merge, what became of the siblings that share its files ----------------
#
# P143 "Telemetry". `until_review.rebase_siblings` answers one sibling at a time, and a
# conflict is resolved later, by a child, often in another run of the drain. This is the
# arithmetic that adds those up per merged item. It reads and writes nothing.
#
# A record is `{"merges": {merged item: {"commit", "read", "siblings": {item: {"outcome",
# "old"}}, "resolved": {item: head}, "logged": the counts last logged}}}`.

#: Outcomes of a sibling whose replay ran (`until_review.REBASE_*`). `handed_off` is a
#: conflict an earlier run already gave to a child: the same conflict, seen again.
_REPLAYED = {"clean": "clean", "conflict": "conflicted", "handed_off": "conflicted"}
#: Merges kept in the record once nothing about them is still open.
REBASE_MERGES_KEPT = 200


def note_rebases(record: dict | None, merged: str, commit: str, results: list,
                 *, read: bool) -> dict:
    """The record with one pass over the siblings of `merged` added.

    `results` are that pass's `SiblingRebase` rows. `read` is whether every sibling was
    looked at: without it a count of 0 is "not looked", which `rebase_counts` says. A
    sibling that replayed keeps that answer over a later `live` or `moved`.
    """
    new = {"merges": dict((record or {}).get("merges") or {})}
    entry = dict(new["merges"].get(merged) or {})
    siblings = dict(entry.get("siblings") or {})
    for got in results or []:
        had = (siblings.get(got.item) or {}).get("outcome")
        if had in _REPLAYED and got.outcome not in _REPLAYED:
            continue
        siblings[got.item] = {"outcome": got.outcome, "old": got.old}
    entry.update(commit=commit or entry.get("commit") or "", siblings=siblings,
                 read=bool(read or entry.get("read")),
                 resolved=dict(entry.get("resolved") or {}))
    new["merges"][merged] = entry
    return new


def open_conflicts(record: dict | None) -> list[tuple[str, str, dict]]:
    """`(merged, sibling, entry)` for each conflicted sibling no child has resolved yet."""
    return [(merged, item, entry)
            for merged, entry in ((record or {}).get("merges") or {}).items()
            for item, sib in (entry.get("siblings") or {}).items()
            if _REPLAYED.get(sib.get("outcome")) == "conflicted"
            and item not in (entry.get("resolved") or {})]


def note_resolved(record: dict | None, merged: str, item: str, head: str) -> dict:
    """The record with the conflict of `item` against `merged` resolved at `head`."""
    new = {"merges": dict((record or {}).get("merges") or {})}
    entry = dict(new["merges"].get(merged) or {})
    entry["resolved"] = {**(entry.get("resolved") or {}), item: head}
    new["merges"][merged] = entry
    return new


def rebase_counts(entry: dict) -> dict:
    """The counts of one merge: `rebased` (siblings replayed onto the trunk) is `clean` plus
    `conflicted`; `resolved` is how many of the conflicted ones a child has resolved so far;
    `not_rebased` is siblings left on purpose or that failed.

    `complete` is False when some sibling was not looked at. The four counts are then None if
    nothing at all was seen: 0 would say that no sibling needed anything.
    """
    siblings = entry.get("siblings") or {}
    kinds = [_REPLAYED.get(sib.get("outcome")) for sib in siblings.values()]
    clean, conflicted = kinds.count("clean"), kinds.count("conflicted")
    complete = bool(entry.get("read"))
    known = complete or bool(siblings)
    return {"rebased": clean + conflicted if known else None,
            "clean": clean if known else None,
            "conflicted": conflicted if known else None,
            "resolved": len(entry.get("resolved") or {}) if known else None,
            "not_rebased": {i: str(sib.get("outcome") or "") for i, sib in sorted(siblings.items())
                            if sib.get("outcome") not in _REPLAYED},
            "complete": complete}


def rebase_counts_line(merged: str, counts: dict) -> str:
    """The drain log's sentence for one merge."""
    if counts["rebased"] is None:
        return (f"{merged} merged: its siblings could not be read, so how many were rebased "
                "is not known")
    line = (f"{merged} merged: {counts['rebased']} sibling(s) rebased, {counts['clean']} clean, "
            f"{counts['conflicted']} conflicted, {counts['resolved']} resolved by a child")
    left = counts["not_rebased"]
    if left:
        line += "; not rebased: " + ", ".join(f"{i} ({why})" for i, why in left.items())
    if not counts["complete"]:
        line += "; not every sibling could be read, so these are the ones that were"
    return line


def unlogged_rebases(record: dict | None) -> tuple[dict, list[tuple[str, dict]]]:
    """`(record, [(merged, counts)])`: the merges whose counts changed since they were last
    logged, marked as logged in the record returned."""
    new = {"merges": dict((record or {}).get("merges") or {})}
    out: list[tuple[str, dict]] = []
    for merged, entry in new["merges"].items():
        counts = rebase_counts(entry)
        if entry.get("logged") != counts:
            new["merges"][merged] = {**entry, "logged": counts}
            out.append((merged, counts))
    return new, out


def trim_rebases(record: dict | None) -> dict:
    """The record without its oldest settled merges. One with an open conflict is kept: the
    child that resolves it may come back days later."""
    merges = dict((record or {}).get("merges") or {})
    waiting = {merged for merged, _item, _entry in open_conflicts(record)}
    settled = [m for m in merges if m not in waiting]
    for merged in settled[:max(0, len(settled) - REBASE_MERGES_KEPT)]:
        del merges[merged]
    return {"merges": merges}


# GRPH-2950. The cycle observes. Rebuilding a window, particularly reading GitHub
# job graphs, belongs outside the drain. Nothing in this report is a CI verdict.
def _verification_item(row: dict) -> dict:
    """Match the exact reviewed head to a run, without depending on receipt prose."""
    evidence = _attestations(row)
    head = row.get("head_commit") or (evidence[-1]["commit"] if evidence else None)
    refs = set()
    signed = False
    for ev in evidence:
        if ev["commit"] != head:
            continue
        if ev.get("adapter") == "fleet.sign_off":
            signed = True
        if ev.get("adapter") == "github-actions" and any(
                p.get("passed") is True for p in _suite_rows(ev)):
            match = re.search(r"/([^/]+/[^/]+)/actions/runs/(\d+)/attempts/(\d+)$",
                              str(ev.get("run_ref") or ""))
            if match:
                refs.add(match.groups())
    reviewer = row.get("review_claimed_by") or (row.get("reviewed_by") if signed else None)
    accepted = bool(signed and row.get("status") == "done" and row.get("built_by")
                    and row.get("reviewed_by") and row["built_by"] != row["reviewed_by"])
    return {"head": head, "reviewer": reviewer, "accepted": accepted,
            "runs": [list(ref) for ref in sorted(refs)]}


def _epoch(value) -> float | None:
    """GitHub uses UTC ISO dates, fleet uses Unix seconds. Never guess a local zone."""
    if type(value) in (float, int) and math.isfinite(value):
        return float(value)
    if isinstance(value, str):
        try:
            instant = datetime.fromisoformat(value)
            if instant.tzinfo is not None:
                return instant.timestamp()
        except (ValueError, OverflowError):
            pass
    return None


def _measure_attempt(run: dict, start: float, end: float,
                     charged: dict | None = None) -> dict:
    """One Actions attempt. Clip capacity at both boundaries. Elapsed time follows
    the latest prerequisite at each join, independent of how much fan-out it had.
    A missing dependency prevents claiming a critical path but needn't discard
    known occupied minutes of a different job.

    "Re-run failed jobs" lists every job it did NOT run again under the new attempt: a
    new job id, the new `run_attempt` and a new `created_at`, with the runner, start and
    end of the execution that already happened. Such a row is `carried`. `charged` maps
    each execution of the window to the attempt that charged it, so a runner's minutes
    are charged once per run however many attempts list them, also when only the later
    attempt was exported. A carried job did not queue or run in this attempt: on its
    path it is a prerequisite already met. Callers pass attempts oldest first.
    """
    attempt = str(run["run_attempt"])
    retry = attempt.isdigit() and int(attempt) > 1
    charged = {} if charged is None else charged
    jobs = {}
    errors = set()
    for job in run.get("jobs") or []:
        key = str(job.get("id") or "")
        if not key or key in jobs and jobs[key] != job:
            errors.add("job identity")
            jobs[key] = None
        else:
            jobs[key] = job
    if not jobs or run.get("error") or run.get("job_count", len(jobs)) != len(jobs):
        errors.add(str(run.get("error") or "missing jobs"))

    occupied = Counter()
    times = {}
    dependencies = {}
    carried = set()
    skipped = {k for k, j in jobs.items() if j and j.get("conclusion") == "skipped"}
    for key, job in jobs.items():
        if not job or key in skipped:
            continue
        if str(job.get("run_attempt", attempt)) != attempt:
            errors.add("mixed attempts")
            continue
        created, began, done = map(_epoch, (job.get("created_at"), job.get("started_at"),
                                            job.get("completed_at")))
        if began is None or done is None or done < began:
            errors.add("incomplete timing")
            continue
        # A job with no name is told apart by its id only, so it is never another
        # attempt's execution: two rows are one execution when the same job of the same
        # run was on the same runner over the same seconds.
        execution = (run.get("repository"), str(run.get("id")),
                     job.get("name") or ("job", key), job.get("runner_name"), began, done)
        first = charged.setdefault(execution, attempt)
        if first != attempt or retry and created is not None and began < created >= done:
            carried.add(key)
        if first == attempt:
            pool = job.get("pool")
            labels = [str(s).lower() for s in job.get("labels") or []]
            if not pool:
                if "graphban-ci" in labels:
                    pool = "linux"
                elif "graphban-ledger" in labels:
                    pool = "ledger"
                elif any(label.startswith("windows") for label in labels):
                    pool = "windows"
            if pool not in {"linux", "ledger", "windows"}:
                pool = "unknown"
                errors.add("unknown pool")
            occupied[pool] += max(0, min(end, done) - max(start, began))
        if key in carried:
            continue
        if created is None or created > began or created < run["created_at"]:
            errors.add("inconsistent timing")
            continue
        if not isinstance(job.get("needs"), list):
            errors.add("missing dependencies")
            continue
        times[key] = created, began, done
        dependencies[key] = set(map(str, job["needs"])) - skipped
    dependencies = {key: needs - carried for key, needs in dependencies.items()}

    # Jobs can be created before their dependencies finish. Time blocked on a
    # prerequisite is already on its path and must not be counted as queue twice.
    paths = {}
    try:
        for key in TopologicalSorter(dependencies).static_order():
            if key not in times:
                errors.add("missing prerequisite")
                break
            created, began, done = times[key]
            predecessor = max(dependencies[key], key=lambda k: (times[k][2], k), default=None)
            ready = max(created, times[predecessor][2]) if predecessor else created
            if ready > began:
                errors.add("inconsistent dependencies")
                break
            queue, work = paths.get(predecessor, (0, 0))
            paths[key] = queue + began - ready, work + done - began
    except CycleError:
        errors.add("dependency cycle")
    terminal = str(run.get("terminal_job") or max(times, key=lambda k: (times[k][2], k),
                                                  default=""))
    if terminal not in paths and not errors:
        errors.add("missing terminal")
    return {"occupied": occupied, "jobs": max(len(jobs), run.get("job_count") or 0),
            "timed": len(times), "skipped": len(skipped), "carried": len(carried),
            "errors": sorted(errors),
            "path": paths[terminal] if not errors else None}


def _verification_window(window, prs, runs, cycles):
    start = _epoch(window["start"])
    if start is None:
        raise ValueError("window start must be a UTC instant")
    end = start + 86400

    def inside(t):
        return t is not None and start <= t < end

    merged, opened, pending = [], 0, 0
    issues = Counter()
    for pr in prs:
        created, closed, landed = map(_epoch, (pr.get("created_at"), pr.get("closed_at"),
                                               pr.get("merged_at")))
        if (created is None or pr.get("merged_at") and landed is None
                or pr.get("closed_at") and closed is None
                or landed is not None and landed < created):
            issues["PR timing"] += 1
            continue
        opened += inside(created)
        if inside(landed):
            merged.append(pr)
        if created < end and (closed is None or closed >= end) and (landed is None or landed >= end):
            pending += 1

    ready, reviews, accepted = {}, defaultdict(set), defaultdict(set)
    landed = defaultdict(set)
    for event in cycles:
        at = _epoch(event.get("at"))
        if at is None:
            continue
        # A merge is seen by the pass after it, which can be past this window's end. The
        # PR it names is what places it in a window, so the time of the pass does not.
        for item, url in (event.get("merged") or {}).items():
            match = re.search(r"/([^/]+/[^/]+)/pull/(\d+)$", str(url))
            if match:
                landed[match[1], match[2]].add(item)
        if at >= end:
            continue
        if inside(at):
            if event.get("unread"):
                issues["unread"] += event["unread"]
            if event.get("ready") is not None:
                ready.setdefault(at, set()).update(event["ready"])
        for item, obs in event.get("items", {}).items():
            head = obs.get("head")
            if not head:
                continue
            if inside(at) and obs.get("reviewer"):
                reviews[item, head].add(obs["reviewer"])
            # Yesterday's acceptance can belong to today's merge.
            if obs.get("accepted"):
                for ref in obs["runs"]:
                    run = runs.get(tuple(ref))
                    if (run and run.get("event") == "pull_request"
                            and run.get("head_sha") == head and run.get("conclusion") == "success"):
                        accepted[ref[0], head].add(item)
    # The drain's merger takes only a `done` item whose sign-off names the commit, and the
    # server refuses a builder's own sign-off. Its merge still counts only beside a
    # passing pull-request run on the head that landed, like an acceptance read from a row.
    green = {(run["repository"], run.get("head_sha")) for run in runs.values()
             if run.get("event") == "pull_request" and run.get("conclusion") == "success"}
    items = set()
    for pr in merged:
        at_head = pr["repository"], pr.get("head_sha")
        matches = set(accepted.get(at_head, ()))
        if at_head in green:
            matches |= landed.get((pr["repository"], str(pr.get("number"))), set())
        if not matches:
            issues["unmatched merge"] += 1
        items.update(matches)

    costs = Counter(linux=0, ledger=0, windows=0)
    attempts, starts, failures = Counter(), Counter(), Counter()
    queue, execution = [], []
    started = set()
    cost_known = window.get("complete") is True
    jobs = timed = skipped = carried = 0
    charged: dict = {}
    # Oldest attempt first ("10" sorts before "2" as text): the attempt that ran a job is
    # the one that is charged for it and that has it on its path.
    for (repo, rid, attempt), run in sorted(runs.items(), key=lambda kv: (
            kv[0][0], kv[0][1], int(kv[0][2]) if kv[0][2].isdigit() else math.inf, kv[0][2])):
        created = run["created_at"]
        if created is None:
            cost_known = False
            issues["missing run creation"] += 1
            continue
        # Actions retains the workflow creation time across retries. Count the
        # workflow once even when an export has only the latest attempt.
        if inside(created) and (repo, rid) not in started:
            started.add((repo, rid))
            starts[run["event"]] += 1
        if created >= end or (created < start and (_epoch(run.get("updated_at")) or end) < start):
            continue
        measured = _measure_attempt(run, start, end, charged)
        costs.update(measured["occupied"])
        if (not inside(created) and not measured["errors"]
                and not sum(measured["occupied"].values())):
            continue
        jobs += measured["jobs"]
        timed += measured["timed"]
        skipped += measured["skipped"]
        carried += measured["carried"]
        issues.update(measured["errors"])
        if measured["errors"]:
            cost_known = False
        if not inside(created):
            continue
        event = run["event"]
        attempts[event] += 1
        if attempt != "1" and (not attempt.isdigit() or
                               (repo, rid, str(int(attempt) - 1)) not in runs):
            issues["missing attempt"] += 1
            cost_known = False
        if event == "push" and run.get("conclusion") == "failure":
            failures[run.get("cause") or "unclassified"] += 1
        if measured["path"] is not None:
            q, work = measured["path"]
            queue.append(q)
            execution.append(work)

    queue.sort()
    minutes = {pool: cost / 60 for pool, cost in costs.items()}
    controls = {k: window.get(k) for k in ("runner_capacity", "change_mix")}
    controls["ready_backlog"] = statistics.median(map(len, ready.values())) if ready else None
    per_merge = sum(minutes.values()) / len(merged) if merged and cost_known else None
    if window.get("complete") is not True:
        issues["partial capture"] += 1
    if not queue:
        issues["no measured attempts"] += 1
    if failures["unclassified"]:
        issues["unknown cause"] += failures["unclassified"]
    return {
        "start": start, "end": end, "merges": len(merged), "merges_per_hour": len(merged) / 24,
        "opened": opened, "open_at_end": pending if window.get("complete") or pending else None,
        "starts": dict(starts), "attempts": dict(attempts),
        "accepted_items": len(items) if items else None,
        "repeat_reviews": sum(len(ids) - 1 for ids in reviews.values()) if reviews else None,
        "trunk_failures": dict(failures),
        **{k: window.get(k) for k in ("conflict_resolutions", "reverts", "escaped_defects")},
        "queue_seconds": {"total": sum(queue) if queue else None,
                          "p50": statistics.median(queue) if queue else None,
                          "p90": queue[math.ceil(len(queue) * .9) - 1] if queue else None},
        "execution_seconds": sum(execution) if execution else None,
        "runner_minutes": minutes if timed or any(minutes.values()) else None,
        "runner_minutes_per_merge": per_merge,
        "coverage": {"jobs": jobs, "timed": timed, "skipped": skipped, "carried": carried,
                     "attempts": attempts.total(), "measured": len(queue),
                     "ready_samples": len(ready), "incomplete": dict(issues)},
        "controls": controls,
    }


def verification_report(capture: dict, events=()) -> dict:
    """Compare project-local, half-open 24-hour windows. Offline usage::

        python -m gbfleet.drain_outcome capture.json [gbfleet.log ...]

    JSON capture: project_id, p143_at, windows, prs, runs and optional events.
    Timestamps are UTC ISO strings or epoch seconds. Each window has start,
    runner_capacity (by pool), change_mix (relative strata), conflict_resolutions,
    reverts, escaped_defects and complete=true only for a complete export. Omit
    unobserved controls or quality counts. Supply the same repository (owner/name)
    on each PR (number, head_sha, created_at, merged_at, closed_at) and Actions
    run attempt (id, run_attempt, created_at of workflow, updated_at, head_sha,
    event, conclusion, optional trunk failure cause and terminal_job). Include
    overlapping runs. Jobs are Actions jobs augmented with needs (job IDs, []
    for roots) and pool (linux/ledger/windows) when labels don't identify it.
    Use job_count for paginated results or error for unavailable/rate-limited
    attempts. A job that "re-run failed jobs" carried into a later attempt (new
    id and created_at, the runner, start and end of the run it already had) is
    charged once per run and is a met prerequisite of that attempt: give it
    name and runner_name as Actions does, and let needs name the job rows of
    the same attempt. events are verification_cycle records from fleet logs.
    An item is accepted when a pass read it done and independently signed off
    on the head a passing pull-request run names, or when the drain's own
    merger merged its PR between two passes (the event's merged map: no row is
    read for it, so its last reviewer is not observed). Repeat
    reviews count additional distinct reviewers observed per item and head.
    Coverage errors mean the observed totals are partial. In particular no
    cost per merge is inferred from a sample or an incomplete timing export.
    """
    project = capture["project_id"]
    if not project:
        raise ValueError("project_id is required")

    def scoped(rows):
        return (row for row in rows if row.get("project_id", project) == project)

    prs = {(pr["repository"], pr["number"]): pr for pr in scoped(capture["prs"])}
    runs = {}
    for row in scoped(capture["runs"]):
        key = (row["repository"], str(row["id"]), str(row["run_attempt"]))
        run = {**row, "created_at": _epoch(row.get("created_at"))}
        if key in runs:
            prior = runs[key]
            run["jobs"] = [*(prior.get("jobs") or []), *(run.get("jobs") or [])]
            if prior.get("error"):
                run["error"] = prior["error"]
            if any(prior.get(k) != run.get(k) for k in (
                    "head_sha", "event", "created_at", "conclusion", "terminal_job")):
                run["error"] = "inconsistent attempt"
        runs[key] = run
    cycles = [e for e in [*capture.get("events", []), *events]
              if e.get("event") == "verification_cycle" and e.get("project_id") == project]
    windows = [_verification_window(w, prs.values(), runs, cycles) for w in capture["windows"]]
    reasons = set()
    rollout = _epoch(capture.get("p143_at"))
    previous = None
    for report in sorted(windows, key=lambda r: r["start"]):
        if rollout is None or report["start"] < rollout:
            reasons.add("rollout unknown or window includes pre-P143 work")
        if previous and previous["end"] > report["start"]:
            reasons.add("overlapping windows")
        if report["coverage"]["incomplete"]:
            reasons.add("incomplete observations")
        if any(report[k] is None for k in ("conflict_resolutions", "reverts", "escaped_defects",
                                           "accepted_items", "repeat_reviews")):
            reasons.add("missing quality or acceptance data")
        for key, value in report["controls"].items():
            if not value:
                reasons.add(f"missing or empty {key}")
            elif previous and previous["controls"][key] != value:
                reasons.add(f"different {key}")
        previous = report
    if len(windows) < 2:
        reasons.add("need multiple windows")
    return {"project_id": project, "windows": windows, "reasons": sorted(reasons),
            "comparison": "inconclusive" if reasons else "comparable"}


def _main():
    import argparse

    parser = argparse.ArgumentParser(description=verification_report.__doc__,
                                     formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("capture", type=Path)
    parser.add_argument("logs", type=Path, nargs="*")
    args = parser.parse_args()
    capture = json.loads(args.capture.read_text(encoding="utf-8"))
    events = (json.loads(line) for path in args.logs
              for line in path.read_text(encoding="utf-8").splitlines()
              if '"verification_cycle"' in line)
    print(json.dumps(verification_report(capture, events), indent=2))


if __name__ == "__main__":
    _main()
