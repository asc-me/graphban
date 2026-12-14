"""GRPH-2053 (P106 Bridge — request handling): an OpenAI-compatible request becomes one
fresh print-mode harness run, and its output becomes a chat completion — with usage only
when the harness reported it, and a typed provider error (never an empty answer) otherwise."""
from __future__ import annotations

import json
import os
import socket
import subprocess
import sys
import threading
import urllib.error
import urllib.request

import pytest

from gban import config, harness

# Measured from `claude --print --output-format json` (2.x), trimmed.
CLAUDE_OK = json.dumps({
    "type": "result", "subtype": "success", "is_error": False, "result": "graded: yes",
    "usage": {"input_tokens": 2, "cache_creation_input_tokens": 566,
              "cache_read_input_tokens": 0, "output_tokens": 4}})
CLAUDE_NO_USAGE = json.dumps({"type": "result", "is_error": False, "result": "graded: yes"})
CLAUDE_LIMIT = "You've hit your session limit · resets 12:20pm (America/New_York)\n"


@pytest.fixture()
def home(tmp_path, monkeypatch):
    monkeypatch.setenv(config.HOME_ENV, str(tmp_path))
    monkeypatch.setattr(harness.shutil, "which", lambda b: f"/bin/{b}")
    return tmp_path


def fake(code=0, out="", err="", calls=None, raises=None):
    def run(argv, stdin, cwd, timeout, **kw):
        if calls is not None:
            calls.append({"argv": argv, "stdin": stdin, "cwd": cwd, "timeout": timeout, **kw})
        if raises is not None:
            raise raises
        return code, out, err
    return run


def body(**extra):
    return {"model": "claude", "messages": [
        {"role": "system", "content": "You grade answers."},
        {"role": "user", "content": "Grade this."}], **extra}


def test_text_becomes_the_completion_with_usage_when_reported(home):
    status, got = harness.handle_completion(body(), run=fake(out=CLAUDE_OK))
    assert status == 200
    assert got["object"] == "chat.completion"
    assert got["choices"][0]["message"] == {"role": "assistant", "content": "graded: yes"}
    assert got["choices"][0]["finish_reason"] == "stop"
    assert got["usage"] == {"prompt_tokens": 568, "completion_tokens": 4, "total_tokens": 572}


def test_no_usage_field_when_the_harness_reports_none(home):
    status, got = harness.handle_completion(body(), run=fake(out=CLAUDE_NO_USAGE))
    assert status == 200 and got["choices"][0]["message"]["content"] == "graded: yes"
    assert "usage" not in got  # never zeros, never an estimate


def test_partial_usage_is_absent_not_half_zero(home):
    out = json.dumps({"result": "x", "usage": {"input_tokens": 3}})
    assert "usage" not in harness.handle_completion(body(), run=fake(out=out))[1]


def test_claude_system_prompt_goes_through_its_flag_and_tools_are_off(home):
    calls = []
    harness.handle_completion(body(), run=fake(out=CLAUDE_OK, calls=calls))
    (call,) = calls
    argv = call["argv"]
    assert argv[0] == "/bin/claude" and "--print" in argv
    assert argv[argv.index("--system-prompt") + 1] == "You grade answers."
    assert argv[argv.index("--tools") + 1] == ""
    assert "--no-session-persistence" in argv
    assert call["stdin"] == "Grade this."  # prompt not prefixed: the flag carried the system
    assert call["timeout"] == harness.DEFAULT_TIMEOUT


def test_grok_system_prompt_uses_its_own_flag_and_prompt_file(home):
    calls = []
    out = json.dumps({"text": "ok"})
    harness.handle_completion(body(model="grok"), run=fake(out=out, calls=calls))
    argv = calls[0]["argv"]
    assert argv[0] == "/bin/grok"
    assert argv[argv.index("--system-prompt-override") + 1] == "You grade answers."
    assert "--prompt-file" in argv and calls[0]["stdin"] is None


def test_grok_argv_turns_tools_off_and_reasoning_low(home):
    # GRPH-2092: no built-in tools and low reasoning, alongside the one-turn flags.
    calls = []
    harness.handle_completion(body(model="grok"), run=fake(out=json.dumps({"text": "ok"}),
                                                            calls=calls))
    argv = calls[0]["argv"]
    assert argv[argv.index("--tools") + 1] == ""
    assert argv[argv.index("--reasoning-effort") + 1] == "low"
    assert argv[argv.index("--max-turns") + 1] == "1"
    assert "--no-subagents" in argv and "--disable-web-search" in argv


@pytest.mark.parametrize("given", [True, False])
def test_grok_runs_with_a_fresh_empty_home_and_the_users_auth(home, monkeypatch, tmp_path,
                                                             given):
    real_home = tmp_path / "realhome"
    real_home.mkdir()
    monkeypatch.setenv(harness.GrokHarness.HOME_VAR, str(real_home))
    if given:
        monkeypatch.setenv("GROK_AUTH_PATH", "/elsewhere/auth.json")
    else:
        monkeypatch.delenv("GROK_AUTH_PATH", raising=False)
    seen = {}

    def run(argv, stdin, cwd, timeout, env=None):
        seen.update(env=env, listing=sorted(os.listdir(env["HOME"])), cwd=cwd)
        return 0, json.dumps({"text": "ok"}), ""
    status, _ = harness.handle_completion(body(model="grok"), run=run)
    assert status == 200
    env = seen["env"]
    assert env["HOME"] != str(real_home) and env["HOME"] != seen["cwd"]
    assert env["USERPROFILE"] == env["HOME"]  # Windows reads USERPROFILE, not HOME
    assert seen["listing"] == []  # empty: no skills, MCP servers, plugins or hooks
    assert not os.path.exists(env["HOME"])  # removed after the call
    assert env["GROK_AUTH_PATH"] == ("/elsewhere/auth.json" if given else
                                     str(real_home / ".grok" / "auth.json"))
    assert env.get("PATH") == os.environ.get("PATH")


def test_claude_runs_with_the_callers_environment_unchanged(home):
    calls = []
    harness.handle_completion(body(), run=fake(out=CLAUDE_OK, calls=calls))
    assert "env" not in calls[0]  # nothing passed: subprocess inherits the caller's env


@pytest.mark.skipif(sys.platform == "win32", reason="fake binary is a POSIX script")
def test_a_fake_grok_binary_sees_the_isolated_home(tmp_path, monkeypatch):
    monkeypatch.setenv(config.HOME_ENV, str(tmp_path / "gban"))
    real_home = tmp_path / "realhome"
    real_home.mkdir()
    monkeypatch.setenv(harness.GrokHarness.HOME_VAR, str(real_home))
    monkeypatch.delenv("GROK_AUTH_PATH", raising=False)
    record = tmp_path / "seen.json"
    bindir = tmp_path / "bin"
    bindir.mkdir()
    script = bindir / "grok"
    script.write_text(
        f"#!{sys.executable}\n"
        "import json, os, sys\n"
        f"open({str(record)!r}, 'w').write(json.dumps({{'HOME': os.environ['HOME'],"
        " 'AUTH': os.environ.get('GROK_AUTH_PATH')}))\n"
        "sys.stdout.write(json.dumps({'text': '{\"grade\": \"yes\"}'}))\n")
    script.chmod(0o755)
    monkeypatch.setenv("PATH", f"{bindir}{os.pathsep}{os.environ.get('PATH', '')}")
    text, _ = harness.run_harness(harness.GrokHarness(), "You grade.", "Grade this.")
    assert text == '{"grade": "yes"}'
    seen = json.loads(record.read_text())
    assert seen["HOME"] != str(real_home) and not os.path.exists(seen["HOME"])
    assert seen["AUTH"] == str(real_home / ".grok" / "auth.json")


def test_a_harness_without_a_system_flag_gets_it_prepended():
    adapter = harness.HarnessAdapter()
    assert adapter.prompt("SYS", "ask") == "SYS\n\nask"


def test_json_mode_hint_and_transcript(home):
    calls = []
    b = {"model": "claude", "response_format": {"type": "json_object"}, "messages": [
        {"role": "user", "content": [{"type": "text", "text": "q1"}]},
        {"role": "assistant", "content": "a1"},
        {"role": "user", "content": "q2"}]}
    harness.handle_completion(b, run=fake(out=CLAUDE_OK, calls=calls))
    sent = calls[0]["stdin"]
    assert sent.startswith("User: q1\n\nAssistant: a1\n\nUser: q2")
    assert sent.endswith(harness.JSON_HINT)
    assert "--system-prompt" not in calls[0]["argv"]


def test_every_request_is_a_fresh_run_in_a_fresh_empty_dir(home):
    calls = []
    run = fake(out=CLAUDE_OK, calls=calls)
    harness.handle_completion(body(), run=run)
    harness.handle_completion(body(), run=run)
    assert calls[0]["cwd"] != calls[1]["cwd"]
    assert not any(a in ("--continue", "--resume", "-c", "-r") for c in calls for a in c["argv"])


def test_timeout_is_a_typed_provider_error(home):
    status, got = harness.handle_completion(
        body(), timeout=5, run=fake(raises=subprocess.TimeoutExpired("claude", 5)))
    assert status == 504 and got["error"]["type"] == harness.TIMEOUT
    assert "5s" in got["error"]["message"]


def test_configured_timeout_is_used(home):
    config._write(harness.state_path(), {"timeout": 30})
    calls = []
    harness.handle_completion(body(), run=fake(out=CLAUDE_OK, calls=calls))
    assert calls[0]["timeout"] == 30


def test_non_zero_exit_is_a_harness_error_not_an_empty_answer(home):
    status, got = harness.handle_completion(body(), run=fake(code=2, err="boom\n"))
    assert status == 502 and got["error"]["type"] == harness.HARNESS_ERROR
    assert "choices" not in got


def test_usage_limit_is_reported_as_a_usage_limit(home):
    pytest.importorskip("gbfleet.adapters")
    status, got = harness.handle_completion(body(), run=fake(code=1, out=CLAUDE_LIMIT))
    assert status == 429 and got["error"]["type"] == harness.USAGE_LIMIT
    assert "resets 12:20pm" in got["error"]["message"]


@pytest.mark.parametrize("out", ["", "not json", "[]", json.dumps({"result": ""}),
                                 json.dumps({"result": {"tool_use": 1}}),
                                 json.dumps({"is_error": True, "result": "bad"})])
def test_output_with_no_text_answer_is_a_harness_error(home, out):
    status, got = harness.handle_completion(body(), run=fake(out=out))
    assert status == 502 and got["error"]["type"] == harness.HARNESS_ERROR


def test_missing_binary_is_unavailable(home, monkeypatch):
    monkeypatch.setattr(harness.shutil, "which", lambda b: None)
    status, got = harness.handle_completion(body(), run=fake(out=CLAUDE_OK))
    assert status == 503 and got["error"]["type"] == harness.UNAVAILABLE


@pytest.mark.parametrize("b", [{"model": "codex", "messages": [{"role": "user", "content": "x"}]},
                               {"model": "claude", "messages": []},
                               {"model": "claude", "messages": [{"role": "system", "content": "x"}]}])
def test_bad_requests_are_refused(home, b):
    assert harness.handle_completion(b, run=fake(out=CLAUDE_OK))[0] == 400


def test_one_request_at_a_time_per_harness(home):
    active, peak, gate = [0], [0], threading.Event()

    def run(argv, stdin, cwd, timeout):
        active[0] += 1
        peak[0] = max(peak[0], active[0])
        gate.wait(0.2)
        active[0] -= 1
        return 0, CLAUDE_OK, ""

    threads = [threading.Thread(target=harness.handle_completion, args=(body(),),
                                kwargs={"run": run}) for _ in range(3)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert peak[0] == 1


def _free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def test_served_by_default_behind_the_token(home, monkeypatch):
    real = harness.handle_completion
    monkeypatch.setattr(harness, "chat_routes", lambda: {
        ("POST", harness.COMPLETIONS_PATH): lambda b: real(b, run=fake(out=CLAUDE_OK))})
    port, ready = _free_port(), threading.Event()
    holder = {}

    def on_ready(servers):
        holder["s"] = servers
        ready.set()

    t = threading.Thread(target=harness.serve, kwargs={
        "host": "127.0.0.1", "port": port, "token": "gbh_t", "ready": on_ready}, daemon=True)
    t.start()
    assert ready.wait(5)
    try:
        def post(token):
            req = urllib.request.Request(
                f"http://127.0.0.1:{port}{harness.COMPLETIONS_PATH}",
                data=json.dumps(body()).encode(), method="POST",
                headers={"Authorization": f"Bearer {token}",
                         "Content-Type": "application/json"})
            try:
                with urllib.request.urlopen(req, timeout=5) as r:
                    return r.status, json.loads(r.read())
            except urllib.error.HTTPError as e:
                return e.code, json.loads(e.read())
        assert post("wrong")[0] == 401
        status, got = post("gbh_t")
        assert status == 200 and got["choices"][0]["message"]["content"] == "graded: yes"
    finally:
        holder["s"][0].shutdown()
        t.join(5)


def test_a_refused_post_reads_its_body_before_answering(home):
    """GRPH-2231. The 401 for a wrong token is answered only after the body is read, so
    the socket closes cleanly (FIN) instead of resetting under the client (RST), which
    Windows reports as WinError 10053. Sabotage: drop `self._drain()` before the 401 and
    the large send below fails with a reset or loses the answer."""
    port, ready = _free_port(), threading.Event()
    holder = {}

    def on_ready(servers):
        holder["s"] = servers
        ready.set()

    t = threading.Thread(target=harness.serve, kwargs={
        "host": "127.0.0.1", "port": port, "token": "gbh_t", "routes": {},
        "ready": on_ready}, daemon=True)
    t.start()
    assert ready.wait(5)
    try:
        payload = b"x" * (harness.DRAIN_LIMIT // 2)
        head = (f"POST {harness.COMPLETIONS_PATH} HTTP/1.1\r\nHost: 127.0.0.1\r\n"
                f"Authorization: Bearer wrong\r\nContent-Type: application/json\r\n"
                f"Content-Length: {len(payload)}\r\nConnection: close\r\n\r\n").encode()
        with socket.create_connection(("127.0.0.1", port), timeout=5) as s:
            s.sendall(head)
            for i in range(0, len(payload), 4096):
                s.sendall(payload[i:i + 4096])
            got = b""
            while chunk := s.recv(65536):
                got += chunk
        assert got.startswith((b"HTTP/1.0 401", b"HTTP/1.1 401"))
        assert b"unauthorized" in got
    finally:
        holder["s"][0].shutdown()
        t.join(5)


def test_a_full_queue_answers_busy_and_frees_as_requests_finish(home, monkeypatch):
    """GRPH-2059. Sabotage: admit unconditionally in HarnessQueue.admit and the extra
    request waits instead of answering 503."""
    monkeypatch.setitem(harness._QUEUES, "claude", harness.HarnessQueue(depth=2))
    started, release = threading.Event(), threading.Event()

    def run(argv, stdin, cwd, timeout):
        started.set()
        release.wait(5)
        return 0, CLAUDE_OK, ""

    results: list = []
    threads = [threading.Thread(target=lambda: results.append(
        harness.handle_completion(body(), run=run))) for _ in range(2)]
    for t in threads:
        t.start()
    assert started.wait(5)
    for _ in range(50):  # both admitted: one running, one waiting
        if harness._QUEUES["claude"].admitted == 2:
            break
        threading.Event().wait(0.02)
    status, got = harness.handle_completion(body(), run=fake(out=CLAUDE_OK))
    assert status == 503 and got["error"]["type"] == harness.BUSY
    release.set()
    for t in threads:
        t.join(5)
    assert [r[0] for r in results] == [200, 200]
    assert harness._QUEUES["claude"].admitted == 0
    assert harness.handle_completion(body(), run=fake(out=CLAUDE_OK))[0] == 200


def test_busy_carries_retry_after_over_the_wire(home, monkeypatch):
    monkeypatch.setattr(harness, "chat_routes", lambda: {
        ("POST", harness.COMPLETIONS_PATH):
            lambda b: (503, harness.busy("claude", 4).payload())})
    port, ready = _free_port(), threading.Event()
    holder = {}

    def on_ready(servers):
        holder["s"] = servers
        ready.set()

    t = threading.Thread(target=harness.serve, kwargs={
        "host": "127.0.0.1", "port": port, "token": "gbh_t", "ready": on_ready}, daemon=True)
    t.start()
    assert ready.wait(5)
    try:
        req = urllib.request.Request(
            f"http://127.0.0.1:{port}{harness.COMPLETIONS_PATH}",
            data=json.dumps(body()).encode(), method="POST",
            headers={"Authorization": "Bearer gbh_t", "Content-Type": "application/json"})
        with pytest.raises(urllib.error.HTTPError) as e:
            urllib.request.urlopen(req, timeout=5)
        assert e.value.code == 503
        assert e.value.headers["Retry-After"] == str(harness.BUSY_RETRY_AFTER)
        assert json.loads(e.value.read())["error"]["type"] == "busy"
    finally:
        holder["s"][0].shutdown()
        t.join(5)
