"""Classify the end of a `--prd` cycle as drained, stalled or working (GRPH-P99 s1).

A pure function over the cycle's report fields and the PRD's open items, so it is
tested without a server. It decides nothing about notifying; it only names the state
and, for a stall, why each open item is not moving.
"""
from __future__ import annotations

import re
from dataclasses import dataclass, field

DRAINED = "drained"
STALLED = "stalled"
WORKING = "working"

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


def _reason_for(item: OpenItem, held: list[dict], dependency_holds: list[dict],
                review_waits: list[str], refused: list[dict]) -> str:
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


def unfinished(items: list[OpenItem], *, held: list[dict] | None = None,
               dependency_holds: list[dict] | None = None,
               review_waits: list[str] | None = None,
               delegate_refused: list[dict] | None = None) -> dict[str, str]:
    """Every build item of the PRD that is neither done nor parked, and why (GRPH-1962).

    Empty means `until --prd` may exit `idle`: each item is done or waits on a person.
    Anything else is `stuck`. Reasons are read from the server rows, the same text a
    notice carries, so the notice and the exit agree.
    """
    # GRPH-2469. A review item waiting on CI is not stuck: CI answers on its own and the
    # server then hands it a reviewer.
    return {
        i.id: _reason_for(i, held or [], dependency_holds or [], review_waits or [],
                          delegate_refused or [])
        for i in _build_open(items)
        if not i.parked and not _ci_wait(i, review_waits or [])}


def classify(reason: str, items: list[OpenItem], *, spawned: int = 0,
             held: list[dict] | None = None,
             dependency_holds: list[dict] | None = None,
             review_waits: list[str] | None = None,
             delegate_refused: list[dict] | None = None) -> Outcome:
    """Classify one cycle. `items` is every item of the PRD, done ones included."""
    open_items = _build_open(items)
    if reason in _DRAINED_REASONS or not open_items:
        return Outcome(DRAINED)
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
        if any(i.ready for i in open_items) and reason in _IDLE_REASONS \
                and not delegate_refused:
            return Outcome(WORKING)
        return Outcome(STALLED, {
            i.id: _reason_for(i, held or [], dependency_holds or [],
                              review_waits or [], delegate_refused or [])
            for i in open_items})
    return Outcome(WORKING)


def scope_state(items: list[OpenItem], *, seated: bool = False, closed: bool = False,
                dependency_holds: list[dict] | None = None,
                review_waits: list[str] | None = None,
                delegate_refused: list[dict] | None = None) -> Outcome:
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
    if seated or any(i.live or i.status == "review"
                     or (i.ready and i.id not in refused and i.id not in held)
                     for i in open_items):
        return Outcome(WORKING)
    return Outcome(STALLED, {
        i.id: _reason_for(i, [], dependency_holds or [], review_waits or [],
                          delegate_refused or [])
        for i in open_items})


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


def dead_adapter_reason(adapter: str, said: str, count: int = ADAPTER_DEAD_AFTER) -> str:
    """`qwen-code: [API Error: 403 Access to model denied...]` — the adapter and its own words."""
    said = _short_blocker(said)
    if said:
        return f"{adapter}: {said}"
    return f"{adapter}: {count} children in a row exited without registering and printed nothing"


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


def note_stages(record: dict | None, seen: dict[str, str], now: float,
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
