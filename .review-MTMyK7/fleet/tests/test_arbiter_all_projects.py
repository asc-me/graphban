"""`gbfleet until --on ruling-wanted --all-projects` (GRPH-3431, P163 "One watcher for every
project"): what the whole-server watcher does with `/api/arbiter/wanted` and `/starts`.

Sabotage: make `cycle` record a 409 as `failed_to_start` and `test_a_409_*` fails; drop the
`view.record(... failed_to_start ...)` after a failed spawn and `test_a_spawn_that_fails_*`
fails; drop the `STOP_RULES` break and `test_the_limit_*` fails; pass `search=False` instead of
`row.get("standards") is True` and `test_two_projects_*` fails; drop `_report_start` after spawn
and the same test's `started_reports` assertion fails.
"""
from __future__ import annotations

import json
import subprocess
import sys

import httpx
import pytest

from gbfleet import arbiter_server, watcher
from gbfleet.cli import main
from gbfleet.client import Graphban

WATCHER_KEY = "gbk_watcher_SECRET_0123456789"
CHILD = ("import json,os,sys;"
         "open(sys.argv[1]+'.seen','w').write(json.dumps({'env':dict(os.environ),'argv':sys.argv}))")
# Default child (no template): dump argv so the grant (`--allowedTools`) and `-p` prompt are
# both on the command line the process actually received.
DUMP = ("import json,sys,pathlib;"
        "p=pathlib.Path(sys.argv[sys.argv.index('--mcp-config')+1]);"
        "p.with_suffix(p.suffix+'.seen').write_text(json.dumps(sys.argv))")


@pytest.fixture(autouse=True)
def _start_tokens(monkeypatch):
    import os

    if watcher._start_token(os.getpid()) is None:
        monkeypatch.setattr(watcher, "_start_token",
                            lambda pid: f"fake-{pid}" if watcher._alive(pid) else None)


class Server:
    def __init__(self, questions, limit=2, model="claude:opus"):
        self.rows = [{"question": q, "question_version": "v1", "project_id": p, "tries": [],
                      "standards": s} for q, p, s in questions]
        self.limit, self.model = limit, model
        self.running, self.starts, self.tries, self.reports = [], [], [], []
        self.started_reports = []
        self.status = {}

    def handle(self, req: httpx.Request) -> httpx.Response:
        assert req.headers["x-api-key"] == WATCHER_KEY
        path, body = req.url.path, (json.loads(req.content) if req.content else {})
        if path in self.status:
            return httpx.Response(self.status[path], text="no")
        if path == "/api/arbiter/wanted":
            return httpx.Response(200, json={"max_running": self.limit, "model": self.model,
                                             "wanted": [r for r in self.rows
                                                        if r["question"] not in self.running]})
        if path == "/api/arbiter/watcher":
            self.reports.append(body)
            return httpx.Response(200, json=body)
        if path == "/api/arbiter/starts":
            self.starts.append(body)
            if len(self.running) >= self.limit:
                return httpx.Response(409, text="arbiter.at_start_limit")
            self.running.append(body["question"])
            return httpx.Response(201, json={
                "model": self.model, "seat_id": "seat-" + body["question"],
                "enrolment_code": "CODE-1", "key": "gbk_child_" + body["question"]})
        if path == "/api/arbiter/tries":
            if body["ended"] == "started":
                # GRPH-3351: a start is working, not a try — it costs the question nothing.
                self.started_reports.append(body)
                return httpx.Response(200, json={"try": None, "working": {
                    "question_version": body.get("question_version")}})
            self.tries.append(body)
            if body["ended"] in ("exited", "timed_out", "failed_to_start") \
                    and body["wait"] in self.running:
                self.running.remove(body["wait"])
            if body["ended"] == "exited":  # the child recommended: no longer wanted
                self.rows = [r for r in self.rows if r["question"] != body["wait"]]
            return httpx.Response(200, json={"try": {"n": 1, "ended": body["ended"]}})
        return httpx.Response(404)


def _go(server, tmp_path, template=None, lines=None, **kw):
    client = Graphban(base_url="http://gb.invalid", api_key=WATCHER_KEY,
                      transport=httpx.MockTransport(server.handle))
    template = template if template is not None else [sys.executable, "-c", CHILD, "{mcp_config}"]
    lines = [] if lines is None else lines
    view = arbiter_server.ServerArbiterView(client)
    return lambda: arbiter_server.cycle(
        client, view, directory=tmp_path, server="http://gb.invalid", watcher_key=WATCHER_KEY,
        template=template, binary=None, every=60, machine="m1", log=lines.append, **kw), lines


def _wait(tmp_path, waits):
    import time

    end = time.time() + 20
    while time.time() < end:
        if all((tmp_path / f"{w}.mcp.json.seen").exists() for w in waits):
            return
        time.sleep(0.05)
    raise AssertionError("child did not run")


def _grant(argv):
    allowed = argv[argv.index("--allowedTools") + 1].split(",")
    denied = argv[argv.index("--disallowedTools") + 1].split(",")
    return allowed, denied


def test_two_projects_each_get_a_child_with_that_projects_standards(tmp_path):
    server = Server([("GRPH-1", "a", True), ("GRPH-2", "b", False)])
    cycle, _ = _go(server, tmp_path, template=[],
                   command_for=lambda lane, b: [sys.executable, "-c", DUMP])
    started, model = cycle()
    assert started == ["GRPH-1", "GRPH-2"] and model == "claude:opus"
    _wait(tmp_path, started)
    assert server.starts[0]["harness"] == "claude" and server.starts[0]["model"] == "opus"
    assert server.reports[0]["machine"] == "m1"
    assert "gbk_child_GRPH-1" in (tmp_path / "GRPH-1.mcp.json").read_text()
    # The child's argv is `arbiter_argv(..., search=)` for that project's standards value.
    on = json.loads((tmp_path / "GRPH-1.mcp.json.seen").read_text())
    off = json.loads((tmp_path / "GRPH-2.mcp.json.seen").read_text())
    on_allowed, on_denied = _grant(on)
    off_allowed, off_denied = _grant(off)
    assert "WebSearch" in on_allowed
    assert "WebFetch" in on_denied and "WebSearch" not in on_denied
    assert watcher.ARBITER_SEARCH_PROMPT in on[-1]
    assert "WebSearch" not in off_allowed
    assert {"WebSearch", "WebFetch"} <= set(off_denied)
    assert watcher.ARBITER_SEARCH_PROMPT not in off[-1]
    assert [r["wait"] for r in server.started_reports] == ["GRPH-1", "GRPH-2"]


def test_the_limit_stops_a_third_child_until_one_ends(tmp_path):
    server = Server([("GRPH-1", "a", False), ("GRPH-2", "a", False), ("GRPH-3", "b", False)])
    cycle, lines = _go(server, tmp_path)
    assert cycle()[0] == ["GRPH-1", "GRPH-2"]
    assert [s["question"] for s in server.starts] == ["GRPH-1", "GRPH-2", "GRPH-3"]
    assert not (tmp_path / "GRPH-3.arbiter").exists()
    _wait(tmp_path, ["GRPH-1", "GRPH-2"])
    import time
    time.sleep(0.5)
    started, _ = cycle()  # reaps the two ended children, then the third may start
    assert "GRPH-3" in started
    assert {t["ended"] for t in server.tries} == {"exited"}


def test_a_409_uses_no_try_and_starts_no_child(tmp_path):
    server = Server([("GRPH-1", "a", False)], limit=0)
    cycle, lines = _go(server, tmp_path)
    assert cycle()[0] == []
    assert server.tries == [] and server.started_reports == []
    assert not list(tmp_path.glob("*.arbiter"))
    assert any("not now" in x for x in lines)


def test_a_spawn_that_fails_is_recorded_in_the_same_cycle(tmp_path):
    server = Server([("GRPH-1", "a", False)])
    cycle, _ = _go(server, tmp_path, template=["/nonexistent/arbiter-binary", "{mcp_config}"])
    assert cycle()[0] == []
    assert [t["ended"] for t in server.tries] == ["failed_to_start"]
    assert server.tries[0]["seat"] == "seat-GRPH-1"
    assert server.started_reports == []


def test_the_watchers_key_is_nowhere_in_the_child(tmp_path):
    server = Server([("GRPH-1", "a", False)])
    cycle, _ = _go(server, tmp_path)
    cycle()
    _wait(tmp_path, ["GRPH-1"])
    seen = (tmp_path / "GRPH-1.mcp.json.seen").read_text()
    assert WATCHER_KEY not in seen
    for f in tmp_path.iterdir():
        if f.name.endswith(".seen") or f.is_dir():
            continue
        assert WATCHER_KEY not in f.read_text(errors="ignore"), f.name


def test_a_server_without_the_route_is_said_in_words_and_starts_nothing(tmp_path):
    server = Server([("GRPH-1", "a", False)])
    server.status["/api/arbiter/wanted"] = 404
    cycle, lines = _go(server, tmp_path)
    assert cycle()[0] == [] and server.starts == []
    assert any("no /api/arbiter" in x for x in lines)


def test_no_model_chosen_starts_nothing(tmp_path):
    server = Server([("GRPH-1", "a", False)], model="")
    cycle, lines = _go(server, tmp_path)
    assert cycle()[0] == [] and server.starts == []


def test_a_restarted_watcher_still_records_the_endings(tmp_path):
    server = Server([("GRPH-1", "a", False)])
    cycle, _ = _go(server, tmp_path)
    cycle()
    _wait(tmp_path, ["GRPH-1"])
    import time
    time.sleep(0.5)
    server.rows = []
    cycle2, _ = _go(server, tmp_path)  # a new process: only the files remain
    cycle2()
    assert [t["wait"] for t in server.tries] == ["GRPH-1"]


@pytest.mark.parametrize("extra,reason", [
    (["--project", "p1"], "--all-projects and --project cannot be combined"),
    (["--model", "opus"], "takes the arbiter model from the server"),
    (["--adapter", "claude:opus"], "takes the arbiter model from the server"),
])
def test_the_flag_combinations_are_refused(extra, reason, capsys, monkeypatch):
    monkeypatch.setenv("GBFLEET_API_KEY", WATCHER_KEY)
    argv = ["until", "--server", "http://gb.invalid", "--adapter", "claude", "--on",
            "ruling-wanted", "--all-projects", *extra]
    code = main(argv)
    err = capsys.readouterr().err
    assert code == 2
    assert reason in err


def test_all_projects_with_another_event_is_refused(capsys, monkeypatch):
    monkeypatch.setenv("GBFLEET_API_KEY", WATCHER_KEY)
    assert main(["until", "--server", "http://gb.invalid", "--adapter", "claude", "--on",
                 "stuck", "--all-projects"]) == 2
    assert "--all-projects applies only to --on ruling-wanted" in capsys.readouterr().err
