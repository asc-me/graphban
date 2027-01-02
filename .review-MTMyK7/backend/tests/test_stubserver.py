"""No test leaves a `serve_forever` thread spinning on a closed socket (GRPH-2333).

See tests/stubserver.py for what that cost: one xdist worker of SQLite shard 3/3 crawling
until the CI job's 15-minute bound, with no failing test to point at.

The claims, and the sabotage that turns each red:

- `StubServer.server_close()` ends its serve loop. Drop `self.shutdown()` from it and
  `test_closing_a_stub_server_ends_its_serve_loop` fails — as do the tests in
  `test_llm_meter.py` and `test_local_harness_provider.py`, through the conftest check.
- A bare `HTTPServer` closed without `shutdown()` is found. Make `closed_but_serving()`
  return `[]` and `test_a_server_closed_without_shutdown_is_found_and_stopped` fails.
- Both tests that leak on purpose get an answer from the server before closing it. Drop the
  `httpx.get`, sleep 0.3s before the thread's `serve_forever` and 1s after `server_close()`,
  and both fail with nothing found: the loop starts on a closed socket and dies instead of
  spinning. The first sleep alone stays green, since a thread not yet in its loop is still
  counted (GRPH-3067).
- THE CALL: conftest runs the check after every test. Delete the body of
  `_no_serve_loop_on_a_closed_socket` in tests/conftest.py and
  `test_conftest_fails_the_test_that_leaves_one` fails.

The inner pytest's own cost (GRPH-2393), from 24s to about 2s:

- The seed template is built without span writes. Drop `with spans_unpersisted():` from
  `_build_templates` in tests/conftest.py and `test_conftest_fails_the_test_that_leaves_one`
  fails on the `llm span write failed` lines the inner seed then logs.
- `--confcutdir`. With `-c os.devnull` and no `--confcutdir`, the inner pytest's collection
  started above the rootdir and made a node for every entry of each ancestor directory —
  on the measuring machine `$TMPDIR` held 107,409 entries, ~15s of `os.stat`. That, not
  anything about running nested, is why the same command was 8s from a shell in `/tmp`.
  Drop `--confcutdir` from the inner command and the test fails: the walk that makes those
  nodes is the walk that loads conftests, and one is planted a directory above the rootdir.
"""
from __future__ import annotations

import os
import subprocess
import sys
import textwrap
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path

import httpx

from tests import stubserver
from tests.stubserver import StubServer

BACKEND = Path(__file__).resolve().parent.parent


class _Hello(BaseHTTPRequestHandler):
    def do_GET(self):
        self.send_response(200)
        self.send_header("Content-Length", "2")
        self.end_headers()
        self.wfile.write(b"ok")

    def log_message(self, *_a):
        pass


def test_closing_a_stub_server_ends_its_serve_loop():
    httpd = StubServer(("127.0.0.1", 0), _Hello).start()
    thread = httpd._serving
    try:
        r = httpx.get(f"http://127.0.0.1:{httpd.server_address[1]}/", timeout=5)
        assert (r.status_code, r.text) == (200, "ok")
        assert thread.is_alive()
    finally:
        httpd.server_close()
    assert not thread.is_alive(), (
        "server_close() returned with serve_forever still running: it now spins on the "
        "closed socket for the rest of this process")
    assert stubserver.closed_but_serving() == []


def test_closing_twice_and_closing_an_unstarted_server_both_return():
    """`shutdown()` waits for a serve loop to end, so calling it where none is running
    would never return. `TCPServer.__init__` closes a server whose bind failed, and a
    `finally` may close one a test already closed."""
    started = StubServer(("127.0.0.1", 0), _Hello).start()
    started.server_close()
    started.server_close()
    StubServer(("127.0.0.1", 0), _Hello).server_close()  # never started


def test_a_server_closed_without_shutdown_is_found_and_stopped():
    """The defect itself, made on purpose: what `_serve` + `server_close()` did."""
    httpd = HTTPServer(("127.0.0.1", 0), _Hello)
    thread = threading.Thread(target=httpd.serve_forever, daemon=True, name="left-serving")
    thread.start()
    try:
        # An answer proves the loop is past `selector.register`. Closed before that, the loop
        # dies on fileno() == -1 instead of spinning, and there is nothing to find (GRPH-3067).
        r = httpx.get(f"http://127.0.0.1:{httpd.server_address[1]}/", timeout=5)
        assert (r.status_code, r.text) == (200, "ok")
        assert stubserver.closed_but_serving() == [], "an OPEN serving socket is not the defect"
        httpd.server_close()
        found = stubserver.closed_but_serving()
        assert [(t.name, s) for t, s in found] == [("left-serving", httpd)]
        assert thread.is_alive(), "it would have gone on spinning"
        assert "left-serving" in stubserver.describe(found)
        assert "shutdown()" in stubserver.describe(found)
    finally:
        stubserver.stop(stubserver.closed_but_serving())
    assert not thread.is_alive()
    assert stubserver.closed_but_serving() == []


def test_conftest_fails_the_test_that_leaves_one(tmp_path):
    """THE CALL. The helpers above are only worth anything if conftest runs them: a real
    pytest process, this repository's conftest, one test that leaks and one that does not."""
    # Nothing above the inner rootdir is the inner run's business. This conftest fails the
    # run if it is ever loaded, which is what dropping `--confcutdir` does (GRPH-2393).
    (tmp_path / "conftest.py").write_text(
        "raise RuntimeError('the inner pytest looked above its --confcutdir')\n")
    root = tmp_path / "inner"
    root.mkdir()
    case = root / "test_leak_case.py"
    case.write_text(textwrap.dedent('''
        import threading
        from http.server import BaseHTTPRequestHandler, HTTPServer

        import httpx


        def test_leaves_a_serve_loop_on_a_closed_socket():
            httpd = HTTPServer(("127.0.0.1", 0), BaseHTTPRequestHandler)
            threading.Thread(target=httpd.serve_forever, daemon=True, name="leaked").start()
            # Any answer (501 here: no do_GET) proves the loop is running before the close.
            url = f"http://127.0.0.1:{httpd.server_address[1]}/"
            assert httpx.get(url, timeout=5).status_code == 501
            httpd.server_close()


        def test_the_one_after_it_starts_clean():
            from tests import stubserver

            assert stubserver.closed_but_serving() == []
    '''))
    env = dict(os.environ)
    # Its own database and no xdist worker identity: this is a second, serial pytest.
    env["DATABASE_URL"] = f"sqlite:///{tmp_path / 'inner.db'}"
    for name in ("PYTEST_XDIST_WORKER", "PYTEST_XDIST_WORKER_COUNT", "GRAPHBAN_TEST_SHARD",
                 "GB_SCHEMA_PROBE_DIR", "GB_STACKDUMP_DIR", "PYTEST_CURRENT_TEST"):
        env.pop(name, None)
    run = subprocess.run(
        [sys.executable, "-m", "pytest", "-q", "-p", "tests.conftest", "-p", "no:cacheprovider",
         "-p", "no:xdist", "--rootdir", str(root), "--confcutdir", str(root),
         "-c", os.devnull, str(case)],
        cwd=BACKEND, env=env, capture_output=True, text=True, timeout=240)
    out = run.stdout + run.stderr
    assert run.returncode == 1, out
    assert "1 error" in out and "2 passed" in out, out
    assert "ERROR" in out and "test_leaves_a_serve_loop_on_a_closed_socket" in out, out
    assert "leaked" in out and "Call `shutdown()` before `server_close()`" in out, out
    # GRPH-2393: the template's seed writes no spans, so it never waits on its own lock.
    assert "llm span write failed" not in out, out
