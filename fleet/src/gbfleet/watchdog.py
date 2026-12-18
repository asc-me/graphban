"""A supervisor that cannot see the server must say so, and must not wait forever (GRPH-1179).

`until` used to catch `ServerUnreachable`, sleep, and `continue` without writing a line. Seen
three times: a stalled wave looked exactly like an idle one from outside — absence reading as
clean, in the supervisor itself. This module is the things that close that:

* `retry` — every swallowed server failure is a log event naming the tool, the error and the
  retry count. No silent `continue`.
* `Watchdog` — progress is a SUCCESSFUL round trip or a real action, never a retry line. When
  there has been none for `stall_after` seconds and no child is live, it says `stall` and
  raises, so the process exits non-zero and the service manager (KeepAlive) restarts it.
* `SilenceWatch` — the loop itself writes nothing for longer than `SILENT_POLLS` poll
  intervals, including while a child is live and including while the loop is blocked inside
  a call. It logs `loop_silent` and does not exit: the child may still be pushing (GRPH-1786).
* `install_stack_dump` — `kill -USR1 <pid>` writes every thread's Python stack to the log.
* `Watchdog.start_sampler` — a thread that keeps reading where the loop's thread is, so a
  `stall` names the frame it was stuck in and the RPC in flight, instead of only the last
  action that progressed (GRPH-2617). The loop reaches `check` only after the stuck call
  returns, so the stack at `check` is `check`; the place is read while it is still stuck.
  Once that window has elapsed, a later call replaces the remembered place only when it
  has already been in flight longer — the last glimpse after the call returns is not it.
"""

from __future__ import annotations

import faulthandler
import logging
import signal
import sys
import threading
import time
import traceback
from typing import Callable

from . import observe

#: Ten minutes: longer than any healthy poll, shorter than the 10–30 minute silences seen.
STALL_AFTER_S = 600.0

#: How many of `until`'s own poll intervals of log silence is a stalled loop (GRPH-1786).
#: `until` polls at 1s and has no `--poll` flag, so this is five minutes. Longer than two
#: back-to-back 120s git calls, far shorter than the 50 minute silence that looked healthy
#: to launchd. `service status` reads the same event, not a second number.
SILENT_POLLS = 300

_dump_file = None


def install_stack_dump(stream=None) -> bool:
    """Register SIGUSR1 to dump all threads' stacks. False where the platform has no SIGUSR1."""
    global _dump_file
    sig = getattr(signal, "SIGUSR1", None)
    if sig is None or not hasattr(faulthandler, "register"):  # Windows has neither
        return False
    target = stream
    if target is None:
        # The service log is stdout/stderr redirected by the unit; faulthandler needs a real fd.
        target = sys.stderr
        try:
            target.fileno()
        except (AttributeError, OSError, ValueError):
            target = sys.__stderr__
    _dump_file = target
    faulthandler.register(sig, file=target, all_threads=True)
    observe.emit("stack_dump_registered", signal="SIGUSR1")
    return True


class Stalled(RuntimeError):
    """No progress for `stall_after` seconds with no live child."""


#: How often the sampler reads the loop thread's stack. A `sys._current_frames` read is
#: cheap; one a second places a stall that lasts minutes.
SAMPLE_EVERY_S = 1.0

#: How many of the innermost gbfleet frames (outside the client) a stall names.
STUCK_FRAMES = 2

_CLIENT = "gbfleet.client"
_SELF = __name__


class Where:
    """Where a thread was at one read: its innermost gbfleet frames and any RPC in flight."""

    def __init__(self, frames: list[str], rpc: str = "", rpc_for: float | None = None,
                 stack: str = "") -> None:
        self.frames = frames
        self.rpc = rpc
        self.rpc_for = rpc_for
        self.stack = stack

    def phrase(self) -> str:
        parts = list(self.frames)
        if self.rpc:
            parts.append(self.rpc)
        text = " → ".join(parts)
        if self.rpc and self.rpc_for is not None:
            text += f" (RPC in flight {self.rpc_for:.1f}s)"
        elif self.rpc:
            text += " (RPC in flight)"
        return text


def _local(frame, name: str):
    try:
        return frame.f_locals.get(name)
    except Exception:  # noqa: BLE001 - a frame that unwound under us has no locals to give
        return None


def where_is(ident: int | None) -> Where | None:
    """Read thread `ident`'s stack now. None when the thread is gone or in no gbfleet frame."""
    if ident is None:
        return None
    frame = sys._current_frames().get(ident)
    if frame is None:
        return None
    names: list[str] = []
    rpc = ""
    rpc_for: float | None = None
    stack = "".join(traceback.format_stack(frame))
    walk = frame
    while walk is not None:
        module = str(walk.f_globals.get("__name__") or "")
        code = walk.f_code.co_name
        if module == _CLIENT:
            if code == "_post_within" and rpc_for is None:
                started = _local(walk, "start")
                if isinstance(started, (int, float)):
                    rpc_for = max(0.0, time.monotonic() - started)
            elif code == "_rpc" and not rpc:
                rpc = str(_local(walk, "label") or "")
        elif (module == "gbfleet" or module.startswith("gbfleet.")) and module != _SELF:
            if len(names) < STUCK_FRAMES:
                names.append(f"{module.removeprefix('gbfleet.')}.{code}")
        walk = walk.f_back
    if not names and not rpc:
        return None
    names.reverse()
    return Where(names, rpc, rpc_for if rpc else None, stack)


class Watchdog:
    def __init__(self, stall_after: float = STALL_AFTER_S,
                 clock: Callable[[], float] = time.monotonic) -> None:
        self.stall_after = stall_after
        self.clock = clock
        self.last_progress = clock()
        self.last_action = "start"
        self.retries = 0
        #: The thread `check` runs on: the loop. Read by the sampler, never by itself.
        self.thread = threading.get_ident()
        #: Where this quiet stretch was spent. Not the sampler's latest glimpse: `check` runs
        #: after the stuck call returns, and the loop may already be in the next one.
        self.stuck: Where | None = None
        self._stuck_place: tuple[tuple[str, ...], str] | None = None
        self._stuck_since = 0.0
        self._dwell = 0.0
        self._sampling = False
        self._sampler: threading.Thread | None = None
        self._dumped = False

    def progress(self, action: str) -> None:
        self.last_progress = self.clock()
        self.last_action = action
        self.retries = 0
        self.stuck = None
        self._stuck_place = None
        self._dwell = 0.0

    def sample(self) -> Where | None:
        """Read where the loop's thread is, and keep the place this quiet stretch was spent.

        The latest glimpse is the wrong memory. The wait pass searches the other statuses
        after a blocked `get_item_details` returns, and `check` runs only then — a sample
        that lands in that later `search_items` (in flight 0.0s) used to replace the call
        the stall window was spent in. Once the window has elapsed, a different call
        replaces the remembered place only when it has already been in flight longer.
        """
        got = where_is(self.thread)
        if got is None:
            return self.stuck
        now = self.clock()
        place = (tuple(got.frames), got.rpc)
        if self.stuck is None:
            self._remember(got, place, now)
            return got
        if place == self._stuck_place:
            self._dwell = self._dwell_of(got, now)
            self.stuck = got
            return got
        # A call that has just started has not had the stall. `rpc_for` is that call's own
        # clock; a frame with no RPC has been in flight for none of this read.
        arrived = got.rpc_for if got.rpc_for is not None else 0.0
        quiet = now - self.last_progress
        if quiet >= self.stall_after and arrived <= self._dwell:
            return self.stuck
        self._remember(got, place, now)
        return got

    def _remember(self, got: Where, place: tuple[tuple[str, ...], str], now: float) -> None:
        self.stuck = got
        self._stuck_place = place
        self._stuck_since = now
        self._dwell = self._dwell_of(got, now)

    def _dwell_of(self, where: Where, now: float) -> float:
        """How long this read says the thread has been here.

        An RPC carries its own clock (`_post_within.start`). Anything else counts from the
        first sight of these frames, so the first sight is zero and a later one is the stay.
        """
        if where.rpc_for is not None:
            return where.rpc_for
        return max(0.0, now - self._stuck_since)

    def start_sampler(self, every: float = SAMPLE_EVERY_S) -> None:
        """Read the loop's stack every `every` seconds on a daemon thread until `stop_sampler`.

        `time.sleep`, not `Event.wait`, for the reason `SilenceWatch` gives.
        """
        if self.stall_after <= 0 or self._sampler is not None:
            return
        self._sampling = True

        def run() -> None:
            while self._sampling:
                time.sleep(every)
                if not self._sampling:
                    return
                try:
                    self.sample()
                except Exception:  # noqa: BLE001 - a dead sampler only costs the frame name
                    logging.getLogger("gbfleet").debug("stall sampler failed", exc_info=True)

        self._sampler = threading.Thread(target=run, name="gbfleet-stall-sampler", daemon=True)
        self._sampler.start()

    def stop_sampler(self) -> None:
        self._sampling = False

    def retry(self, where: str, exc: BaseException, *, tool: str = "") -> None:
        self.retries += 1
        observe.emit("retry", where=where, tool=tool or getattr(exc, "tool", "") or where,
                     error=str(exc), retry=self.retries,
                     silent_for=round(self.clock() - self.last_progress, 1))

    def check(self, live: bool) -> None:
        """Raise `Stalled` (after logging `stall`) when nothing has progressed and nothing runs."""
        if self.stall_after <= 0 or live:
            return
        quiet = self.clock() - self.last_progress
        if quiet >= self.stall_after:
            # GRPH-2617. The place the sampler saw, not this frame: by now the loop is here.
            stuck = self.stuck
            fields: dict = {}
            detail = f"no progress for {quiet:.0f}s"
            if stuck is not None:
                fields = {"stuck_in": " → ".join(stuck.frames), "rpc": stuck.rpc or None,
                          "rpc_in_flight": (round(stuck.rpc_for, 1)
                                            if stuck.rpc_for is not None else None)}
                detail += f"; stuck in {stuck.phrase()}"
                self._dump(stuck)
            observe.emit("stall", last_action=self.last_action, silent_for=round(quiet, 1),
                         stall_after=self.stall_after, retries=self.retries, **fields)
            raise Stalled(f"{detail}; last action: {self.last_action}")

    def _dump(self, stuck: Where) -> None:
        """The whole stack, once per run, to the err log the SIGUSR1 dump writes to."""
        if self._dumped or not stuck.stack:
            return
        self._dumped = True
        target = _dump_file or sys.stderr
        try:
            target.write(f"gbfleet stall: loop thread stack (stuck in {stuck.phrase()}):\n"
                         f"{stuck.stack}")
            target.flush()
        except (AttributeError, OSError, ValueError):
            pass


class SilenceWatch:
    """Emit `loop_silent` when the until loop has not written for `polls` intervals.

    Runs on its own thread, because the defect is a loop that cannot reach its own
    `check`. A live child does not suppress it: the 2026-11-20 drain still had one
    child pushing and wrote nothing for 50 minutes. The thread sleeps with
    `time.sleep`. `Event.wait` is the call that did not return.
    """

    def __init__(self, polls: int = SILENT_POLLS, poll: float = 1.0,
                 clock: Callable[[], float] = time.monotonic) -> None:
        self.polls = polls
        self.poll = poll
        self.after = polls * poll
        self.clock = clock
        self._stop = False
        self._fired = False
        self._thread: threading.Thread | None = None

    def start(self) -> None:
        if self.after <= 0 or self._thread is not None:
            return
        self._thread = threading.Thread(
            target=self._run, name="gbfleet-silence", daemon=True)
        self._thread.start()

    def stop(self) -> None:
        self._stop = True

    def _run(self) -> None:
        step = min(0.25, self.after) if self.after > 0 else 0.25
        while not self._stop:
            time.sleep(step)
            if self._stop:
                return
            try:
                self.check()
            except Exception:  # noqa: BLE001 - a watchdog that dies is the silence again
                logging.getLogger("gbfleet").debug("silence watch failed", exc_info=True)

    def check(self) -> bool:
        """Log `loop_silent` once per quiet stretch. True when the loop is silent."""
        if self.after <= 0:
            return False
        last = observe.loop_last_write()
        if last <= 0:
            return False
        quiet = self.clock() - last
        if quiet < self.after:
            self._fired = False
            return False
        if not self._fired:
            observe.emit(observe.LOOP_SILENT, silent_for=round(quiet, 1),
                         poll=self.poll, polls=self.polls)
            self._fired = True
        return True


#: The running `until`'s watchdog, so module-level helpers (`_any_holdings`) can log through it.
current: Watchdog = Watchdog(0)
