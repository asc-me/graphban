"""`gbfleet until --on prd-approved` (GRPH-P115 D1): one drain per approved, opted-in PRD."""
from __future__ import annotations

import os
from pathlib import Path

import pytest
import subprocess
import sys

from gbfleet import watcher


class FakeView:
    def __init__(self, *prds: dict) -> None:
        self._prds = list(prds)

    def prds(self) -> list[dict]:
        return self._prds


def _prd(pid="GRPH-P1", status="approved", opt=True, tasks=3) -> dict:
    return {"id": pid, "status": status, "watcher_opt_in": opt, "task_count": tasks}


def _run(view, tmp_path, started, logs):
    def start(prd):
        started.append(prd)
        (tmp_path / f"{prd}.pid").write_text(str(os.getpid()))  # a live pid
    return watcher.cycle(view, directory=tmp_path, start=start, log=logs.append)


def test_one_cycle_starts_one_drain_and_a_second_starts_none(tmp_path):
    started, logs = [], []
    view = FakeView(_prd())
    assert _run(view, tmp_path, started, logs) == ["GRPH-P1"]
    assert _run(view, tmp_path, started, logs) == []
    assert started == ["GRPH-P1"]
    assert any("already running" in line for line in logs)


def test_dead_drain_is_started_again(tmp_path):
    (tmp_path / "GRPH-P1.pid").write_text("999999999")
    started: list[str] = []
    assert _run(FakeView(_prd()), tmp_path, started, []) == ["GRPH-P1"]


def test_not_opted_in_not_approved_or_no_tasks_start_nothing_and_say_why(tmp_path):
    started, logs = [], []
    view = FakeView(_prd("A", opt=False), _prd("B", status="draft"), _prd("C", tasks=0))
    assert _run(view, tmp_path, started, logs) == []
    assert started == []
    text = "\n".join(logs)
    assert "A skipped: not opted in" in text
    assert "B skipped: status is 'draft'" in text
    assert "C skipped: no tasks filed" in text


def test_child_argv_swaps_on_for_prd():
    argv = ["--repo", "/r", "--on", "prd-approved", "--server", "http://s", "--adapter", "claude"]
    assert watcher.child_argv(argv, "GRPH-P1") == [
        "--repo", "/r", "--server", "http://s", "--adapter", "claude", "--prd", "GRPH-P1",
        "--wave", "watch-prd-approved-GRPH-P1"]
    assert watcher.child_argv(["--on=prd-approved", "--repo", "/r", "--wave=mine"], "P") == [
        "--repo", "/r", "--prd", "P", "--wave", "watch-prd-approved-P"]


def test_spawn_drain_records_a_live_pid(tmp_path, monkeypatch):
    seen = {}

    class P:
        pid = os.getpid()

    monkeypatch.setattr(watcher, "Popen", lambda cmd, **kw: seen.update(cmd=cmd) or P())
    watcher.spawn_drain(["--on", "prd-approved", "--repo", "/r"], tmp_path, "GRPH-P1")
    assert seen["cmd"][1:] == ["until", "--repo", "/r", "--prd", "GRPH-P1",
                               "--wave", "watch-prd-approved-GRPH-P1"]
    assert watcher.drain_running(tmp_path, "GRPH-P1")


def test_a_spawned_drain_does_not_inherit_the_watchers_service_name(tmp_path, monkeypatch):
    """GRPH-2336: a drain started by a watcher running as a `gbfleet service` must not read the
    watcher's service name as its own, or quieting its PRD would boot the watcher out."""
    # The stub is a Python script run through this interpreter, not a `#!/bin/sh` file: Windows
    # cannot exec a shebang script. The real `spawn_drain` still builds the command and the env;
    # only the executable at cmd[0] is swapped for the interpreter running the stub.
    stub = tmp_path / "gbfleet-stub.py"
    dump = tmp_path / "env.txt"
    stub.write_text(
        "import os, sys\n"
        "open(sys.argv[1], 'w').write('\\n'.join(os.environ))\n")
    monkeypatch.setattr(watcher.sys, "argv", [str(stub)])
    real_popen = watcher.Popen
    commands = []

    def popen(cmd, **kw):
        commands.append(cmd)
        return real_popen([sys.executable, cmd[0], str(dump)], **kw)

    monkeypatch.setattr(watcher, "Popen", popen)
    monkeypatch.setenv("GBFLEET_SERVICE_NAME", "gbfleet-watch-prd")
    monkeypatch.setenv("GBFLEET_SERVICE_EVERY", "300")
    monkeypatch.setenv("GBFLEET_KEPT", "yes")
    proc = watcher.spawn_drain(["--on", "prd-approved", "--repo", "/r"], tmp_path / "d", "P")
    assert proc.wait(timeout=10) == 0
    assert commands[0][0] == str(stub) and commands[0][1] == "until"
    names = set(dump.read_text().splitlines())
    assert "GBFLEET_SERVICE_NAME" not in names
    assert "GBFLEET_SERVICE_EVERY" not in names
    assert "GBFLEET_KEPT" in names


def test_every_watcher_child_runs_without_the_service_env(tmp_path, monkeypatch):
    """The answer, unstick and reviewer children go through the same environment."""
    envs = []

    class P:
        pid = os.getpid()

    monkeypatch.setenv("GBFLEET_SERVICE_NAME", "gbfleet-watch")
    monkeypatch.setattr(watcher, "Popen", lambda cmd, **kw: envs.append(kw["env"]) or P())
    watcher.spawn_answer([], tmp_path, "W-1", ["claude"])
    watcher.spawn_unstick([], tmp_path, "drain", "reason", "CODE", command=["claude"])
    watcher.spawn_reviewer([], tmp_path, "GRPH-1", "CODE")
    assert len(envs) == 3
    assert all("GBFLEET_SERVICE_NAME" not in env for env in envs)


# ---- one `until` per clone (lock.py holds the repository) --------------------------------------

def test_two_eligible_prds_start_one_drain_per_clone(tmp_path):
    started, logs = [], []
    view = FakeView(_prd("A"), _prd("B"))
    assert _run(view, tmp_path, started, logs) == ["A"]
    assert started == ["A"]
    assert any("B waiting: one until per clone" in line for line in logs)
    # Next cycle: A's drain is live, so B still waits rather than being refused by the lock.
    started.clear()
    assert watcher.cycle(view, directory=tmp_path, start=started.append, log=logs.append,
                         busy=lambda: watcher.clone_busy(tmp_path, tmp_path)) == []


def test_a_clone_held_by_another_supervisor_starts_nothing_and_says_so(tmp_path, git_repo):
    from gbfleet.lock import hold

    started, logs = [], []
    with hold(git_repo):
        reason = watcher.clone_busy(git_repo, tmp_path)
        assert reason and "another supervisor holds this clone" in reason
        got = watcher.cycle(FakeView(_prd()), directory=tmp_path, start=started.append,
                            log=logs.append, busy=lambda: watcher.clone_busy(git_repo, tmp_path))
    assert got == [] and started == []
    assert any("GRPH-P1 waiting: one until per clone" in line for line in logs)
    assert watcher.clone_busy(git_repo, tmp_path) is None


# ---- the watcher outlives its drains (systemd KillMode=control-group) --------------------------

class FakeProc:
    pid = 999999999
    def __init__(self, polls_alive: int) -> None:
        self.left = polls_alive

    def poll(self):
        if self.left > 0:
            self.left -= 1
            return None
        return 0


def test_watch_does_not_return_while_a_started_drain_runs(tmp_path):
    """Returning would end the service's main process and systemd would kill the drain with
    the cgroup. The watcher keeps cycling every `every` seconds until its drain exits."""
    proc = FakeProc(polls_alive=3)
    sleeps: list[float] = []
    starts: list[str] = []

    def start(prd):
        starts.append(prd)
        (tmp_path / f"{prd}.pid").write_text(str(os.getpid()))  # live: later cycles skip it
        return proc

    sleep = sleeps.append

    watcher.watch(FakeView(_prd()), directory=tmp_path, start=start, every=7,
                  log=lambda _l: None, sleep=sleep)
    assert sleeps == [7, 7, 7]
    assert proc.left == 0
    assert starts == ["GRPH-P1"]


def test_watch_returns_at_once_when_it_started_nothing(tmp_path):
    sleeps: list[float] = []
    watcher.watch(FakeView(_prd(opt=False)), directory=tmp_path, start=lambda p: FakeProc(5),
                  every=7, log=lambda _l: None, sleep=sleeps.append)
    assert sleeps == []


def test_a_zombie_drain_is_not_running(tmp_path):
    proc = subprocess.Popen(["true"])
    import time
    deadline = time.time() + 5
    from gbfleet.hostos import pid_is_zombie
    while not pid_is_zombie(proc.pid) and time.time() < deadline:
        time.sleep(0.02)
    (tmp_path / "Z.pid").write_text(str(proc.pid))
    assert not watcher.drain_running(tmp_path, "Z")
    proc.wait()


# ---- against the server's real reply shapes, through `main` ------------------------------------

#: Shorter than any service interval, standing in for `gbfleet.lock`'s reclaim loop polling
#: while a byte-range lock's release trails process teardown on Windows (GRPH-2000).
#: `time.sleep` is patched process-wide, so such polls land in the same record as the
#: watcher's wait (GRPH-2382). Sub-second like the real 0.05s poll, but a value NO module
#: sleeps at: `gbfleet.client._wait_bounded` also polls at 0.05s, and under contention its
#: first look misses, the patched sleep returns at once, and it spins thousands of 0.05s
#: entries into the record (GRPH-2475). Counting this value counts only the simulated polls.
LOCK_POLL = 0.0473


def watcher_waits(sleeps: list[float]) -> list[float]:
    """The watcher's own interval waits among every `time.sleep` the run made: a service
    interval is whole seconds, so a sub-second sleep is some other module polling."""
    return [s for s in sleeps if s >= 1]


@pytest.mark.parametrize("lock_polls", [0, 3])
def test_main_reads_real_reply_shapes_and_starts_until_prd(tmp_path, git_repo, monkeypatch,
                                                           lock_polls):
    import json

    import httpx

    from gbfleet import cli

    def reply(payload):
        return {"content": [{"type": "text", "text": json.dumps(payload)}],
                "structuredContent": payload}

    calls: list[tuple[str, dict]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/api/fleet/watcher-attempts":
            # The cap reads only THIS watcher's children (GRPH-2288).
            assert request.url.params["wave_prefix"] == "watch-prd-approved-"
            return httpx.Response(200, json={"attempts": []})
        body = json.loads(request.content)
        if body["method"] != "tools/call":
            return httpx.Response(200, json={"jsonrpc": "2.0", "id": body.get("id"), "result": {}})
        name, args = body["params"]["name"], body["params"]["arguments"]
        calls.append((name, args))
        if name == "search_items":
            rows = {"next": [{"id": "GRPH-1", "prd_id": "GRPH-P7", "status": "next"},
                             {"id": "GRPH-2", "prd_id": None, "status": "next"}],
                    "backlog": [{"id": "GRPH-3", "prd_id": "GRPH-P8", "status": "backlog"}]}
            page = rows.get(args["status"], [])
            payload = {"results": page, "total": len(page), "limit": args["limit"],
                       "offset": 0, "has_more": False}
        elif name == "get_prd":
            payload = {"id": args["prd_id"], "status": "approved",
                       "watcher_opt_in": args["prd_id"] == "GRPH-P7", "body": ""}
        else:
            raise AssertionError(name)
        return httpx.Response(200, json={"jsonrpc": "2.0", "id": body["id"],
                                         "result": reply(payload)})

    real = cli.Graphban
    monkeypatch.setattr(cli, "Graphban", lambda **kw: real(
        **kw, transport=httpx.MockTransport(handler)))
    monkeypatch.setattr(watcher, "state_dir", lambda name: tmp_path / name)
    monkeypatch.setenv(cli.API_KEY_ENV, "gbk_test")
    monkeypatch.setenv("GBFLEET_SERVICE_EVERY", "11")
    spawned: list[list[str]] = []
    sleeps: list[float] = []

    def fake_popen(cmd, **kw):
        spawned.append(cmd)
        for _ in range(lock_polls):  # a lock reclaim polling before the drain starts
            watcher.time.sleep(LOCK_POLL)
        proc = FakeProc(polls_alive=1)
        proc.pid = os.getpid()  # live, so the second cycle sees the drain running
        return proc

    monkeypatch.setattr(watcher, "Popen", fake_popen)
    monkeypatch.setattr(watcher.time, "sleep", sleeps.append)

    code = cli.main(["until", "--on", "prd-approved", "--cap", "1000", "--repo", str(git_repo),
                     "--server", "http://graphban.invalid", "--project", "agentledger",
                     "--adapter", "claude"])
    assert code == 0
    assert [c[2:] for c in spawned] == [["--repo", str(git_repo), "--server",
                                         "http://graphban.invalid", "--project", "agentledger",
                                         "--adapter", "claude",
                                         "--prd", "GRPH-P7",
                                         "--wave", "watch-prd-approved-GRPH-P7"]]
    assert spawned[0][1] == "until"
    # Held the process while the drain ran, at the service's interval — however many short
    # polls other modules made through the same patched `time.sleep` (GRPH-2382).
    assert watcher_waits(sleeps) == [11]
    # The simulated polls reached the same record — the filter above is what kept them out.
    assert sleeps.count(LOCK_POLL) == lock_polls
    assert {n for n, _ in calls} == {"search_items", "get_prd"}
    assert all(a.get("project_id") == "agentledger" for _, a in calls)
    assert sorted(a["prd_id"] for n, a in calls if n == "get_prd") == ["GRPH-P7", "GRPH-P7", "GRPH-P8", "GRPH-P8"]  # two cycles


# ---- --on wait-decision ------------------------------------------------------------------------

class FakeWaits:
    def __init__(self, *ids: str) -> None:
        self.ids = list(ids)

    def waits(self) -> list[str]:
        return self.ids


def test_wait_decision_one_open_wait_spawns_one_answer_child(tmp_path):
    started, logs = [], []

    def start(w):
        started.append(w)
        (tmp_path / f"{w}.pid").write_text(str(os.getpid()))

    view = FakeWaits("GRPH-9")
    assert watcher.cycle_waits(view, directory=tmp_path, start=start, log=logs.append) == ["GRPH-9"]
    assert watcher.cycle_waits(view, directory=tmp_path, start=start, log=logs.append) == []
    assert started == ["GRPH-9"]


def test_wait_left_open_is_not_retried_and_never_closed(tmp_path):
    (tmp_path / "GRPH-9.pid").write_text("999999999")  # the child ran and exited
    started, logs = [], []
    assert watcher.cycle_waits(FakeWaits("GRPH-9"), directory=tmp_path, start=started.append,
                               log=logs.append) == []
    assert started == [] and any("left it open" in line for line in logs)
    # once the wait is gone the marker goes with it
    watcher.cycle_waits(FakeWaits(), directory=tmp_path, start=started.append, log=logs.append)
    assert not (tmp_path / "GRPH-9.pid").exists()


def test_answer_argv_default_and_template():
    got = watcher.answer_argv([], "GRPH-9")
    assert got[:2] == ["claude", "-p"] and "GRPH-9" in got[2]
    assert watcher.answer_argv(["x", "{wait}"], "GRPH-9") == ["x", "GRPH-9"]


def test_server_view_waits_finds_open_waits_in_every_non_done_status():
    # A wait is filed `backlog` by default (create_item question=...), and the server treats any
    # unanswered, not-done `wait:decision` as open. Reading only `blocked` missed it (bounce).
    rows = {
        "backlog": [{"id": "GRPH-7", "decision": {"question": "q?"}}],
        "blocked": [{"id": "GRPH-9"}],
        "next": [{"id": "GRPH-8", "decision": {"question": "q?", "answer": "yes"}}],
    }
    seen = []

    class C:
        def call(self, tool, **kw):
            assert tool == "search_items" and kw["tags"] == ["wait:decision"]
            seen.append(kw["status"])
            return {"results": rows.get(kw["status"], [])}

    assert watcher.ServerView(C()).waits() == ["GRPH-7", "GRPH-9"]
    assert "done" not in seen and {"backlog", "next", "in_progress", "review", "blocked"} <= set(seen)


# ---- the default answer command is resolved through the adapter layer (bounce) ------------------

def test_adapter_with_a_model_and_no_template_gives_a_launchable_argv(tmp_path):
    from conftest import make_stub_binary

    stub = make_stub_binary(tmp_path / "claude", prints="2.1.233 (Claude Code)")
    command = watcher.answer_command("claude:sonnet", binary=str(stub))
    got = watcher.answer_argv([], "GRPH-9", command)
    assert got[0] == str(stub) and os.path.exists(got[0])  # not "claude:sonnet"
    assert got[1:3] == ["--model", "sonnet"]
    # GRPH-2309: the result record is where the child's tokens are read from at reap.
    assert got[3:5] == ["--output-format", "json"]
    assert got[5] == "-p" and "GRPH-9" in got[6]


def test_an_adapter_with_no_known_prompt_shape_refuses_without_a_template():
    import pytest

    from gbfleet.adapters import AdapterError

    for name in ("grok", "agy", "gbagent", "grok:grok-4"):
        with pytest.raises(AdapterError, match="after `--`"):
            watcher.answer_command(name)


def test_a_start_that_raises_oserror_is_logged_not_a_crash(tmp_path):
    logs = []

    def start(w):
        raise FileNotFoundError(2, "No such file or directory", "claude:sonnet")

    assert watcher.cycle_waits(FakeWaits("GRPH-9"), directory=tmp_path, start=start,
                               log=logs.append) == []
    assert any("could not start" in line for line in logs)
    assert not (tmp_path / "GRPH-9.pid").exists()  # tried again next cycle


def test_main_wait_decision_mints_one_seat_and_posts_the_childs_attempt(
        tmp_path, git_repo, monkeypatch):
    """GRPH-2309. One cycle against a fake server: one seat minted on this watcher's tag, one
    answer child started on it (the code in a 0600 file, never argv), and once the child exits
    its attempt is posted to that seat with the tokens its stdout reported."""
    import json
    import stat

    import httpx

    from gbfleet import cli

    fixture = Path(__file__).parent / "fixtures" / "claude_result.json"
    calls: list[tuple[str, dict]] = []
    attempts: list[dict] = []

    def reply(rid, payload):
        return httpx.Response(200, json={"jsonrpc": "2.0", "id": rid, "result": {
            "content": [{"type": "text", "text": json.dumps(payload)}],
            "structuredContent": payload}})

    def handler(request: httpx.Request) -> httpx.Response:
        if request.method == "GET":
            if request.url.path == "/api/fleet/watcher-attempts":
                calls.append(("watcher-attempts", dict(request.url.params)))
                return httpx.Response(200, json={"attempts": []})
            return httpx.Response(200, json={})
        body = json.loads(request.content)
        if request.url.path == "/api/fleet/attempts":
            attempts.append(body)
            return httpx.Response(202, json={"id": "at_1"})
        if "method" not in body:
            return httpx.Response(200, json={})
        if body["method"] != "tools/call":
            return httpx.Response(200, json={"jsonrpc": "2.0", "id": body.get("id"), "result": {}})
        name, args = body["params"]["name"], body["params"]["arguments"]
        calls.append((name, args))
        if name == "search_items":
            rows = [{"id": "GRPH-9", "decision": {"question": "q?"}}] \
                if args["status"] == "backlog" else []
            return reply(body["id"], {"results": rows})
        if name == "register_agent":
            return reply(body["id"], {"agent_id": "GRPH-A9", "active_role": "planner",
                                      "tools_off_limits": []})
        if name == "mint_enrolment":
            return reply(body["id"], {"enrolment_code": "WORKER-ANS001", "seat_id": "seat-9",
                                      "role": "worker", "review_only": True})
        raise AssertionError(name)

    real = cli.Graphban
    monkeypatch.setattr(cli, "Graphban", lambda **kw: real(
        **kw, transport=httpx.MockTransport(handler)))
    monkeypatch.setattr(watcher, "state_dir", lambda name: tmp_path / name)
    monkeypatch.setattr(watcher, "answer_command",
                        lambda adapter, binary=None, event="": ["claude", "--output-format",
                                                               "json"])
    monkeypatch.setenv(cli.API_KEY_ENV, "gbk_test")
    monkeypatch.setenv("GBFLEET_SERVICE_EVERY", "7")
    spawned, procs = [], []

    class Proc:
        def __init__(self):
            self.left, self.pid = 1, os.getpid()

        def poll(self):
            if self.left:
                self.left -= 1
                return None
            return 0

    def fake_popen(cmd, **kw):
        spawned.append(cmd)
        kw["stdout"].write(fixture.read_bytes())
        procs.append(Proc())
        return procs[-1]

    monkeypatch.setattr(watcher, "Popen", fake_popen)
    monkeypatch.setattr(watcher, "_alive", lambda pid: any(p.left for p in procs))
    monkeypatch.setattr(watcher.time, "sleep", lambda s: None)

    code = cli.main(["until", "--on", "wait-decision", "--cap", "1000000",
                     "--repo", str(git_repo), "--server", "http://graphban.invalid",
                     "--project", "agentledger", "--adapter", "claude:sonnet"])
    assert code == 0
    mints = [a for n, a in calls if n == "mint_enrolment"]
    assert len(mints) == 1 and mints[0]["wave"] == "watch-wait-decision-GRPH-9"
    assert mints[0]["agent_id"] == "GRPH-A9" and mints[0]["review_only"] is True
    assert len(spawned) == 1
    seat = tmp_path / "wait-decision" / "GRPH-9.seat"
    assert seat.read_text().strip() == "WORKER-ANS001" and str(seat) in spawned[0][-1]
    assert "WORKER-ANS001" not in " ".join(spawned[0])
    if os.name != "nt":
        assert stat.S_IMODE(seat.stat().st_mode) == 0o600
    reads = [a for n, a in calls if n == "watcher-attempts"]
    assert reads and all(a["wave_prefix"] == "watch-wait-decision-" for a in reads)
    record = json.loads(fixture.read_text())
    assert len(attempts) == 1 and attempts[0]["enrolment_id"] == "seat-9"
    assert attempts[0]["tokens_out"] == record["usage"]["output_tokens"]
    assert attempts[0]["tokens_in"] > 0 and attempts[0]["adapter"] == "claude:sonnet"
    assert not list((tmp_path / "wait-decision").glob("*.attempt"))


# ---- a refused start is never silent (GRPH-P115 D2) ---------------------------------------------

def test_refused_prd_posts_one_notice_and_is_tried_again_next_cycle(tmp_path):
    notices, started, logs = [], [], []
    refused = {"id": "GRPH-P9", "refused": "get_prd: forbidden: key revoked"}
    for _ in range(2):
        got = watcher.cycle(FakeView(refused, _prd("GRPH-P1")), directory=tmp_path,
                            start=started.append, log=logs.append,
                            notify=lambda p, why: notices.append((p, why)))
        assert got == ["GRPH-P1"] or got == []
    assert notices == [("GRPH-P9", "get_prd: forbidden: key revoked")] * 2  # asked again each cycle
    assert any("GRPH-P9 refused by the server: get_prd: forbidden" in l for l in logs)
    assert "GRPH-P9" not in started


def test_notice_that_cannot_post_does_not_stop_the_cycle(tmp_path):
    def boom(p, why):
        raise RuntimeError("down")
    logs, started = [], []
    watcher.cycle(FakeView({"id": "X", "refused": "no"}, _prd()), directory=tmp_path,
                  start=started.append, log=logs.append, notify=boom)
    assert started == ["GRPH-P1"] and any("notice not posted" in l for l in logs)


def test_server_view_reports_a_prd_outside_the_project_as_refused():
    from gbfleet.client import ToolFailed

    class C:
        def call(self, tool, **kw):
            if tool == "search_items":
                return {"results": [{"id": "I", "prd_id": "GRPH-P9"}] if kw["status"] == "next" else []}
            raise ToolFailed("get_prd", "not_found", "no such PRD in this project")

    rows = watcher.ServerView(C()).prds()
    assert rows == [{"id": "GRPH-P9", "refused": "get_prd: not_found: no such PRD in this project"}]


def test_a_refused_listing_is_a_refusal_not_an_exit(tmp_path):
    """A revoked key fails `search_items` before any PRD is named (GRPH-2290 bounce)."""
    from gbfleet.client import ProtocolError

    class Revoked:
        def prds(self):
            raise ProtocolError("http://s/api/mcp: HTTP 401: invalid api key")

    notices, logs = [], []
    assert watcher.cycle(Revoked(), directory=tmp_path, start=lambda p: pytest.fail("no start"),
                         log=logs.append, notify=lambda p, why: notices.append((p, why))) == []
    assert notices == [(watcher.ALL_PRDS, "http://s/api/mcp: HTTP 401: invalid api key")]
    assert any("the PRD listing refused by the server: " in line for line in logs)


# ---- the real wiring, through `main` and the server's reply shapes (GRPH-2290) ----------------

def _mcp_reply(body, payload=None, error=None):
    import json

    import httpx

    if error is not None:
        result = {"isError": True, "content": [{"type": "text", "text": error[1]}],
                  "structuredContent": {"error": {"code": error[0], "message": error[1]}}}
    else:
        result = {"content": [{"type": "text", "text": json.dumps(payload)}],
                  "structuredContent": payload}
    return httpx.Response(200, json={"jsonrpc": "2.0", "id": body["id"], "result": result})


def _wire(monkeypatch, tmp_path, handler):
    import httpx

    from gbfleet import cli

    real = cli.Graphban
    monkeypatch.setattr(cli, "Graphban", lambda **kw: real(
        **kw, transport=httpx.MockTransport(handler)))
    monkeypatch.setattr(watcher, "state_dir", lambda name: tmp_path / name)
    monkeypatch.setenv(cli.API_KEY_ENV, "gbk_test")
    monkeypatch.setenv("GBFLEET_SERVICE_EVERY", "11")
    return cli


def test_main_posts_a_landing_notice_for_a_refused_prd_and_asks_again_next_cycle(
        tmp_path, git_repo, monkeypatch):
    """GRPH-P9 is outside the key's project: `get_prd` refuses it. The watcher posts one
    watcher-scoped `refused` notice to its own project per cycle (the server keeps one live
    row), starts the PRD it can read, and on its next cycle asks for GRPH-P9 again."""
    import json

    import httpx

    calls: list[tuple[str, dict]] = []
    notices: list[dict] = []

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/api/fleet/watcher-attempts":
            return httpx.Response(200, json={"attempts": []})
        if request.url.path == "/api/fleet/drain-notices/latest":
            return httpx.Response(200, json={"condition": None, "started_since": False})
        if request.url.path == "/api/fleet/drain-notices":
            notices.append(json.loads(request.content))
            return httpx.Response(200, json={"outcome": "refused", "changed": len(notices) == 1})
        body = json.loads(request.content)
        if body["method"] != "tools/call":
            return httpx.Response(200, json={"jsonrpc": "2.0", "id": body.get("id"), "result": {}})
        name, args = body["params"]["name"], body["params"]["arguments"]
        calls.append((name, args))
        if name == "search_items":
            page = ([{"id": "GRPH-1", "prd_id": "GRPH-P7"}, {"id": "GRPH-9", "prd_id": "GRPH-P9"}]
                    if args["status"] == "next" else [])
            return _mcp_reply(body, {"results": page, "total": len(page), "has_more": False})
        if name == "get_prd" and args["prd_id"] == "GRPH-P9":
            return _mcp_reply(body, error=("not_found", "no such PRD in this project"))
        if name == "get_prd":
            return _mcp_reply(body, {"id": "GRPH-P7", "status": "approved",
                                     "watcher_opt_in": True, "body": ""})
        raise AssertionError(name)

    cli = _wire(monkeypatch, tmp_path, handler)

    def fake_popen(cmd, **kw):
        proc = FakeProc(polls_alive=1)  # alive through one sleep: a second cycle runs
        proc.pid = os.getpid()
        return proc

    monkeypatch.setattr(watcher, "Popen", fake_popen)
    monkeypatch.setattr(watcher.time, "sleep", lambda s: None)
    code = cli.main(["until", "--on", "prd-approved", "--cap", "1000", "--repo", str(git_repo),
                     "--server", "http://graphban.invalid", "--project", "agentledger",
                     "--adapter", "claude"])
    assert code == 0
    assert [a["prd_id"] for n, a in calls if n == "get_prd"].count("GRPH-P9") == 2
    refused = [n for n in notices if n["outcome"] == "refused"]  # not the start/finish notices
    assert len(refused) == 2  # one per cycle; the server dedupes an unchanged refusal
    n = refused[0]
    assert n["outcome"] == "refused" and n["prd"] == "GRPH-P9"
    assert n["watcher"] == "watch-prd-approved-" and n["project_id"] == "agentledger"
    assert "GRPH-P9" in n["text"] and "not_found: no such PRD in this project" in n["text"]


def test_main_with_a_revoked_key_logs_tells_the_hook_and_does_not_exit_failed(
        tmp_path, git_repo, monkeypatch, capsys):
    """A revoked key answers 401 to `search_items` and to the notice. The watcher says so in
    its log and through `--on-notify`, starts nothing, and returns 0 so the service's next
    cycle asks again; it does not die with the exit code of a broken watcher."""
    import httpx

    from gbfleet import service as service_mod

    posts: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        if request.method == "POST" and request.url.path == "/api/fleet/drain-notices":
            posts.append(request.url.path)
        return httpx.Response(401, json={"detail": "invalid api key"})

    cli = _wire(monkeypatch, tmp_path, handler)
    hooked: list[dict] = []
    monkeypatch.setattr(service_mod, "run_hook", lambda command, notice: hooked.append(notice))
    monkeypatch.setattr(watcher, "Popen", lambda *a, **k: pytest.fail("nothing may start"))
    code = cli.main(["until", "--on", "prd-approved", "--cap", "1000", "--repo", str(git_repo),
                     "--server", "http://graphban.invalid", "--project", "agentledger",
                     "--adapter", "claude", "--on-notify", "notify-me"])
    out = capsys.readouterr().out
    assert code == 0
    assert "the PRD listing refused by the server" in out and "401" in out
    assert posts == ["/api/fleet/drain-notices"]  # the notice was attempted
    assert "refusal notice not posted" in out
    assert [h["event"] for h in hooked] == ["watcher_refused"]
    assert "could not list PRDs" in hooked[0]["message"] and "401" in hooked[0]["message"]


@pytest.fixture(autouse=True)
def _adapters_report_tokens(monkeypatch):
    """These tests are about what a watcher starts; the cap's adapter check has its own tests
    (test_watcher_spend_cap.py)."""
    from gbfleet import adapters
    monkeypatch.setattr(adapters, "reports_tokens", lambda name: True)


def test_watcher_drain_drops_merge_unless_the_prd_chose_it():
    argv = ["--on", "prd-approved", "--merge", "--repo", "/r"]
    assert "--merge" not in watcher.child_argv(argv, "P")
    assert "--merge" in watcher.child_argv(argv, "P", merge=True)
    assert watcher.child_argv(["--on", "prd-approved"], "P", merge=True).count("--merge") == 1


def test_watcher_drain_drops_an_abbreviated_merge_too():
    """argparse allow_abbrev is on for `until`: `--merg` / `--me` reach the child as --merge."""
    from gbfleet.cli import build_parser
    for flag in ("--merg", "--mer", "--me"):
        argv = ["--on", "prd-approved", flag, "--server", "s", "--adapter", "claude", "--repo", "/r"]
        child = watcher.child_argv(argv, "P")
        assert flag not in child
        assert build_parser().parse_args(["until", *child]).merge is False
    assert watcher.child_argv(["--on", "prd-approved", "--merg"], "P", merge=True).count(
        "--merge") == 1


def test_child_argv_drops_abbreviated_on_cap_and_wave():
    argv = ["--on", "prd-approved", "--ca", "5", "--wav", "mine", "--repo", "/r"]
    assert watcher.child_argv(argv, "P") == ["--repo", "/r", "--prd", "P",
                                             "--wave", f"{watcher.wave_tag(watcher.PRD_APPROVED)}P"]


def test_cycle_passes_the_prds_merge_choice_to_start(tmp_path):
    seen = []

    def start(prd, merge=False):
        seen.append((prd, merge))

    view = FakeView({**_prd("A"), "watcher_merge": True}, _prd("B"))
    watcher.cycle(view, directory=tmp_path, start=start, log=lambda _l: None,
                  busy=lambda: None)
    assert seen == [("A", True)]  # one drain per cycle; A is first
    seen.clear()
    watcher.cycle(FakeView(_prd("B")), directory=tmp_path, start=start, log=lambda _l: None)
    assert seen == [("B", False)]


# ---- --include-unopted (GRPH-2585) --------------------------------------------------------------

def _unopted(pid, source=""):
    return {**_prd(pid, opt=False), "watcher_opt_in_source": source}


def test_without_include_unopted_an_unopted_prd_is_still_skipped(tmp_path):
    started, logs = [], []
    assert _run(FakeView(_unopted("A", "project_setting"), _unopted("B")), tmp_path,
                started, logs) == []
    assert started == []
    assert "A skipped: not opted in to a standing watcher" in logs[0]
    assert "B skipped: not opted in to a standing watcher" in logs[1]
    assert not any("person" in line for line in logs)


def test_include_unopted_takes_an_unopted_prd_one_per_clone_per_cycle(tmp_path):
    started, logs = [], []

    def start(prd):
        started.append(prd)
        (tmp_path / f"{prd}.pid").write_text(str(os.getpid()))

    view = FakeView(_unopted("A"), _unopted("B", "project_setting"), _prd("C"))
    run = lambda: watcher.cycle(view, directory=tmp_path, start=start,  # noqa: E731
                                log=logs.append, unopted=True)
    assert run() == ["A"]
    assert any("B waiting: one until per clone" in line for line in logs)
    logs.clear()
    # A is running on this clone: skipped. The clone is free of other locks, so B starts.
    assert run() == ["B"]
    assert any("A skipped: a drain is already running" in line for line in logs)


def test_include_unopted_still_skips_a_prd_a_person_turned_off(tmp_path):
    started, logs = [], []
    view = FakeView(_unopted("A", watcher.OPT_IN_SOURCE_PERSON))
    for unopted in (False, True):
        logs.clear()
        assert watcher.cycle(view, directory=tmp_path, start=started.append,
                             log=logs.append, unopted=unopted) == []
        assert logs == ["watcher: A skipped: not opted in to a standing watcher; "
                        "a person turned it off"]
    assert started == []


def test_include_unopted_does_not_turn_on_merge(tmp_path):
    seen = []

    def start(prd, merge=False):
        seen.append((prd, merge))

    watcher.cycle(FakeView(_unopted("A")), directory=tmp_path, start=start,
                  log=lambda _l: None, unopted=True)
    assert seen == [("A", False)]
    seen.clear()
    watcher.cycle(FakeView({**_unopted("B"), "watcher_merge": True}), directory=tmp_path,
                  start=start, log=lambda _l: None, unopted=True)
    assert seen == [("B", True)]  # the PRD's own merge choice, as for an opted-in one


def test_watch_hands_the_prds_merge_choice_to_start(tmp_path):
    seen = []

    def start(prd, merge=False):
        seen.append((prd, merge))
        return FakeProc(polls_alive=0)

    watcher.watch(FakeView({**_prd("A"), "watcher_merge": True}), directory=tmp_path,
                  start=start, every=1, log=lambda _l: None, sleep=lambda _s: None)
    assert seen == [("A", True)]


def test_child_argv_drops_include_unopted():
    from gbfleet.cli import build_parser

    for flag in ("--include-unopted", "--include"):
        child = watcher.child_argv(["--on", "prd-approved", flag, "--server", "s",
                                    "--adapter", "claude", "--repo", "/r"], "P")
        assert flag not in child
        assert build_parser().parse_args(["until", *child]).include_unopted is False


def test_include_unopted_help_says_what_it_takes_and_that_a_persons_off_holds():
    from gbfleet.cli import build_parser

    sub = next(a for a in build_parser()._actions if hasattr(a, "choices") and
               isinstance(a.choices, dict) and "until" in a.choices)
    act = next(a for a in sub.choices["until"]._actions
               if "--include-unopted" in a.option_strings)
    text = " ".join(act.help.split())
    assert "approved PRDs with open work that have not been opted in" in text
    assert "A PRD a person turned off still holds" in text


@pytest.mark.parametrize("argv", [["--on", "wait-decision"], []])
def test_include_unopted_is_refused_outside_prd_approved(argv, monkeypatch, capsys):
    from gbfleet import cli

    monkeypatch.setenv(cli.API_KEY_ENV, "gbk_test")
    code = cli.main(["until", *argv, "--include-unopted", "--cap", "1000",
                     "--server", "http://graphban.invalid", "--adapter", "claude"])
    assert code == 2
    assert "--include-unopted" in capsys.readouterr().err


def test_server_view_reads_who_set_the_opt_in():
    class Client:
        def call(self, name, **kw):
            if name == "search_items":
                return {"results": [{"id": "X", "prd_id": "P"}] if kw["status"] == "next" else []}
            return {"status": "approved", "watcher_opt_in": False,
                    "watcher_opt_in_source": "person"}

    [row] = watcher.ServerView(Client()).prds()
    assert row["watcher_opt_in_source"] == "person"


def test_server_view_does_not_invent_a_source_the_reply_omitted():
    """A get_prd that never sends the key is not the same as one that sends null.
    Inventing "" here is what made `--include-unopted` start a person's off."""
    class Client:
        def call(self, name, **kw):
            if name == "search_items":
                return {"results": [{"id": "X", "prd_id": "P"}] if kw["status"] == "next" else []}
            return {"status": "approved", "watcher_opt_in": False, "watcher_merge": False}

    [row] = watcher.ServerView(Client()).prds()
    assert "watcher_opt_in_source" not in row


def test_include_unopted_skips_when_the_server_did_not_say_who_set_it(tmp_path):
    started, logs = [], []
    # No source key at all: the reply the live get_prd used to return.
    view = FakeView(_prd("A", opt=False))
    assert watcher.cycle(view, directory=tmp_path, start=started.append,
                         log=logs.append, unopted=True) == []
    assert started == []
    assert logs == ["watcher: A skipped: not opted in to a standing watcher; "
                    "the server did not say who set it"]
    # An empty source is an answer: nobody recorded one, so the flag may take it.
    logs.clear()
    assert watcher.cycle(FakeView(_unopted("B")), directory=tmp_path, start=started.append,
                         log=logs.append, unopted=True) == ["B"]
