"""`gbfleet until --on prd-approved` (GRPH-P115 D1): one drain per approved, opted-in PRD."""
from __future__ import annotations

import os
import subprocess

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
        "--repo", "/r", "--server", "http://s", "--adapter", "claude", "--prd", "GRPH-P1"]
    assert watcher.child_argv(["--on=prd-approved", "--repo", "/r"], "P") == [
        "--repo", "/r", "--prd", "P"]


def test_spawn_drain_records_a_live_pid(tmp_path, monkeypatch):
    seen = {}

    class P:
        pid = os.getpid()

    monkeypatch.setattr(watcher, "Popen", lambda cmd, **kw: seen.update(cmd=cmd) or P())
    watcher.spawn_drain(["--on", "prd-approved", "--repo", "/r"], tmp_path, "GRPH-P1")
    assert seen["cmd"][1:] == ["until", "--repo", "/r", "--prd", "GRPH-P1"]
    assert watcher.drain_running(tmp_path, "GRPH-P1")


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

def test_main_reads_real_reply_shapes_and_starts_until_prd(tmp_path, git_repo, monkeypatch):
    import json

    import httpx

    from gbfleet import cli

    def reply(payload):
        return {"content": [{"type": "text", "text": json.dumps(payload)}],
                "structuredContent": payload}

    calls: list[tuple[str, dict]] = []

    def handler(request: httpx.Request) -> httpx.Response:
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
        proc = FakeProc(polls_alive=1)
        proc.pid = os.getpid()  # live, so the second cycle sees the drain running
        return proc

    monkeypatch.setattr(watcher, "Popen", fake_popen)
    monkeypatch.setattr(watcher.time, "sleep", sleeps.append)

    code = cli.main(["until", "--on", "prd-approved", "--repo", str(git_repo),
                     "--server", "http://graphban.invalid", "--project", "agentledger",
                     "--adapter", "claude"])
    assert code == 0
    assert [c[2:] for c in spawned] == [["--repo", str(git_repo), "--server",
                                         "http://graphban.invalid", "--project", "agentledger",
                                         "--adapter", "claude",
                                         "--prd", "GRPH-P7"]]
    assert spawned[0][1] == "until"
    assert sleeps == [11]  # held the process while the drain ran, at the service's interval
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
    assert got[1:3] == ["--model", "sonnet"] and got[3] == "-p" and "GRPH-9" in got[4]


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


def test_main_wait_decision_with_adapter_model_spawns_the_resolved_binary(tmp_path, git_repo,
                                                                          monkeypatch):
    import json

    import httpx

    from conftest import make_stub_binary
    from gbfleet import cli

    stub = make_stub_binary(tmp_path / "claude", prints="2.1.233 (Claude Code)")

    def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        if body["method"] != "tools/call":
            return httpx.Response(200, json={"jsonrpc": "2.0", "id": body.get("id"), "result": {}})
        args = body["params"]["arguments"]
        assert body["params"]["name"] == "search_items"
        page = [{"id": "GRPH-9"}] if args["status"] == "blocked" else []
        payload = {"results": page, "total": len(page), "limit": args.get("limit", 100),
                   "offset": 0, "has_more": False}
        return httpx.Response(200, json={"jsonrpc": "2.0", "id": body["id"], "result": {
            "content": [{"type": "text", "text": json.dumps(payload)}],
            "structuredContent": payload}})

    real = cli.Graphban
    monkeypatch.setattr(cli, "Graphban", lambda **kw: real(
        **kw, transport=httpx.MockTransport(handler)))
    monkeypatch.setattr(watcher, "state_dir", lambda name: tmp_path / name)
    monkeypatch.setenv(cli.API_KEY_ENV, "gbk_test")
    spawned: list[list[str]] = []

    def fake_popen(cmd, **kw):
        spawned.append(cmd)
        proc = FakeProc(polls_alive=0)
        proc.pid = 999999999
        return proc

    monkeypatch.setattr(watcher, "Popen", fake_popen)
    monkeypatch.setattr(watcher.time, "sleep", lambda s: None)

    code = cli.main(["until", "--on", "wait-decision", "--repo", str(git_repo),
                     "--server", "http://graphban.invalid", "--project", "agentledger",
                     "--adapter", "claude:sonnet", "--binary", str(stub)])
    assert code == 0
    assert len(spawned) == 1
    assert spawned[0][:4] == [str(stub), "--model", "sonnet", "-p"] and "GRPH-9" in spawned[0][4]


def test_main_wait_decision_refuses_an_adapter_it_cannot_launch(tmp_path, git_repo, monkeypatch,
                                                                capsys):
    from gbfleet import cli

    monkeypatch.setattr(watcher, "state_dir", lambda name: tmp_path / name)
    monkeypatch.setenv(cli.API_KEY_ENV, "gbk_test")
    code = cli.main(["until", "--on", "wait-decision", "--repo", str(git_repo),
                     "--server", "http://graphban.invalid", "--project", "agentledger",
                     "--adapter", "grok"])
    assert code == 2 and "after `--`" in capsys.readouterr().err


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


def test_server_view_reports_a_refused_get_prd():
    from gbfleet.client import ToolFailed

    class C:
        def call(self, tool, **kw):
            if tool == "search_items":
                return {"results": [{"id": "I", "prd_id": "GRPH-P9"}] if kw["status"] == "next" else []}
            raise ToolFailed("get_prd", "forbidden", "key revoked")

    rows = watcher.ServerView(C()).prds()
    assert rows == [{"id": "GRPH-P9", "refused": "get_prd: forbidden: key revoked"}]
