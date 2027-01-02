"""GRPH-3676 (P174 "Running the agents"): the whole-server arbiter watcher also runs the
contract agents.

Sabotage: drop the `negotiator.start_turns` call in `arbiter_server.cycle` and
`test_one_cycle_starts_an_agent_after_the_arbiters_questions` fails; drop the `STOP_RULES` break
and `test_the_server_refusing_stops_the_asking` fails; drop the `kill` in `reap` and the
time-limit test fails; pass `watcher_key` as the key to `arbiter_environment` and the key test
fails; drop `"Bash"` from the denied tools and the grant test fails.
"""
from __future__ import annotations

import json
import sys

import httpx
import pytest

from gbfleet import arbiter_server, negotiator, watcher
from gbfleet.client import Graphban

WATCHER_KEY = "gbk_watcher_SECRET_0123456789"
DUMP = ("import json,os,sys,pathlib;"
        "p=pathlib.Path(sys.argv[sys.argv.index('--mcp-config')+1]);"
        "p.with_suffix(p.suffix+'.seen').write_text(json.dumps({'argv':sys.argv,"
        "'env':dict(os.environ)}))")


@pytest.fixture(autouse=True)
def _start_tokens(monkeypatch):
    import os

    if watcher._start_token(os.getpid()) is None:
        monkeypatch.setattr(watcher, "_start_token",
                            lambda pid: f"fake-{pid}" if watcher._alive(pid) else None)


class Server:
    def __init__(self, turns=(("N-1", "from", 0),), limit=1, model="claude:opus"):
        self.turns = [{"negotiation_id": n, "side": s, "round": r, "can_start": True}
                      for n, s, r in turns]
        self.limit, self.model = limit, model
        self.running, self.starts, self.tries, self.wanted = [], [], [], []
        self.status = {}

    def handle(self, req: httpx.Request) -> httpx.Response:
        assert req.headers["x-api-key"] == WATCHER_KEY
        path, body = req.url.path, (json.loads(req.content) if req.content else {})
        if path in self.status:
            return httpx.Response(self.status[path], text="no")
        if path == "/api/arbiter/wanted":
            return httpx.Response(200, json={"max_running": 2, "model": self.model,
                                             "wanted": self.wanted})
        if path == "/api/arbiter/watcher":
            return httpx.Response(200, json=body)
        if path == "/api/arbiter/starts":
            return httpx.Response(201, json={"model": self.model, "seat_id": "seat-q",
                                             "enrolment_code": "CODE-Q", "key": "gbk_q"})
        if path == "/api/arbiter/tries":
            return httpx.Response(200, json={"try": None})
        if path == "/api/arbiter/turns":
            return httpx.Response(200, json={"max_running": self.limit, "model": self.model,
                                             "turns": [t for t in self.turns
                                                       if t["negotiation_id"] not in self.running]})
        if path == "/api/arbiter/turns/starts":
            self.starts.append(body)
            if len(self.running) >= self.limit:
                return httpx.Response(409, text="arbiter.at_start_limit")
            self.running.append(body["negotiation"])
            return httpx.Response(201, json={
                "start_id": "S-" + body["negotiation"], "model": self.model,
                "seat_id": "seat-1", "enrolment_code": "CODE-1",
                "key": "gbk_neg_" + body["negotiation"]})
        if path == "/api/arbiter/turns/tries":
            self.tries.append(body)
            return httpx.Response(201, json={})
        return httpx.Response(404)


def _go(server, tmp_path, template=None, lines=None, **kw):
    client = Graphban(base_url="http://gb.invalid", api_key=WATCHER_KEY,
                      transport=httpx.MockTransport(server.handle))
    lines = [] if lines is None else lines
    view = arbiter_server.ServerArbiterView(client)
    kw.setdefault("command_for", lambda lane, b: [sys.executable, "-c", DUMP])
    return lambda: arbiter_server.cycle(
        client, view, directory=tmp_path, server="http://gb.invalid", watcher_key=WATCHER_KEY,
        template=template if template is not None else [], binary=None, every=60,
        machine="m1", log=lines.append, **kw), lines


def _seen(tmp_path, name="neg-N-1-from0"):
    import time

    p = tmp_path / f"{name}.mcp.json.seen"
    end = time.time() + 20
    while time.time() < end and not p.exists():
        time.sleep(0.05)
    return json.loads(p.read_text())


def test_one_cycle_starts_an_agent_after_the_arbiters_questions(tmp_path):
    server = Server()
    server.wanted = [{"question": "Q-1", "question_version": "v1", "tries": []}]
    order = []
    orig = server.handle
    server.handle = lambda req: (order.append(req.url.path), orig(req))[1]
    cycle, _ = _go(server, tmp_path)
    started, _m = cycle()
    assert started == ["Q-1", "N-1:from0"]
    assert order.index("/api/arbiter/starts") < order.index("/api/arbiter/turns/starts")
    assert server.starts == [{"negotiation": "N-1", "side": "from", "round": 0,
                              "machine": "m1", "model": "opus", "harness": "claude"}]


def test_the_server_refusing_stops_the_asking(tmp_path):
    server = Server(turns=(("N-1", "from", 0), ("N-2", "to", 1), ("N-3", "from", 0)), limit=1)
    cycle, _ = _go(server, tmp_path)
    assert cycle()[0] == ["N-1:from0"]
    # N-2 was refused with the limit rule; N-3 was never asked for.
    assert [s["negotiation"] for s in server.starts] == ["N-1", "N-2"]


def test_an_agent_past_20_minutes_is_stopped_and_recorded(tmp_path):
    server = Server()
    killed = []
    clock = [1000.0]
    cycle, _ = _go(server, tmp_path, now=lambda: clock[0],
                   kill=lambda pid, token: killed.append(pid))
    cycle()
    _seen(tmp_path)
    assert server.tries == []
    clock[0] += negotiator.NEGOTIATOR_LIMIT + 1
    # the fake kill leaves the process "ours" only while alive; make it look gone afterwards
    import time
    time.sleep(0.5)
    cycle()
    assert [t["ended"] for t in server.tries] in (["exited"], ["timed_out"])
    if killed:
        assert server.tries[0]["ended"] == "timed_out"


def test_a_running_agent_past_its_limit_is_killed(tmp_path, monkeypatch):
    killed = []
    rec = tmp_path / "neg-N-1-from0.negotiator"
    rec.write_text(json.dumps({"pid": 42, "token": "t", "started": 0, "start_id": "S-1",
                               "harness": "claude", "model": "m"}))
    alive = [True]
    monkeypatch.setattr(watcher, "_ours", lambda pid, token: alive[0])
    server = Server()
    client = Graphban(base_url="http://gb.invalid", api_key=WATCHER_KEY,
                      transport=httpx.MockTransport(server.handle))

    def kill(pid, token):
        killed.append(pid)
        alive[0] = False

    done = negotiator.reap(client, tmp_path, now=lambda: negotiator.NEGOTIATOR_LIMIT + 1,
                           kill=kill, log=lambda s: None)
    assert killed == [42] and done == ["neg-N-1-from0"]
    assert server.tries[0]["ended"] == "timed_out" and server.tries[0]["start_id"] == "S-1"
    assert not rec.exists()


def test_a_restarted_watcher_starts_no_second_agent_for_the_same_turn(tmp_path):
    import os
    import signal

    server = Server(limit=5)
    cycle, _ = _go(server, tmp_path, command_for=lambda lane, b: [
        sys.executable, "-c", DUMP + ";import time;time.sleep(60)"])
    cycle()
    _seen(tmp_path)
    pid = json.loads((tmp_path / "neg-N-1-from0.negotiator").read_text())["pid"]
    try:
        server.running.clear()  # the server lists the turn again
        cycle2, _ = _go(server, tmp_path)  # a new watcher process, the same directory
        assert cycle2()[0] == []
        assert len(server.starts) == 1 and server.tries == []
    finally:
        os.kill(pid, getattr(signal, "SIGKILL", signal.SIGTERM))


@pytest.mark.parametrize("said,kind", [("You've hit your session limit", "out_of_quota"),
                                       ("Not logged in · Please run /login", "signed_out")])
def test_out_of_quota_and_signed_out_are_recorded_as_such(tmp_path, said, kind):
    (tmp_path / "neg-N-1-from0.negotiator").write_text(json.dumps(
        {"pid": 0, "token": None, "started": 0, "start_id": "S-1", "harness": "claude"}))
    (tmp_path / "neg-N-1-from0.out").write_text(
        json.dumps({"type": "result", "is_error": True, "result": said}) + "\n")
    server = Server()
    client = Graphban(base_url="http://gb.invalid", api_key=WATCHER_KEY,
                      transport=httpx.MockTransport(server.handle))
    negotiator.reap(client, tmp_path, log=lambda s: None)
    assert [t["ended"] for t in server.tries] == [kind]


def test_the_child_holds_its_own_key_and_no_shell_and_no_writes(tmp_path, monkeypatch):
    monkeypatch.setenv("GBFLEET_API_KEY", WATCHER_KEY)
    monkeypatch.setenv("OTHER_COPY", "x" + WATCHER_KEY)
    server = Server()
    cycle, _ = _go(server, tmp_path)
    cycle()
    seen = _seen(tmp_path)
    assert seen["env"]["GRAPHBAN_API_KEY"] == "gbk_neg_N-1"
    assert WATCHER_KEY not in json.dumps(seen)
    assert WATCHER_KEY not in (tmp_path / "neg-N-1-from0.mcp.json").read_text()
    argv = seen["argv"]
    allowed = argv[argv.index("--allowedTools") + 1].split(",")
    denied = argv[argv.index("--disallowedTools") + 1].split(",")
    assert {"mcp__graphban__get_negotiation", "mcp__graphban__take_turn",
            "Skill(graphban-negotiate)"} <= set(allowed)
    assert not {"Bash", "Write", "Edit", "NotebookEdit"} & set(allowed)
    assert {"Bash", "Write", "Edit", "NotebookEdit"} <= set(denied)
    assert all(a.startswith(("mcp__graphban__", "Read(", "Skill(")) for a in allowed)


def test_a_server_without_the_route_is_logged_once_and_the_arbiters_questions_run(tmp_path):
    server = Server()
    server.status["/api/arbiter/turns"] = 404
    server.wanted = [{"question": "Q-1", "question_version": "v1", "tries": []}]
    cycle, lines = _go(server, tmp_path)
    assert cycle()[0] == ["Q-1"]
    server.wanted = []
    assert cycle()[0] == []
    said = [x for x in lines if "/api/arbiter/turns" in x]
    assert len(said) == 1 and server.starts == []
