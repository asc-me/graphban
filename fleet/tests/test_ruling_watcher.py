"""`gbfleet until --on ruling-wanted`: starting the arbiter (GRPH-3110, P153 "Starting the arbiter").

The server half (the switch, which questions are wanted, how a try is recorded) is pinned in
backend/tests/test_rulings.py, which also runs the whole start through this client against the
real app with GRPH-3109's refusals in place. Here: what the watcher does with what it reads.

Sabotage: make `cycle_rulings` skip its `if not state.get("on")` return, and
`test_with_the_arbiter_off_the_watcher_starts_no_child` fails; drop the filter in
`arbiter_environment`, and `test_the_child_holds_the_question_key_and_never_the_watchers` fails.
"""
from __future__ import annotations

import json
import subprocess
import sys
import time

import pytest

from gbfleet import client as client_mod
from gbfleet import watcher
from gbfleet.client import ArbiterKeyUnsupported, ObservationRefused

WATCHER_KEY = "gbk_watcher_SECRET_0123456789"
ARBITER_KEY = "gbk_arbiter_question_only_9876"


class FakeServer:
    """The server's arbiter state as the backend computes it: a question is wanted while it has
    fewer than two tries and no recommendation, and the second empty try leaves it to the person."""

    def __init__(self, *, on=True, wanted=("GRPH-9",), known=True):
        self.on, self.known = on, known
        self.questions = {w: {"tries": [], "recommended": False, "left": ""} for w in wanted}
        self.recorded: list[dict] = []

    def arbiter(self):
        if not self.known:
            return None
        rows = [{"id": w, "tries": list(q["tries"])} for w, q in self.questions.items()
                if not q["recommended"] and len(q["tries"]) < 2]
        return {"on": self.on, "wanted": rows if self.on else []}

    def record(self, *, wait, model, ended, detail):
        q = self.questions[wait]
        if ended == "exited":
            ended = "recommended" if q["recommended"] else "no_recommendation"
        entry = {"n": len(q["tries"]) + 1, "model": model, "ended": ended, "detail": detail}
        q["tries"].append(entry)
        self.recorded.append({"wait": wait, **entry})
        if not q["recommended"] and entry["n"] >= 2:
            q["left"] = "2 arbiter tries on this version of the question ended without a " \
                        "recommendation; it is left to the person"
        return {"try": entry, "left_to_person": {"reason": q["left"]} if q["left"] else None}


def _quick(directory, *, code="print('ok')"):
    """A `start(wait, n)` that runs a real short child through `spawn_arbiter`."""
    procs = []

    def start(wait, n):
        p = watcher.spawn_arbiter([sys.executable, "-c", code], directory, wait, code="SEAT-1",
                                  seat_id="", key=ARBITER_KEY, server="http://gb.invalid",
                                  watcher_key=WATCHER_KEY, model="opus", n=n)
        procs.append(p)
        return p
    return start, procs


def _drain(procs):
    for p in procs:
        p.wait(timeout=20)


def test_with_the_arbiter_off_the_watcher_starts_no_child(tmp_path):
    """Acceptance: With the arbiter off, the watcher starts no child."""
    server, lines, started = FakeServer(on=False), [], []
    out = watcher.cycle_rulings(server, directory=tmp_path, log=lines.append,
                                start=lambda w, n: started.append(w))
    assert out == [] and started == []
    assert any("arbiter is off" in line for line in lines)


def test_only_the_questions_the_server_says_are_handed_get_a_child(tmp_path):
    """Acceptance: The watcher starts no child for a question that has not been handed to a
    person. The server lists only handed questions (backend test_rulings); the watcher starts
    for those and nothing else, and never twice while one runs."""
    server = FakeServer(wanted=("GRPH-1",))
    started = []
    procs = []

    def start(wait, n):
        started.append((wait, n))
        p = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(30)"],
                             start_new_session=True)
        procs.append(p)
        watcher._arbiter_files(tmp_path, wait)[0].write_text(json.dumps(
            {"pid": p.pid, "started": time.time(), "n": n, "model": "opus"}))
        return p
    try:
        assert watcher.cycle_rulings(server, directory=tmp_path, start=start,
                                     log=lambda s: None) == ["GRPH-1"]
        assert watcher.cycle_rulings(server, directory=tmp_path, start=start,
                                     log=lambda s: None) == []
        assert started == [("GRPH-1", 1)]
    finally:
        for p in procs:
            p.kill()
            p.wait()


def test_a_child_past_fifteen_minutes_is_stopped_and_the_try_recorded(tmp_path):
    """Acceptance: A child that runs for 15 minutes is stopped, and that try is recorded with
    its model and how it ended."""
    server = FakeServer()
    proc = watcher.spawn_arbiter([sys.executable, "-c", "import time; time.sleep(120)"],
                                 tmp_path, "GRPH-9", code="SEAT", seat_id="", key=ARBITER_KEY,
                                 server="http://gb.invalid", watcher_key=WATCHER_KEY,
                                 model="opus", n=1, now=lambda: 1000.0)
    lines: list[str] = []
    try:
        # 14 minutes in: still running, nothing recorded, nothing new started.
        watcher.reap_arbiters(server, tmp_path, now=lambda: 1000.0 + 14 * 60, log=lines.append)
        assert proc.poll() is None and server.recorded == []
        watcher.reap_arbiters(server, tmp_path, now=lambda: 1000.0 + watcher.ARBITER_LIMIT,
                              log=lines.append)
        proc.wait(timeout=10)
        assert proc.returncode != 0  # stopped, not finished
    finally:
        if proc.poll() is None:
            proc.kill()
            proc.wait()
    if server.recorded == []:  # reaped by `wait` above only now: the next cycle records it
        watcher.reap_arbiters(server, tmp_path, now=lambda: 1000.0 + 16 * 60, log=lines.append)
    assert server.recorded == [{"wait": "GRPH-9", "n": 1, "model": "opus", "ended": "timed_out",
                                "detail": "stopped at its 15 min time limit"}]
    assert any("stopped at its 15 min time limit" in line for line in lines)
    assert not list(tmp_path.glob("GRPH-9*")), "the seat, config and record go with the child"


def test_after_two_empty_tries_no_third_child_and_the_reason_is_recorded(tmp_path):
    """Acceptance: After two children end without a recommendation, no third is started and the
    reason is recorded."""
    server = FakeServer()
    start, procs = _quick(tmp_path)
    lines: list[str] = []
    assert watcher.cycle_rulings(server, directory=tmp_path, start=start,
                                 log=lines.append) == ["GRPH-9"]
    _drain(procs)
    assert watcher.cycle_rulings(server, directory=tmp_path, start=start,
                                 log=lines.append) == ["GRPH-9"]
    _drain(procs)
    assert watcher.cycle_rulings(server, directory=tmp_path, start=start,
                                 log=lines.append) == []
    assert len(procs) == 2
    assert [(r["n"], r["ended"], r["model"]) for r in server.recorded] == [
        (1, "no_recommendation", "opus"), (2, "no_recommendation", "opus")]
    assert any("left to the person" in line for line in lines)


def test_a_recommendation_ends_the_tries(tmp_path):
    server = FakeServer()
    start, procs = _quick(tmp_path)
    watcher.cycle_rulings(server, directory=tmp_path, start=start, log=lambda s: None)
    _drain(procs)
    server.questions["GRPH-9"]["recommended"] = True  # the child called recommend_ruling
    assert watcher.cycle_rulings(server, directory=tmp_path, start=start,
                                 log=lambda s: None) == []
    assert [r["ended"] for r in server.recorded] == ["recommended"] and len(procs) == 1


def test_the_child_holds_the_question_key_and_never_the_watchers(tmp_path, monkeypatch):
    """Acceptance: The child's environment holds the key limited to its question and not the
    watcher's key. Asserted on the WHOLE environment and argv, not on one variable's name."""
    monkeypatch.setenv(watcher.WATCHER_KEY_ENV, WATCHER_KEY)
    monkeypatch.setenv("SOME_TOOL_TOKEN", f"prefix-{WATCHER_KEY}-suffix")
    monkeypatch.setenv("UNRELATED", "kept")
    dump = tmp_path / "seen.json"
    code = ("import json, os, sys; json.dump({'env': dict(os.environ), 'argv': sys.argv}, "
            f"open({str(dump)!r}, 'w'))")
    proc = watcher.spawn_arbiter([sys.executable, "-c", code, "{mcp_config}", "{prompt}"],
                                 tmp_path, "GRPH-9", code="SEAT-CODE", seat_id="",
                                 key=ARBITER_KEY, server="http://gb.invalid",
                                 watcher_key=WATCHER_KEY, model="opus")
    proc.wait(timeout=20)
    seen = json.loads(dump.read_text())
    assert seen["env"][watcher.ARBITER_KEY_ENV] == ARBITER_KEY
    assert not [k for k, v in seen["env"].items() if WATCHER_KEY in v]
    assert not [a for a in seen["argv"] if WATCHER_KEY in a or ARBITER_KEY in a]
    assert seen["env"]["UNRELATED"] == "kept"
    config = watcher._arbiter_files(tmp_path, "GRPH-9")[2].read_text()
    assert ARBITER_KEY in config and WATCHER_KEY not in config
    assert json.loads(config)["mcpServers"]["graphban"]["url"] == "http://gb.invalid/api/mcp"


def test_a_command_line_carrying_the_watchers_key_is_never_started(tmp_path):
    with pytest.raises(OSError, match="watcher's own key"):
        watcher.spawn_arbiter([sys.executable, "-c", "pass", WATCHER_KEY], tmp_path, "GRPH-9",
                              code="S", seat_id="", key=ARBITER_KEY, server="http://x",
                              watcher_key=WATCHER_KEY)
    assert not list(tmp_path.glob("GRPH-9*"))


def test_the_default_command_reaches_only_the_question_config():
    argv = watcher.arbiter_argv([], "GRPH-9", ["claude", "--model", "opus"],
                                seat_file="/s", mcp_config="/c.json")
    assert argv[:6] == ["claude", "--model", "opus", "--strict-mcp-config", "--mcp-config",
                        "/c.json"]
    assert "GRPH-9" in argv[-1] and "/s" in argv[-1] and "recommend_ruling" in argv[-1]


def test_a_box_that_does_not_know_the_setting_starts_nothing_and_says_so_once(tmp_path):
    server, lines, started = FakeServer(known=False), [], []
    for _ in range(3):
        watcher.cycle_rulings(server, directory=tmp_path, log=lines.append,
                              start=lambda w, n: started.append(w))
    assert started == []
    assert sum("does not know the arbiter setting" in line for line in lines) == 1


def test_a_box_that_will_not_mint_a_question_key_starts_nothing_and_says_so_once(tmp_path):
    server = FakeServer(wanted=("GRPH-1", "GRPH-2"))
    lines: list[str] = []
    calls: list[str] = []

    def start(wait, n):
        calls.append(wait)
        raise ArbiterKeyUnsupported("not bound")
    for _ in range(2):
        assert watcher.cycle_rulings(server, directory=tmp_path, start=start,
                                     log=lines.append) == []
    assert calls == ["GRPH-1", "GRPH-1"]  # stops at the first; never tries the next
    assert sum("will not mint a key limited to one question" in line for line in lines) == 1


class _Client:
    def __init__(self, exc=None, reply=None):
        self.exc, self.reply = exc, reply

    def get_arbiter(self, project):
        if self.exc:
            raise self.exc
        return self.reply


def test_the_server_view_reads_an_older_box_as_not_knowing():
    for status in (404, 405):
        view = watcher.ArbiterServerView(_Client(ObservationRefused("x", status=status)))
        assert view.arbiter() is None
    assert watcher.ArbiterServerView(_Client(reply={"project_id": "p"})).arbiter() is None
    with pytest.raises(ObservationRefused):
        watcher.ArbiterServerView(_Client(ObservationRefused("x", status=500))).arbiter()
    got = {"on": True, "wanted": []}
    assert watcher.ArbiterServerView(_Client(reply=got)).arbiter() == got


def test_a_try_the_server_refuses_is_dropped_and_one_that_did_not_land_is_kept(tmp_path):
    rec = watcher._arbiter_files(tmp_path, "GRPH-9")[0]

    class View(FakeServer):
        def __init__(self, exc):
            super().__init__()
            self.exc = exc

        def record(self, **kw):
            raise self.exc
    rec.write_text(json.dumps({"pid": 0, "started": 0, "n": 1, "model": "opus"}))
    watcher.reap_arbiters(View(ObservationRefused("down", status=None)), tmp_path,
                          log=lambda s: None)
    assert rec.exists()
    watcher.reap_arbiters(View(ObservationRefused("no", status=422)), tmp_path,
                          log=lambda s: None)
    assert not rec.exists()


def test_the_client_admits_only_the_bound_arbiter_key_shape():
    ok = {"role": "worker", "arbiter_seat": "seat-1", "question": "GRPH-9"}
    assert client_mod._is_arbiter_key_mint(client_mod.FLEET_KEYS_PATH, ok)
    for wider in ({**ok, "also": ["planner"]}, {**ok, "role": "planner"},
                  {**ok, "question": ""}, {**ok, "arbiter_seat": ""},
                  {**ok, "review_seat": "s", "item": "i"}):
        assert not client_mod._is_arbiter_key_mint(client_mod.FLEET_KEYS_PATH, wider)
    assert not client_mod._is_arbiter_key_mint("/api/fleet/other", ok)
    assert client_mod._is_arbiter_try("/api/projects/core/arbiter/tries")
    assert not client_mod._is_arbiter_try("/api/projects/core/arbiter")
    assert not client_mod._is_arbiter_try("/api/projects/a/b/arbiter/tries")


def test_mint_arbiter_key_drops_a_key_not_bound_to_the_seat(monkeypatch):
    gb = client_mod.Graphban(base_url="http://gb.invalid", api_key=WATCHER_KEY,
                             project_id="core")
    replies = iter([{"plaintext": "gbk_wave", "role": "worker", "roles": []},
                    {"plaintext": ARBITER_KEY, "role": "worker", "roles": [],
                     "arbiter_seat": "seat-1", "question": "GRPH-9"}])
    sent = []
    monkeypatch.setattr(gb, "_post", lambda path, payload, **kw: (sent.append(payload),
                                                                  next(replies))[1])
    with pytest.raises(ArbiterKeyUnsupported):
        gb.mint_arbiter_key(seat="seat-1", question="GRPH-9", wave="w")
    assert gb.mint_arbiter_key(seat="seat-1", question="GRPH-9", wave="w") == ARBITER_KEY
    assert sent[0]["arbiter_seat"] == "seat-1" and sent[0]["question"] == "GRPH-9"
    assert "also" not in sent[0]
