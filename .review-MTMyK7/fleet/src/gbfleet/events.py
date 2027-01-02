"""Wake on events, with the poll interval as the fallback (GRPH-2444, GRPH-P125).

A drain with work in flight used to see a change only when it polled, and between cycles
only when the service restarted it — 300s later by default. This module lets it wait on
the three things that actually unblock it instead:

- ``ci_finished``: CI on a branch it owns stopped running (green, red, or external).
- ``pr_changed``: a pull request it opened changed state (opened, merged, closed, new head).
- ``item_status``: an item it is waiting on changed status on the ledger.

`Waker.wait` blocks for at most the poll interval and returns early the moment a source
reports an event the drain is interested in. When no source can be reached — no `gh`, the
server unreachable — the wait finishes on the interval and says so (`wake_fallback`), once
per change rather than once per wait; a source that answers again mid-wait is listened to
for the rest of it. A dropped event is the same shape: nothing arrives, the interval
elapses, and the drain looks again exactly as it did before this module existed. A late
one is too: the poll has already started the cycle that reads what the event would have
said. The 60-second target is a promise about an event that arrives, never about one that
does not. Nothing here is a gate; it only decides how long a sleep is.

Which of the two ended a wait is kept (`Wake.record`, GRPH-2445): the drain's stage timings
carry it, so a stage that took a poll interval longer than it should can be told from one
an event ended on time.
"""

from __future__ import annotations

import json
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable, Iterable, Protocol

from . import item_cache, observe

CI_FINISHED = "ci_finished"
PR_CHANGED = "pr_changed"
ITEM_STATUS = "item_status"
KINDS = (CI_FINISHED, PR_CHANGED, ITEM_STATUS)

#: How often a source is asked during one wait. The 60-second wake target is this plus one
#: source read; a `gh` read costs a subprocess, so it is not every second.
SLICE_S = 15.0

#: CI states that mean the run has finished (`propose.ci_rollup`). `unknown` is not one: no
#: PR or no checks is not a finished run.
_CI_DONE = frozenset({"green", "red", "external"})

class SourceUnreachable(Exception):
    """A source that cannot be asked right now. The wait falls back to the interval."""


@dataclass(frozen=True)
class Event:
    kind: str
    ref: str  # a branch for ci_finished / pr_changed, an item id for item_status
    detail: str = ""


@dataclass
class Interest:
    """What a drain is waiting on: the branches it owns and the items it waits for."""

    branches: set[str] = field(default_factory=set)
    items: set[str] = field(default_factory=set)

    def __bool__(self) -> bool:
        return bool(self.branches or self.items)

    def matches(self, event: Event) -> bool:
        if event.kind in (CI_FINISHED, PR_CHANGED):
            return event.ref in self.branches
        if event.kind == ITEM_STATUS:
            return event.ref in self.items
        return False


class EventSource(Protocol):
    def read(self, interest: Interest) -> list[Event]:
        """Events since the last read. Raises `SourceUnreachable` when it cannot be asked."""
        ...


@dataclass
class Wake:
    """Why a wait ended: ``event`` (with the event), ``poll`` (the interval elapsed with a
    source listening), or ``fallback`` (no source could be reached, so it was a plain sleep)."""

    by: str
    waited: float
    event: Event | None = None
    note: str = ""

    def record(self) -> dict:
        """What the stage timings keep of this wake (GRPH-2445): whether an event or the
        poll ended the wait, and how long it lasted.

        ``by`` is ``event`` or ``poll``, nothing else. A poll with ``listening`` true means
        a source was asked for the whole wait and reported nothing of ours: nothing
        happened, or the event was dropped or is late, and the cycle the poll starts reads
        the state as it always did. ``listening`` false is the poll with no source to ask
        (``note`` says why), so it is not read as "no event came".
        """
        if self.by == "event" and self.event is not None:
            return {"by": "event", "waited": float(self.waited),
                    "event": {"kind": self.event.kind, "ref": self.event.ref,
                              "detail": self.event.detail}}
        out: dict = {"by": "poll", "waited": float(self.waited),
                     "listening": self.by != "fallback"}
        if self.note:
            out["note"] = self.note
        return out


class Waker:
    """Wait up to an interval, returning as soon as an interesting event arrives."""

    def __init__(self, source: EventSource | None, *,
                 sleep: Callable[[float], None] = time.sleep,
                 clock: Callable[[], float] = time.monotonic,
                 slice_s: float = SLICE_S) -> None:
        self.source = source
        self.sleep = sleep
        self.clock = clock
        self.slice_s = max(0.01, float(slice_s))
        self._fallback_said = ""

    def _fallback(self, note: str) -> None:
        # Once per change: a drain waiting for an hour without `gh` says so once.
        if note != self._fallback_said:
            observe.emit("wake_fallback", detail=note)
            self._fallback_said = note

    def wait(self, interest: Interest, interval: float, *, at_least: float = 0.0) -> Wake:
        """Wait up to `interval`, and never less than `at_least` (a backoff the caller owes:
        an event that arrives inside it is kept and ends the wait when the backoff is up)."""
        at_least = max(0.0, float(at_least))
        interval = max(0.0, float(interval), at_least)
        start = self.clock()
        slept = 0.0
        early: Event | None = None

        def waited() -> float:
            # The clock, but never less than what was slept: a caller whose `sleep` does not
            # move the clock (a test's no-op) still reaches the interval instead of spinning.
            return max(self.clock() - start, slept)

        listening = self.source is not None and bool(interest)
        note = ""
        if not listening:
            note = ("no event source configured" if self.source is None
                    else "nothing to wait on")
            note = f"{note}; waiting the poll interval ({interval:.0f}s)"
            self._fallback(note)
        while True:
            if listening:
                # Asked every slice, also after a failed read: a source that comes back
                # mid-wait is listened to for the rest of it.
                try:
                    events = self.source.read(interest)
                except SourceUnreachable as exc:
                    note = (f"event source unreachable ({exc}); falling back to the poll "
                            f"interval ({interval:.0f}s)")
                    self._fallback(note)
                    events = []
                else:
                    if self._fallback_said:
                        observe.emit("wake_source_back", detail="event source answering again")
                        self._fallback_said = ""
                    note = ""
                if early is None:
                    early = next((e for e in events if interest.matches(e)), None)
            if early is not None and waited() >= at_least:
                observe.emit("wake", detail=(
                    f"woke on {early.kind} for {early.ref} after {waited():.0f}s"
                    + (f": {early.detail}" if early.detail else "")))
                return Wake("event", waited(), event=early)
            left = (at_least if early is not None else interval) - waited()
            if left <= 0:
                # `fallback`: the last read of this wait had no source to ask, so the wait
                # was a plain sleep of the poll interval. `poll`: a source was listening and
                # nothing it reported was ours.
                return Wake("fallback" if note else "poll", waited(), note=note)
            # A wait is the loop working, not the loop silent (`watchdog.SilenceWatch`).
            observe.touch_loop()
            step = min(self.slice_s, left)
            self.sleep(step)
            slept += step


class GitHubSource:
    """CI and pull-request changes for the drain's branches, read through `gh`.

    The first read of a branch only records it: an event is a CHANGE seen while waiting, so
    a branch whose CI had already finished before the wait began does not wake it twice.
    `read_branch(branch)` returns ``(ci_state, pr_state)`` and is the `gh`-backed reading by
    default; tests pass their own.
    """

    def __init__(self, repo: Path,
                 read_branch: Callable[[str], tuple[str, str]] | None = None,
                 available: Callable[[], bool] | None = None) -> None:
        self.repo = repo
        self._read = read_branch or self._gh_read
        self._available = available or _gh_available
        self.seen: dict[str, tuple[str, str]] = {}

    def _gh_read(self, branch: str) -> tuple[str, str]:
        from . import propose
        ci, head, _ = propose.ci_rollup(self.repo, branch)
        pr = ""
        try:
            # GRPH-2828: REST, and the same cycle's reads as `ci_rollup` just made.
            done = propose._pr_view(self.repo, branch, "state,headRefOid", timeout=30.0)
        except OSError as exc:
            raise SourceUnreachable(f"gh: {exc}") from exc
        except Exception:  # subprocess timeout and friends: this branch, this read
            return ci, ""
        if done.returncode == 0:
            try:
                data = json.loads(done.stdout or "{}")
                pr = f"{str(data.get('state') or '').upper()}@{data.get('headRefOid') or head}"
            except ValueError:
                pr = ""
        return ci, pr

    def read(self, interest: Interest) -> list[Event]:
        if not interest.branches:
            return []
        if not self._available():
            raise SourceUnreachable("gh is not installed")
        out: list[Event] = []
        for branch in sorted(interest.branches):
            ci, pr = self._read(branch)
            before = self.seen.get(branch)
            self.seen[branch] = (ci, pr)
            if before is None:
                continue
            if ci in _CI_DONE and before[0] not in _CI_DONE:
                out.append(Event(CI_FINISHED, branch, f"CI {ci}"))
            if pr and pr != before[1]:
                out.append(Event(PR_CHANGED, branch, f"PR {before[1] or 'none'} -> {pr}"))
        return out


class LedgerSource:
    """Status changes on the items the drain waits on, read from the ledger.

    `status_of(item)` returns the item's status; it raises `SourceUnreachable` (or any
    exception, which is read as unreachable) when the server cannot be asked.
    """

    def __init__(self, status_of: Callable[[str], str]) -> None:
        self._status_of = status_of
        self.seen: dict[str, str] = {}

    @classmethod
    def for_client(cls, client) -> "LedgerSource":
        def status_of(item: str) -> str:
            # GRPH-2795. This poll is looking for the change; the list the last cycle read
            # is from before it.
            item_cache.distrust(client, item)
            got = client.call("get_item_details", id=item) or {}
            status = str(got.get("status") or "")
            # A review row the server withholds from reviewers (`review_needs_person`: on a
            # person, or on CI until `suite_green` lands on its head, GRPH-2423) keeps the
            # status `review` when it is released. The release is the change the drain
            # waits on, so the hold is part of what is compared.
            # GRPH-3211. A red on killed jobs only leaves the row in review, still held by its
            # NOT YETs or no longer held by a saved pass. The drain has to wake to rerun them,
            # so both changes are part of what is compared.
            from .watcher import review_hold
            kind = review_hold(got)[0]
            if not kind:
                return status
            return f"{status}, held for a rerun" if kind == "rerun" else f"{status}, held"
        return cls(status_of)

    def read(self, interest: Interest) -> list[Event]:
        out: list[Event] = []
        for item in sorted(interest.items):
            try:
                status = self._status_of(item)
            except SourceUnreachable:
                raise
            except Exception as exc:  # ServerUnreachable, ToolFailed, NotPermitted
                raise SourceUnreachable(f"ledger: {exc}") from exc
            before = self.seen.get(item)
            self.seen[item] = status
            if before is not None and status != before:
                out.append(Event(ITEM_STATUS, item, f"{before} -> {status}"))
        return out


class Sources:
    """Several sources read as one. Unreachable only when every source is."""

    def __init__(self, sources: Iterable[EventSource]) -> None:
        self.sources = list(sources)

    def read(self, interest: Interest) -> list[Event]:
        out: list[Event] = []
        failures: list[str] = []
        for source in self.sources:
            try:
                out.extend(source.read(interest))
            except SourceUnreachable as exc:
                failures.append(str(exc))
        if self.sources and len(failures) == len(self.sources):
            raise SourceUnreachable("; ".join(failures))
        return out


def _gh_available() -> bool:
    from . import propose
    return bool(propose.find())
