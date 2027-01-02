"""A stub HTTP server a test can close, and the check that none is left spinning (GRPH-2333).

**`server_close()` does not stop `serve_forever()`.** It closes the listening socket and
returns. The thread running `serve_forever` goes on polling that descriptor; a closed (or
reused) descriptor answers the poll at once, `accept()` raises `OSError`, the loop swallows
it and goes round again. So the thread spins for the rest of the process, taking the GIL
from whatever test runs next. Only `shutdown()` ends the loop.

`tests/test_llm_meter.py` and `tests/test_local_harness_provider.py` did exactly that, once
per test: `threading.Thread(target=httpd.serve_forever, daemon=True).start()` and, at the
end, `httpd.server_close()` alone. An xdist worker that ran `test_llm_meter.py` carried ten
spinning threads for the rest of its session.

Measured on SQLite at 5ebb18df (darwin, 2026-12-10), replaying in one process the 538 tests
one worker of `GRAPHBAN_TEST_SHARD=3/3 pytest -n auto` had run, in its order:

    tests/test_query_counts.py::test_fleet_status_caller_user_statement_count_is_flat_in_agents
        112.73s after test_llm_meter.py had run in the process; 6.47s with the file run alone

Each of those tests makes ~540 requests and thousands of short SQLite statements, and every
one hands the GIL to a spinning thread and waits to get it back. No test crosses the 300s
pytest-timeout, so nothing fails: the worker crawls, xdist's `load` scheduling leaves the
rest of that file queued on it while the other three workers finish, and the CI job is
cancelled at its 15-minute bound at 98% with no FAILED line. Both files sit in SQLite
shard 3/3 and in Postgres shard 2/3 — the two legs that kept timing out (GRPH-2033).

Two things here:

- `StubServer`: an `HTTPServer` whose `server_close()` ends its own serve loop first, so the
  call sites that already say `httpd.server_close()` are correct as written.
- `closed_but_serving()` / `stop()`: what `conftest.py` runs after every test. A test that
  leaves a serve loop on a closed socket fails, naming the thread, and the loop is stopped
  so the tests after it on that worker are not the ones that pay.
"""
from __future__ import annotations

import socketserver
import threading
from http.server import HTTPServer


class StubServer(HTTPServer):
    """An `HTTPServer` for a test: `start()` serves on a daemon thread, `server_close()`
    stops that thread and then closes the socket."""

    _serving: threading.Thread | None = None

    def start(self) -> "StubServer":
        self._serving = threading.Thread(target=self.serve_forever, daemon=True)
        self._serving.start()
        return self

    def server_close(self) -> None:
        # Not `shutdown()` unconditionally: it waits for a serve loop to end, so on a server
        # that never started one (`TCPServer.__init__` calls this when the bind fails) it
        # would wait forever.
        thread, self._serving = self._serving, None
        if thread is not None:
            self.shutdown()
        super().server_close()
        if thread is not None:
            thread.join(5)


def _served_by(thread: threading.Thread):
    """The `socketserver` whose `serve_forever` this thread was started on, else None."""
    target = getattr(thread, "_target", None)  # dropped by `Thread.run` once it returns
    server = getattr(target, "__self__", None)
    if getattr(target, "__name__", "") == "serve_forever" and isinstance(
            server, socketserver.BaseServer):
        return server
    return None


def closed_but_serving() -> list[tuple[threading.Thread, socketserver.BaseServer]]:
    """Live threads still in `serve_forever` on a server whose socket is closed."""
    found = []
    for thread in threading.enumerate():
        server = _served_by(thread)
        if server is None or not thread.is_alive():
            continue
        sock = getattr(server, "socket", None)
        if sock is not None and sock.fileno() == -1:
            found.append((thread, server))
    return found


def stop(found) -> None:
    """End those serve loops. Each returns within one poll interval (0.5s by default)."""
    for thread, server in found:
        server.shutdown()
        thread.join(5)


def describe(found) -> str:
    names = ", ".join(sorted(thread.name for thread, _ in found))
    return (f"this test closed {len(found)} server socket(s) while `serve_forever` was still "
            f"running on them ({names}). `server_close()` does not stop the serve loop: the "
            "thread spins on the closed socket and takes the GIL from every later test in "
            "this process. Call `shutdown()` before `server_close()`, or serve from "
            "`tests.stubserver.StubServer` (GRPH-2333). The loop(s) have been stopped.")
