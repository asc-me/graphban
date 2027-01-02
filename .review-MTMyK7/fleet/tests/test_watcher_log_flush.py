"""A watcher's log lines reach a redirected stdout as they are written (GRPH-3224).

Installed as a service, a watcher's stdout is a file, which Python buffers in blocks: the log
stayed empty while it ran and SIGTERM threw the buffer away. Only a real process with a real
file shows that, so each test here starts one.
"""

import os
import subprocess
import sys
import threading
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest

from conftest import make_stub_binary
from gbfleet import watcher

#: The first thing every watcher's cycle logs when the server cannot say whether it is paused.
LINE = "watcher: could not read its pause state"
#: A bound for a process that is stuck, not a time any assertion is about.
STUCK_AFTER = 60


@contextmanager
def holding_server():
    """Refuses the watcher's pause read, which it logs, then holds its next request unanswered.
    `asked` is set on that request: the line has been logged by then, and the watcher is still
    running, waiting for its answer."""
    refused, asked, release = threading.Event(), threading.Event(), threading.Event()

    class Handler(BaseHTTPRequestHandler):
        def _answer(self):
            self.rfile.read(int(self.headers.get("Content-Length") or 0))
            if self.path.startswith("/api/fleet/watchers/paused"):
                refused.set()
            elif refused.is_set():
                asked.set()
                release.wait(STUCK_AFTER)
            try:
                self.send_response(500)
                self.send_header("Content-Length", "0")
                self.end_headers()
            except OSError:
                pass  # the watcher was stopped while it waited

        do_GET = do_POST = _answer

        def log_message(self, *_args):
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    server.daemon_threads = True
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield f"http://127.0.0.1:{server.server_port}", asked
    finally:
        release.set()
        server.shutdown()
        server.server_close()
        thread.join()


@pytest.mark.parametrize("event", watcher.EVENTS)
def test_a_watchers_lines_are_in_the_file_while_it_runs_and_after_it_is_stopped(
        event, tmp_path, git_repo):
    home = tmp_path / "home"
    home.mkdir()
    claude = make_stub_binary(tmp_path / "claude", prints="2.1.233 (Claude Code)")
    env = {k: v for k, v in os.environ.items()
           if k != "PYTHONUNBUFFERED" and not k.startswith(("GBFLEET_", "GRAPHBAN_"))}
    env.update(HOME=str(home), USERPROFILE=str(home), XDG_CONFIG_HOME=str(home / ".config"),
               GBFLEET_API_KEY="gb_test", NO_PROXY="127.0.0.1")
    log, err = tmp_path / "watcher.log", tmp_path / "watcher.err"
    with holding_server() as (url, asked), log.open("wb") as out, err.open("wb") as errors:
        proc = subprocess.Popen(
            [sys.executable, "-m", "gbfleet.cli", "until", "--on", event, "--server", url,
             "--project", "p", "--repo", str(git_repo), "--adapter", "claude:opus",
             "--binary", str(claude)],
            stdin=subprocess.DEVNULL, stdout=out, stderr=errors, env=env)
        try:
            assert asked.wait(STUCK_AFTER), (
                f"the watcher never made a request after its pause read: {err.read_text(encoding='utf-8')}")
            assert proc.poll() is None
            running = log.read_text(encoding="utf-8")
            assert LINE in running, "a logged line is not in the file while the watcher runs"
            proc.terminate()
            proc.wait(STUCK_AFTER)
        finally:
            if proc.poll() is None:
                proc.kill()
                proc.wait()
    assert log.read_text(encoding="utf-8").startswith(running)
