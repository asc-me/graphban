"""GRPH-2075 (P106 Detection meets Bridge): the machine report's probe against the REAL bridge.

`machine._probe_bridge` asks `GET /v1/harnesses/<name>/probe`; each half used to be tested
against its own fake of the other, and the bridge served no such route (every probe a 404).
Here the real report talks to the real bridge handler with its real routes, served on a
loopback port, and a fake harness BINARY on PATH stands in only for the vendor's CLI."""
from __future__ import annotations

import json
import os
import socket
import sys
import threading
import urllib.error
import urllib.request
from pathlib import Path

import pytest

from gban import config, harness, machine

FIXTURES = Path(__file__).parent / "fixtures" / "harness"
CLAUDE_TEXT = json.dumps({"type": "result", "is_error": False, "result": "ok",
                          "usage": {"input_tokens": 3, "output_tokens": 1}})

pytestmark = pytest.mark.skipif(sys.platform == "win32", reason="fake binary is a POSIX script")


@pytest.fixture()
def home(tmp_path, monkeypatch):
    monkeypatch.setenv(config.HOME_ENV, str(tmp_path / "home"))
    (tmp_path / "home").mkdir()
    return tmp_path


def _fake_binary(tmp_path: Path, monkeypatch, name: str, code: int, stdout: str,
                 stderr: str = "") -> Path:
    """A `name` executable first on PATH that records each call and prints the given output."""
    bindir = tmp_path / "bin"
    bindir.mkdir(exist_ok=True)
    calls = tmp_path / f"{name}.calls"
    script = bindir / name
    script.write_text(
        f"#!{sys.executable}\n"
        "import sys\n"
        f"open({str(calls)!r}, 'a').write(' '.join(sys.argv[1:]) + '\\n')\n"
        f"sys.stdout.write({stdout!r})\n"
        f"sys.stderr.write({stderr!r})\n"
        f"sys.exit({code})\n")
    script.chmod(0o755)
    monkeypatch.setenv("PATH", f"{bindir}{os.pathsep}{os.environ.get('PATH', '')}")
    return calls


def _free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


@pytest.fixture()
def bridge(home):
    """The real bridge: its token and port in harness.json (what the report reads), its
    real routes, served in-process on loopback."""
    port = _free_port()
    token = harness.mint_token(port=port)
    server = harness.bind("127.0.0.1", port, harness.make_handler(token, harness.chat_routes()))
    threading.Thread(target=server.serve_forever, daemon=True).start()
    yield port, token
    server.shutdown()
    server.server_close()


def test_a_harness_that_answers_text_is_available(home, bridge, monkeypatch):
    calls = _fake_binary(home, monkeypatch, "claude", 0, CLAUDE_TEXT)
    assert machine._probe_bridge("claude") == {"state": "available", "detail": ""}
    assert "--print" in calls.read_text()  # the real adapter ran the binary in print mode


def test_the_captured_sign_in_fixture_reads_not_signed_in(home, bridge, monkeypatch):
    fx = json.loads((FIXTURES / "claude_not_signed_in.json").read_text())
    _fake_binary(home, monkeypatch, "claude", fx["code"], fx["stdout"], fx["stderr"])
    got = machine._probe_bridge("claude")
    assert got["state"] == "not_signed_in"
    assert "Not logged in" in got["detail"]


def test_grok_sign_in_fixture_reads_not_signed_in(home, bridge, monkeypatch):
    fx = json.loads((FIXTURES / "grok_not_signed_in.json").read_text())
    _fake_binary(home, monkeypatch, "grok", fx["code"], fx["stdout"], fx["stderr"])
    assert machine._probe_bridge("grok")["state"] == "not_signed_in"


def test_an_unrecognised_failure_is_an_error_with_its_detail(home, bridge, monkeypatch):
    _fake_binary(home, monkeypatch, "claude", 3, "segfault-ish nonsense\n")
    got = machine._probe_bridge("claude")
    assert got["state"] == "error"
    assert "harness_error" in got["detail"] and "nonsense" in got["detail"]


@pytest.mark.parametrize("name", ["codex", "nope"])
def test_an_unknown_or_unoffered_name_is_an_error_not_a_404(home, bridge, name):
    got = machine._probe_bridge(name)
    assert got["state"] == "error"
    assert "HTTP 404" not in got["detail"] and "not a harness this bridge offers" in got["detail"]


def test_the_probe_without_the_token_is_refused_before_any_harness_runs(home, bridge, monkeypatch):
    port, _ = bridge
    calls = _fake_binary(home, monkeypatch, "claude", 0, CLAUDE_TEXT)
    for headers in ({}, {"Authorization": "Bearer wrong"}):
        req = urllib.request.Request(f"http://127.0.0.1:{port}/v1/harnesses/claude/probe",
                                     headers=headers)
        with pytest.raises(urllib.error.HTTPError) as exc:
            urllib.request.urlopen(req, timeout=5)
        assert exc.value.code == 401
    assert not calls.exists()  # the harness never ran


def test_a_timeout_is_an_error(home, monkeypatch):
    import subprocess

    def hang(argv, stdin, cwd, timeout):
        raise subprocess.TimeoutExpired(argv, timeout)

    monkeypatch.setattr(harness.shutil, "which", lambda b: f"/bin/{b}")
    status, got = harness.handle_probe({"name": "claude"}, run=hang)
    assert status == 200 and got["state"] == "error" and got["detail"].startswith("timeout:")


def test_the_probe_takes_the_harness_slot_and_a_full_queue_is_busy(home, monkeypatch):
    monkeypatch.setattr(harness.shutil, "which", lambda b: f"/bin/{b}")
    queue = harness._QUEUES["claude"]
    ran = []
    monkeypatch.setattr(queue, "admitted", queue.depth)
    status, got = harness.handle_probe({"name": "claude"},
                                       run=lambda *a: ran.append(a) or (0, CLAUDE_TEXT, ""))
    assert got["state"] == "error" and got["detail"].startswith("busy:") and not ran


def test_the_report_waits_past_the_bridges_own_probe_give_up():
    # GRPH-2075: the machine report's client wait must outlast the bridge's
    # probe timeout, or a working bridge that is still running a real one-shot
    # probe reads as `bridge_not_running`. Pinned as a relationship, not a literal.
    assert machine.PROBE_TIMEOUT_SECONDS > harness.PROBE_TIMEOUT
