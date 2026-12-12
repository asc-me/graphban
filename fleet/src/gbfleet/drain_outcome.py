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
    #: item id -> why it is not moving. Filled for `stalled` only.
    reasons: dict[str, str] = field(default_factory=dict)


def _build_open(items: list[OpenItem]) -> list[OpenItem]:
    return [i for i in items if i.status != "done" and not i.walk]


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
    return {
        i.id: _reason_for(i, held or [], dependency_holds or [], review_waits or [],
                          delegate_refused or [])
        for i in _build_open(items) if not i.parked}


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
