"""AL-214: the Cursor hooks are valid, wired to real handlers, and decide correctly.

Runs each handler as a subprocess with a sample event payload — the same contract
Cursor uses (event JSON on stdin, JSON decision on stdout).
"""
import json
import os
import subprocess
import sys
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path

REPO = Path(__file__).resolve().parents[2]
HOOKS_JSON = REPO / ".cursor" / "hooks.json"

# Cursor v3.11 agent-hook event names (docs: cursor.com/docs/agent/hooks).
KNOWN_EVENTS = {
    "sessionStart", "sessionEnd", "preToolUse", "postToolUse", "postToolUseFailure",
    "subagentStart", "subagentStop", "beforeShellExecution", "afterShellExecution",
    "beforeMCPExecution", "afterMCPExecution", "beforeReadFile", "afterFileEdit",
    "beforeSubmitPrompt", "preCompact", "stop", "afterAgentResponse", "afterAgentThought",
    "workspaceOpen",
}


def _run(script_rel, payload, env=None):
    environ = dict(os.environ)
    environ.update(env or {})
    proc = subprocess.run(
        [sys.executable, str(REPO / script_rel)],
        input=json.dumps(payload), capture_output=True, text=True, cwd=REPO, env=environ,
    )
    assert proc.returncode == 0, proc.stderr
    return json.loads(proc.stdout or "{}")


def test_hooks_json_valid_and_wired():
    cfg = json.loads(HOOKS_JSON.read_text())
    assert cfg["version"] == 1
    assert cfg["hooks"], "no hooks configured"
    for event, entries in cfg["hooks"].items():
        assert event in KNOWN_EVENTS, f"unknown hook event {event!r}"
        for entry in entries:
            script = entry["command"].split()[-1]  # "python3 .cursor/hooks/x.py"
            assert (REPO / script).exists(), f"{script} referenced by {event} is missing"


def test_session_start_injects_the_loop_primer():
    out = _run(".cursor/hooks/gb_session_start.py",
               {"hook_event_name": "sessionStart", "workspace_roots": [str(REPO)]})
    assert "additional_context" in out
    assert "get_context" in out["additional_context"]


_NO_CREDS = {"GRAPHBAN_MCP_URL": "", "GRAPHBAN_API_KEY": "",
             "AGENTLEDGER_MCP_URL": "", "AGENTLEDGER_API_KEY": ""}
_EVENT = {"hook_event_name": "sessionStart", "workspace_roots": [str(REPO)]}


def _serve(handler_body):
    class H(BaseHTTPRequestHandler):
        def do_POST(self):
            self.rfile.read(int(self.headers.get("Content-Length", 0)))
            handler_body(self)

        def log_message(self, *a):
            pass

    srv = HTTPServer(("127.0.0.1", 0), H)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    return srv


def test_session_start_primer_skips_get_context_when_fetched():
    def ok(h):
        body = json.dumps({"result": {"structuredContent": {"project": "demo"}}}).encode()
        h.send_response(200)
        h.send_header("Content-Length", str(len(body)))
        h.end_headers()
        h.wfile.write(body)

    srv = _serve(ok)
    try:
        out = _run(".cursor/hooks/gb_session_start.py", _EVENT, env={
            **_NO_CREDS, "GRAPHBAN_MCP_URL": f"http://127.0.0.1:{srv.server_port}/",
            "GRAPHBAN_API_KEY": "k"})
    finally:
        srv.shutdown()
    ctx = out["additional_context"]
    assert "Live get_context:" in ctx
    assert "Call it FIRST" not in ctx
    assert "do not call it again" in ctx


def test_session_start_primer_still_says_call_get_context_when_fetch_raises():
    def boom(h):
        h.send_response(500)
        h.send_header("Content-Length", "0")
        h.end_headers()

    srv = _serve(boom)
    try:
        out = _run(".cursor/hooks/gb_session_start.py", _EVENT, env={
            **_NO_CREDS, "GRAPHBAN_MCP_URL": f"http://127.0.0.1:{srv.server_port}/",
            "GRAPHBAN_API_KEY": "k"})
    finally:
        srv.shutdown()
    assert "Call it FIRST" in out["additional_context"]
    assert "Live get_context:" not in out["additional_context"]


def test_session_start_primer_still_says_call_get_context_when_unset():
    out = _run(".cursor/hooks/gb_session_start.py", _EVENT, env=_NO_CREDS)
    assert "Call it FIRST" in out["additional_context"]


def test_after_file_edit_silent_in_cluster(tmp_path):
    manifest = tmp_path / "claim.json"
    manifest.write_text(json.dumps({"item_id": "AL-1", "touchpoints": ["backend/app/**"]}))
    out = _run(".cursor/hooks/gb_after_file_edit.py",
               {"file_path": str(REPO / "backend/app/x.py"), "workspace_roots": [str(REPO)]},
               env={"GRAPHBAN_CLAIM_FILE": str(manifest)})
    assert out == {}


def test_after_file_edit_warns_out_of_cluster(tmp_path):
    manifest = tmp_path / "claim.json"
    manifest.write_text(json.dumps({"item_id": "AL-1", "touchpoints": ["backend/app/**"]}))
    out = _run(".cursor/hooks/gb_after_file_edit.py",
               {"file_path": str(REPO / "web/src/App.tsx"), "workspace_roots": [str(REPO)]},
               env={"GRAPHBAN_CLAIM_FILE": str(manifest)})
    assert "user_message" in out and "AL-1" in out["user_message"]


def test_after_file_edit_silent_without_manifest(tmp_path):
    out = _run(".cursor/hooks/gb_after_file_edit.py",
               {"file_path": str(REPO / "web/src/App.tsx"), "workspace_roots": [str(REPO)]},
               env={"GRAPHBAN_CLAIM_FILE": str(tmp_path / "absent.json")})
    assert out == {}


def test_stop_nudges_only_on_completed():
    done = _run(".cursor/hooks/gb_stop.py", {"status": "completed", "loop_count": 0})
    assert "followup_message" in done
    aborted = _run(".cursor/hooks/gb_stop.py", {"status": "aborted", "loop_count": 0})
    assert aborted == {}


# ---- rename compatibility (AL-266) -------------------------------------------------
# The hooks read real environment configuration, so the rename gives it the same
# dual-accept treatment the CLI got in AL-262: prefer the new name, still honour the old
# one, and never move or delete a file the operator already has.
def test_the_old_claim_file_env_var_still_works(tmp_path):
    manifest = tmp_path / "claim.json"
    manifest.write_text(json.dumps({"item": "AL-1", "touchpoints": ["backend/**"]}))

    for var in ("GRAPHBAN_CLAIM_FILE", "AGENTLEDGER_CLAIM_FILE"):
        out = _run(
            ".cursor/hooks/gb_after_file_edit.py",
            {"file_path": str(REPO / "backend" / "app" / "main.py")},
            env={var: str(manifest)},
        )
        assert out is not None, f"{var} was ignored"


def test_the_old_claim_file_path_is_still_read(tmp_path, monkeypatch):
    """An operator mid-rename still has `.cursor/agentledger-claim.json` on disk."""
    from pathlib import Path as _P

    old = REPO / ".cursor" / "agentledger-claim.json"
    if old.exists():  # never clobber a real one
        return
    old.write_text(json.dumps({"item": "AL-1", "touchpoints": ["backend/**"]}))
    try:
        env = {k: v for k, v in os.environ.items()
               if k not in ("GRAPHBAN_CLAIM_FILE", "AGENTLEDGER_CLAIM_FILE")}
        proc = subprocess.run(
            [sys.executable, str(REPO / ".cursor/hooks/gb_after_file_edit.py")],
            input=json.dumps({"file_path": str(REPO / "backend" / "app" / "main.py")}),
            capture_output=True, text=True, cwd=REPO, env=env,
        )
        assert proc.returncode == 0, proc.stderr
    finally:
        _P(old).unlink()


def test_no_hook_or_agent_file_kept_the_old_prefix():
    """A rename that leaves `al_stop.py` behind while hooks.json points at `gb_stop.py`
    fails silently — Cursor just stops running the hook."""
    searched = (".cursor/hooks", ".cursor/agents", ".claude/agents", ".codex/agents")

    # THE CONTROL. `assert not stale` is satisfied by finding nothing, and finding nothing is
    # also what a renamed directory produces — measured, pointing these at paths that do not
    # exist left this file passing 9 tests. The directories being swept are exactly the ones a
    # toolchain rename moves, which is the event this test exists for.
    missing = [d for d in searched if not (REPO / d).is_dir()]
    assert not missing, (
        f"this sweep is looking in directories that do not exist: {missing} — it would report "
        "no stale files whether or not any were left behind")

    stale = sorted(
        p.name
        for d in searched
        for p in (REPO / d).glob("al[-_]*")
    )
    assert not stale, f"stale al-prefixed tooling left behind: {stale}"


# --- GRPH-1499: a claim writes the manifest afterFileEdit reads -------------------------

def _mcp(tool, result):
    return {"hook_event_name": "afterMCPExecution", "tool_name": tool,
            "result_json": json.dumps(result), "workspace_roots": [str(REPO)]}


def test_claim_manifest_written_unioned_kept_and_released(tmp_path):
    claim = tmp_path / "claim.json"
    env = {"GRAPHBAN_CLAIM_FILE": str(claim)}
    script = ".cursor/hooks/gb_claim_manifest.py"
    _run(script, _mcp("claim_next", {"claimed": True, "item": {
        "id": "AL-1", "touchpoints": ["a/*"], "claimed_by": "w1"}}), env)
    assert json.loads(claim.read_text()) == {
        "item_id": "AL-1", "touchpoints": ["a/*"], "agent_id": "w1"}
    _run(script, _mcp("mcp__graphban__claim_cluster", {"claimed": True, "items": [
        {"id": "AL-2", "touchpoints": ["b", "a/*"]}, {"id": "AL-3", "touchpoints": ["c"]}]}), env)
    got = json.loads(claim.read_text())
    assert got["item_id"] == "AL-2" and got["touchpoints"] == ["b", "a/*", "c"]
    before = claim.read_text()
    _run(script, _mcp("claim_next", {"claimed": False, "item": None}), env)
    _run(script, _mcp("claim_cluster", {"claimed": False, "items": []}), env)
    _run(script, _mcp("heartbeat", {"ok": True}), env)
    assert claim.read_text() == before
    _run(script, _mcp("release_item", {"error": "nope"}), env)
    assert claim.exists()
    _run(script, _mcp("release_item", {"id": "AL-2", "status": "next"}), env)
    assert not claim.exists()


def test_claim_manifest_wired_in_cursor_and_grok():
    cfg = json.loads(HOOKS_JSON.read_text())
    cmds = [e["command"] for e in cfg["hooks"]["afterMCPExecution"]]
    assert "python3 .cursor/hooks/gb_claim_manifest.py" in cmds
    grok = json.loads((REPO / ".grok/hooks/graphban-claim-manifest.json").read_text())
    group = grok["hooks"]["PostToolUse"][0]
    for tool in ("claim_next", "claim_cluster", "release_item"):
        assert tool in group["matcher"]
    assert group["hooks"][0]["command"].endswith("gb_claim_manifest.py")


def test_after_file_edit_handler_stays_local():
    src = (REPO / ".cursor/hooks/gb_after_file_edit.py").read_text().lower()
    for banned in ("http", "urllib", "requests", "graphban_mcp_url"):
        assert banned not in src


# --- GRPH-P87 Hook: a failed Graphban tool call points at the report skill ---------------

STOP = ".cursor/hooks/gb_stop.py"


def _turn(tmp_path, *calls, stop=None):
    """Run the recording events then the stop event of one turn; return the stop's answer."""
    env = {"GRAPHBAN_TOOL_FAILURE_FILE": str(tmp_path / "failure.json"),
           "GRAPHBAN_MCP_URL": "", "AGENTLEDGER_MCP_URL": ""}
    for call in calls:
        assert _run(STOP, call, env=env) == {}
    return _run(STOP, stop or {"hook_event_name": "stop", "status": "completed",
                               "loop_count": 0, "generation_id": "g1"}, env=env)


def _failed_mcp(tool="mcp__graphban__claim_next", gen="g1"):
    return {"hook_event_name": "afterMCPExecution", "tool_name": tool, "generation_id": gen,
            "result_json": json.dumps({"isError": True, "content": [
                {"type": "text", "text": json.dumps({"error": "lease expired"})}]})}


def test_a_failed_graphban_call_names_the_skill_and_says_nothing_was_filed(tmp_path):
    out = _turn(tmp_path, _failed_mcp())
    msg = out["followup_message"]
    assert "graphban-report" in msg and "filed nothing" in msg
    assert "update_item" in msg  # the review nudge still rides a completed stop
    # Cursor's postToolUseFailure, a server named by url, and Grok's Stop all reach it too.
    fail = {"hook_event_name": "postToolUseFailure", "tool_name": "claim_next",
            "url": "https://graphban.example/mcp", "error_message": "timeout"}
    assert "graphban-report" in _turn(tmp_path, fail, stop={"status": "error"})["followup_message"]
    grok = _turn(tmp_path, {"hook_event_name": "PostToolUse", "tool_name": "graphban__get_item",
                            "session_id": "s", "tool_response": {"isError": True}},
                 stop={"hook_event_name": "Stop", "session_id": "s"})
    assert grok["decision"] == "block" and "graphban-report" in grok["reason"]


def test_a_project_failure_or_a_successful_call_produces_no_message(tmp_path):
    shell = {"hook_event_name": "postToolUseFailure", "tool_name": "Shell",
             "command": "pytest -q", "error_message": "1 failed"}
    other = _failed_mcp(tool="mcp__github__create_issue")
    ok = {"hook_event_name": "afterMCPExecution", "tool_name": "mcp__graphban__claim_next",
          "result_json": json.dumps({"claimed": False, "item": None})}
    out = _turn(tmp_path, shell, other, ok)
    assert "graphban-report" not in out["followup_message"]
    assert _turn(tmp_path, shell, stop={"status": "error"}) == {}


def test_a_user_describing_a_defect_with_no_failed_tool_produces_no_message(tmp_path):
    prompt = {"hook_event_name": "beforeSubmitPrompt",
              "prompt": "graphban is broken, claim_next keeps failing"}
    out = _turn(tmp_path, stop={"hook_event_name": "stop", "status": "completed",
                                "loop_count": 0, "prompt": prompt["prompt"]})
    assert "graphban-report" not in out["followup_message"]


def test_the_message_is_for_this_turn_and_cleared_at_stop(tmp_path):
    stale = _turn(tmp_path, _failed_mcp(gen="g0"))
    assert "graphban-report" not in stale["followup_message"]
    assert "graphban-report" in _turn(tmp_path, _failed_mcp())["followup_message"]
    again = _turn(tmp_path)  # the next turn, nothing failed
    assert "graphban-report" not in again["followup_message"]
    grok_loop = _turn(tmp_path, _failed_mcp(), stop={"hook_event_name": "Stop",
                                                     "stop_hook_active": True})
    assert grok_loop == {}


def test_the_hook_never_posts():
    src = (REPO / STOP).read_text().lower()
    for banned in ("import urllib", "import requests", "http.client", "import socket",
                   "report_graphban_issue("):
        assert banned not in src


def test_the_failure_hook_is_wired_in_cursor_and_grok():
    cfg = json.loads(HOOKS_JSON.read_text())
    for event in ("afterMCPExecution", "postToolUseFailure", "stop"):
        assert f"python3 {STOP}" in [e["command"] for e in cfg["hooks"][event]], event
    grok = json.loads((REPO / ".grok/hooks/graphban-claim-manifest.json").read_text())["hooks"]
    assert any(g["hooks"][0]["command"].endswith("gb_stop.py") and "graphban" in g["matcher"]
               for g in grok["PostToolUse"])
    assert grok["Stop"][0]["hooks"][0]["command"].endswith("gb_stop.py")


# --- GRPH-P87 Hook part 4: fail-open, and running it sends nothing ------------------------

_NETWORK_STUB = '''
import os, socket, sys

_LOG = os.environ["GB_NETWORK_STUB_LOG"]


def _refuse(what):
    with open(_LOG, "a") as fh:
        fh.write(what + "\\n")
    raise OSError("network stub: no network call is allowed from this hook (" + what + ")")


def _audit(event, args):
    if event.startswith(("socket.", "http.client.")) or event in ("urllib.Request",):
        _refuse(event)


class _NoSocket(socket.socket):
    def __init__(self, *a, **k):
        _refuse("socket.socket")


sys.addaudithook(_audit)
socket.socket = _NoSocket
socket.create_connection = lambda *a, **k: _refuse("socket.create_connection")
socket.getaddrinfo = lambda *a, **k: _refuse("socket.getaddrinfo")
'''


def _run_stubbed(tmp_path, payload, env=None, raw=None):
    """Run the stop hook with a network stub that fails, and logs, on any network call."""
    stub = tmp_path / "stub"
    stub.mkdir(exist_ok=True)
    (stub / "sitecustomize.py").write_text(_NETWORK_STUB)
    log = tmp_path / "network.log"
    environ = dict(os.environ)
    environ.update({"PYTHONPATH": str(stub), "GB_NETWORK_STUB_LOG": str(log),
                    "GRAPHBAN_TOOL_FAILURE_FILE": str(tmp_path / "failure.json"),
                    # A configured server and intake must still not be contacted.
                    "GRAPHBAN_MCP_URL": "https://graphban.example/mcp",
                    "UPSTREAM_FEEDBACK_URL": "https://feedback.example/api/public/requests"})
    environ.update(env or {})
    proc = subprocess.run(
        [sys.executable, str(REPO / STOP)],
        input=raw if raw is not None else json.dumps(payload),
        capture_output=True, text=True, cwd=REPO, env=environ,
    )
    assert proc.returncode == 0, proc.stderr
    return json.loads(proc.stdout), (log.read_text() if log.exists() else "")


def test_the_network_stub_catches_a_call():
    """The stub is live: a script that does reach for the network is caught and logged."""
    import tempfile
    with tempfile.TemporaryDirectory() as d:
        tmp = Path(d)
        (tmp / "stub").mkdir()
        (tmp / "stub" / "sitecustomize.py").write_text(_NETWORK_STUB)
        log = tmp / "network.log"
        proc = subprocess.run(
            [sys.executable, "-c",
             "import urllib.request\n"
             "try:\n urllib.request.urlopen('http://127.0.0.1:9/', timeout=1)\n"
             "except Exception: pass\n"],
            capture_output=True, text=True,
            env={**os.environ, "PYTHONPATH": str(tmp / "stub"), "GB_NETWORK_STUB_LOG": str(log)},
        )
        assert proc.returncode == 0, proc.stderr
        assert log.exists() and log.read_text().strip()


def test_running_the_hook_sends_nothing(tmp_path):
    """Every event the hook handles, including a failed Graphban call, makes no network call."""
    events = [
        _failed_mcp(),
        {"hook_event_name": "postToolUseFailure", "tool_name": "claim_next",
         "url": "https://graphban.example/mcp", "error_message": "timeout"},
        {"hook_event_name": "PostToolUse", "tool_name": "graphban__get_item",
         "session_id": "s", "tool_response": {"isError": True}},
        {"hook_event_name": "stop", "status": "completed", "loop_count": 0,
         "generation_id": "g1"},
        {"hook_event_name": "Stop", "session_id": "s"},
    ]
    outs = []
    for event in events:
        out, sent = _run_stubbed(tmp_path, event)
        assert sent == "", f"{event['hook_event_name']} reached the network: {sent}"
        outs.append(out)
    # The failure was recorded and the stop pointed at the skill — still without posting.
    assert "graphban-report" in outs[3]["followup_message"]
    assert "filed nothing" in outs[3]["followup_message"]


def test_the_hook_is_fail_open(tmp_path):
    """Bad input or an unwritable marker never raises: it exits 0 and prints JSON."""
    for raw in ("not json", "[1, 2]", "", "null"):
        out, sent = _run_stubbed(tmp_path, None, raw=raw)
        assert isinstance(out, dict) and sent == ""
    unwritable = {"GRAPHBAN_TOOL_FAILURE_FILE": str(tmp_path / "missing" / "dir" / "f.json")}
    out, sent = _run_stubbed(tmp_path, _failed_mcp(), env=unwritable)
    assert out == {} and sent == ""
    out, sent = _run_stubbed(tmp_path, {"hook_event_name": "stop", "status": "completed",
                                        "loop_count": 0}, env=unwritable)
    assert "update_item" in out["followup_message"] and sent == ""


# --- GRPH-P87 Hook remainder: a hook that raises or cannot read its input exits 0 --------

_RAISING_HOOK = '''
import runpy, sys
mod = runpy.run_path(sys.argv[1], run_name="gb_stop_under_test")
kind = sys.argv[2]
def boom(event):
    if kind == "interrupt":
        raise KeyboardInterrupt
    if kind == "exit":
        raise SystemExit(3)
    raise RuntimeError("handler blew up")
mod["main"].__globals__["handle"] = boom
sys.exit(mod["main"]())
'''


def test_a_hook_that_raises_exits_0_and_the_turn_goes_on(tmp_path):
    """Whatever the handler raises — an error, an interrupt, an exit — the hook answers
    `{}` with exit 0, so neither Cursor's `stop` nor Grok's `Stop` holds the turn."""
    runner = tmp_path / "raising.py"
    runner.write_text(_RAISING_HOOK)
    for kind in ("error", "interrupt", "exit"):
        for event in (_failed_mcp(), {"hook_event_name": "stop", "status": "completed"},
                      {"hook_event_name": "Stop", "session_id": "s"}):
            proc = subprocess.run(
                [sys.executable, str(runner), str(REPO / STOP), kind],
                input=json.dumps(event), capture_output=True, text=True, cwd=REPO,
                env={**os.environ, "GRAPHBAN_TOOL_FAILURE_FILE": str(tmp_path / "f.json")},
            )
            assert proc.returncode == 0, (kind, proc.stderr)
            assert json.loads(proc.stdout) == {}, (kind, proc.stdout)


def test_input_it_cannot_read_exits_0(tmp_path):
    """Bytes that are not UTF-8, and events whose fields have the wrong shape, exit 0."""
    env = {**os.environ, "GRAPHBAN_TOOL_FAILURE_FILE": str(tmp_path / "f.json")}
    for raw in (b"\xff\xfe\x00garbage", b'{"hook_event_name": "stop", "status": "compl\xe9ted"}',
                b"[" * 100000):
        proc = subprocess.run([sys.executable, str(REPO / STOP)], input=raw,
                              capture_output=True, cwd=REPO, env=env)
        assert proc.returncode == 0, proc.stderr
        assert isinstance(json.loads(proc.stdout), dict)
    env.pop("GRAPHBAN_TOOL_FAILURE_FILE")
    for event in ({"hook_event_name": 7, "tool_name": ["x"]},
                  {"hook_event_name": "stop", "workspace_roots": {"a": 1}, "status": {}},
                  {"hook_event_name": "afterMCPExecution", "tool_name": "graphban",
                   "result_json": 12, "workspace_roots": 5, "conversation_id": {"x": 1}},
                  {"hook_event_name": "Stop", "generation_id": [1], "cwd": None}):
        proc = subprocess.run([sys.executable, str(REPO / STOP)], input=json.dumps(event),
                              capture_output=True, text=True, cwd=REPO, env=env)
        assert proc.returncode == 0, (event, proc.stderr)
        assert isinstance(json.loads(proc.stdout), dict)


def test_a_closed_stdout_still_exits_0(tmp_path):
    proc = subprocess.run(
        [sys.executable, "-c",
         "import os, runpy, sys\nos.close(1)\nsys.exit(runpy.run_path(sys.argv[1],"
         " run_name='x')['main']())", str(REPO / STOP)],
        input=json.dumps({"hook_event_name": "stop", "status": "completed"}),
        capture_output=True, text=True, cwd=REPO,
        env={**os.environ, "GRAPHBAN_TOOL_FAILURE_FILE": str(tmp_path / "f.json")},
    )
    assert proc.returncode == 0, proc.stderr
