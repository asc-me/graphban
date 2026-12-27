"""Wait out a server restart instead of exiting on it (GRPH-3024).

A box upgrade takes the server away for a minute or two. A standing watcher that exits on the
first HTTP 502 takes its whole cgroup with it: the drain it started and that drain's children.
So a loop that meets a RESTARTING failure (`client.is_restarting`: a refused or dropped
connection, a name that does not resolve, HTTP 502, 503 or 504) waits here with backoff, for at
most `GRACE_S`, and only then exits as it always did. A 401, a 403, a refused key or a 500 is
not a restart and never waits.

A timed-out read (`client.is_timeout`) is not a restart either: the server accepted and did not
answer. A one-off run still fails on it at once. A standing watcher passes `timeouts=True` and
waits it out the same way (GRPH-3058): its cycle only reads, so one cut short loses nothing,
while exiting stops the drain it started. A server that keeps timing out still ends the
watcher once the grace is spent, naming the timeout.

One outage is one episode, and it writes two lines: one when the wait starts, one when it ends.
The grace is counted over the episode, not per wait. A probe the server answers does not end
the episode; the loop's own work succeeding does (`recovered`). A server that answers the probe
and keeps failing the real call therefore still runs out of grace.
"""

from __future__ import annotations

import time
from typing import Callable

from .client import is_restarting, is_timeout

#: Ten minutes. The upgrade that prompted this took 104 seconds; a slow migration takes longer.
GRACE_S = 600.0

#: The first pause, doubled each time up to the last. Short enough at the top that a server
#: that is back is noticed within seconds.
FIRST_DELAY_S = 2.0
MAX_DELAY_S = 15.0


class RestartWait:
    """One process's wait for a restarting server.

    `probe` is one cheap call to the server. `say(event, detail)` writes a log line. `alive` is
    called before each pause, for a loop that something else watches for silence.
    `timeouts` also waits out a read that timed out (GRPH-3058); only a standing watcher sets it.
    """

    def __init__(self, probe: Callable[[], object], say: Callable[[str, str], None], *,
                 grace: float = GRACE_S,
                 clock: Callable[[], float] = time.monotonic,
                 sleep: Callable[[float], None] = time.sleep,
                 alive: Callable[[], None] = lambda: None,
                 timeouts: bool = False) -> None:
        self.probe = probe
        self.say = say
        self.grace = grace
        self.clock = clock
        self.sleep = sleep
        self.alive = alive
        self.timeouts = timeouts
        self._since: float | None = None
        self._delay = FIRST_DELAY_S

    def wait(self, exc: BaseException | None) -> bool:
        """True when the caller should try again: `exc` was a restart (or, with `timeouts`, a
        timed-out read) and the server answers.

        False when `exc` is neither (nothing is waited or logged), or when the grace ran out:
        the caller then fails as it did before.
        """
        if not (is_restarting(exc) or (self.timeouts and is_timeout(exc))):
            return False
        if self._since is None:
            self._since = self.clock()
            self._delay = FIRST_DELAY_S
            self.say("server_wait", f"the server is not answering ({exc}); waiting up to "
                                    f"{self.grace:.0f}s for it to come back")
        while (left := self.grace - (self.clock() - self._since)) > 0:
            self.alive()
            self.sleep(min(self._delay, left))
            self._delay = min(self._delay * 2, MAX_DELAY_S)
            if self._answers():
                return True
        self._end("server_wait_over", "the server is still not answering after {away:.0f}s; "
                                      "giving up")
        return False

    def wait_at_start(self) -> None:
        """Before a run's first call: wait if the server is restarting right now."""
        try:
            self.probe()
        except Exception as exc:  # noqa: BLE001 — anything but a restart is the run's to report
            if self.wait(exc):
                self.recovered()

    def recovered(self) -> None:
        """The loop's own calls work again. Ends the episode, if there is one."""
        if self._since is not None:
            self._end("server_back", "the server is back after {away:.0f}s; carrying on")

    def _end(self, event: str, text: str) -> None:
        away = self.clock() - (self._since or 0.0)
        self._since = None
        self.say(event, text.format(away=away))

    def _answers(self) -> bool:
        """Whether the server answered the probe at all. A refusal is an answer: the caller's
        own call then meets it and reports it. A server that is up but not answering yet (a
        timeout, a 500 while it boots) is still away."""
        from .client import ServerUnreachable

        try:
            self.probe()
        except ServerUnreachable:
            return False
        except Exception:  # noqa: BLE001 — a 401 or a protocol error came from a live server
            return True
        return True
