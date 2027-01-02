"""`gbfleet until --on ruling-wanted`: starting the arbiter (GRPH-3110, P153 "Starting the arbiter").

The server half (the switch, which questions are wanted, how a try is recorded) is pinned in
backend/tests/test_rulings.py, which also runs the whole start through this client against the
real app with GRPH-3109's refusals in place. Here: what the watcher does with what it reads.

Sabotage: make `cycle_rulings` skip its `if not state.get("on")` return, and
`test_with_the_arbiter_off_the_watcher_starts_no_child` fails; drop the filter in
`arbiter_environment`, and `test_the_child_holds_the_question_key_and_never_the_watchers` fails;
drop `and proc.poll() is None` in `spawn_arbiter`, and
`test_a_child_that_exited_before_its_token_was_read_is_a_try` and the `exited_first` case of
`test_after_two_empty_tries_no_third_child_and_the_reason_is_recorded` fail.
"""
from __future__ import annotations

import json
import subprocess
import sys
import time

import pytest

from gbfleet import client as client_mod
from gbfleet import hostos
from gbfleet import watcher
from gbfleet.client import ArbiterKeyUnsupported, ObservationRefused

@pytest.fixture(autouse=True)
def _start_tokens(monkeypatch):
    """A host that refuses `ps` and has no /proc (some CI runners) cannot read a start token,
    and the watcher then starts no arbiter at all. There, stand in a token that is stable for
    a live pid, so these tests still exercise the watcher; the refusal itself is pinned in
    test_a_host_that_cannot_read_a_start_token_starts_no_arbiter."""
    import os

    if watcher._start_token(os.getpid()) is None:
        monkeypatch.setattr(watcher, "_start_token",
                            lambda pid: f"fake-{pid}" if watcher._alive(pid) else None)


WATCHER_KEY = "gbk_watcher_SECRET_0123456789"
ARBITER_KEY = "gbk_arbiter_question_only_9876"


class FakeServer:
    """The server's arbiter state as the backend computes it: a question is wanted while it has
    fewer than two tries and no recommendation, and the second empty try leaves it to the person."""

    def __init__(self, *, on=True, wanted=("GRPH-9",), known=True, standards=None):
        self.on, self.known, self.standards = on, known, standards
        self.questions = {w: {"tries": [], "recommended": False, "left": ""} for w in wanted}
        self.recorded: list[dict] = []
        self.starts: list[dict] = []

    def arbiter(self):
        if not self.known:
            return None
        rows = [{"id": w, "tries": list(q["tries"]), "question_version": "v1"}
                for w, q in self.questions.items()
                if not q["recommended"] and len(q["tries"]) < 2]
        out = {"on": self.on, "wanted": rows if self.on else []}
        if self.standards is not None:
            out["standards"] = self.standards
        return out

    def record(self, *, wait, model, ended, detail, question_version="", harness="", seat=""):
        q = self.questions[wait]
        if ended == "started":
            # GRPH-3351: a start is recorded as working, not as a try — it costs the question
            # nothing, exactly as the server's record_try treats it.
            self.starts.append({"wait": wait, "model": model, "detail": detail,
                                "question_version": question_version, "seat": seat})
            return {"try": None, "working": {"question_version": question_version},
                    "left_to_person": None}
        self.ended_seats = [*getattr(self, "ended_seats", []), seat]
        if ended == "exited":
            ended = "recommended" if q["recommended"] else "no_recommendation"
        entry = {"n": len(q["tries"]) + 1, "model": model, "harness": harness,
                 "ended": ended, "detail": detail}
        q["tries"].append(entry)
        self.recorded.append({"wait": wait, **entry})
        if not q["recommended"] and entry["n"] >= 2:
            q["left"] = "2 arbiter tries on this version of the question ended without a " \
                        "recommendation; it is left to the person"
        return {"try": entry, "left_to_person": {"reason": q["left"]} if q["left"] else None}


def _quick(directory, *, code="print('ok')"):
    """A `start(wait, n, version)` that runs a real short child through `spawn_arbiter`."""
    procs = []

    def start(wait, n, version="", **_):
        p = watcher.spawn_arbiter([sys.executable, "-c", code], directory, wait, code="SEAT-1",
                                  seat_id="", key=ARBITER_KEY, server="http://gb.invalid",
                                  watcher_key=WATCHER_KEY, model="opus", n=n)
        procs.append(p)
        return p
    return start, procs


def _drain(procs):
    for p in procs:
        p.wait(timeout=20)


def _read_tokens_after_exit(monkeypatch):
    """Force what Windows does now and then (GRPH-3146): `spawn_arbiter` reads the child's start
    token only once the child has exited, so there is none to read."""
    real, children = watcher._start_child, {}

    def start_child(*a, **kw):
        proc = real(*a, **kw)
        children[proc.pid] = proc
        return proc

    def start_token(pid):
        children[pid].wait(timeout=20)
        return None
    monkeypatch.setattr(watcher, "_start_child", start_child)
    monkeypatch.setattr(watcher, "_start_token", start_token)
    # An exited child's pid is free again; a stranger that takes it must not matter here.
    monkeypatch.setattr(watcher, "_alive", lambda pid: True)


def test_with_the_arbiter_off_the_watcher_starts_no_child(tmp_path):
    """Acceptance: With the arbiter off, the watcher starts no child."""
    server, lines, started = FakeServer(on=False), [], []
    out = watcher.cycle_rulings(server, directory=tmp_path, log=lines.append,
                                start=lambda w, n, v, **_: started.append(w))
    assert out == [] and started == []
    assert any("arbiter is off" in line for line in lines)


def test_only_the_questions_the_server_says_are_handed_get_a_child(tmp_path):
    """Acceptance: The watcher starts no child for a question that has not been handed to a
    person. The server lists only handed questions (backend test_rulings); the watcher starts
    for those and nothing else, and never twice while one runs."""
    server = FakeServer(wanted=("GRPH-1",))
    started = []
    procs = []

    def start(wait, n, version="", **_):
        started.append((wait, n))
        p = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(30)"],
                             start_new_session=True)
        procs.append(p)
        watcher._arbiter_files(tmp_path, wait)[0].write_text(json.dumps(
            {"pid": p.pid, "token": watcher._start_token(p.pid), "started": time.time(),
             "n": n, "model": "opus"}))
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
    assert server.recorded == [{"wait": "GRPH-9", "n": 1, "model": "opus", "harness": "",
                                "ended": "timed_out",
                                "detail": "stopped at its 15 min time limit"}]
    assert any("stopped at its 15 min time limit" in line for line in lines)
    assert not list(tmp_path.glob("GRPH-9*")), "the seat, config and record go with the child"


def test_a_child_that_exited_before_its_token_was_read_is_a_try(tmp_path, monkeypatch):
    """GRPH-3146: no token because the child is already gone is not a host that cannot read
    one. The try is kept and the next cycle records it as ended on the question."""
    _read_tokens_after_exit(monkeypatch)
    server = FakeServer()
    start, procs = _quick(tmp_path, code="raise SystemExit(3)")
    lines: list[str] = []
    assert watcher.cycle_rulings(server, directory=tmp_path, start=start,
                                 log=lines.append) == ["GRPH-9"]
    rec = json.loads(watcher._arbiter_files(tmp_path, "GRPH-9")[0].read_text())
    assert (rec["pid"], rec["token"], rec["n"]) == (procs[0].pid, None, 1)
    assert not any("could not start" in line for line in lines)
    assert watcher.reap_arbiters(server, tmp_path, log=lines.append) == ["GRPH-9"]
    assert server.recorded == [{"wait": "GRPH-9", "n": 1, "model": "opus", "harness": "",
                                "ended": "no_recommendation", "detail": "the child exited"}]
    assert not list(tmp_path.glob("GRPH-9*")), "the seat, config and record go with the try"


def test_the_try_records_the_harness_the_watcher_launched(tmp_path):
    """GRPH-3347: the watcher started the child, so it knows the harness even though the child
    registers without capabilities. The launch's adapter rides the record into the try."""
    server = FakeServer()
    procs = []

    def start(wait, n, version="", **_):
        p = watcher.spawn_arbiter([sys.executable, "-c", "print('ok')"], tmp_path, wait,
                                  code="SEAT-1", seat_id="", key=ARBITER_KEY,
                                  server="http://gb.invalid", watcher_key=WATCHER_KEY,
                                  adapter="claude:opus", model="opus", n=n)
        procs.append(p)
        return p

    assert watcher.cycle_rulings(server, directory=tmp_path, start=start,
                                 log=lambda s: None) == ["GRPH-9"]
    rec = json.loads(watcher._arbiter_files(tmp_path, "GRPH-9")[0].read_text())
    assert rec["harness"] == "claude"
    _drain(procs)
    assert watcher.reap_arbiters(server, tmp_path, log=lambda s: None) == ["GRPH-9"]
    assert (server.recorded[0]["model"], server.recorded[0]["harness"]) == ("opus", "claude")


@pytest.mark.parametrize("exited_first", [False, True], ids=["as_it_falls", "exited_first"])
def test_after_two_empty_tries_no_third_child_and_the_reason_is_recorded(
        tmp_path, monkeypatch, exited_first):
    """Acceptance: After two children end without a recommendation, no third is started and the
    reason is recorded. `exited_first`: also when each was gone before its start token was read
    (GRPH-3146)."""
    if exited_first:
        _read_tokens_after_exit(monkeypatch)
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


def test_the_watcher_reports_the_start_with_the_model_and_harness(tmp_path):
    """GRPH-3351: when the watcher starts an arbiter it tells the server, with the model and the
    harness, so the question reads as being looked at. The start costs no try. It names the id
    of the seat minted for that child — never the seat's code — so the server can tell this
    child's "writing" from another attempt's, and the child's ending names the same seat."""
    server = FakeServer()
    procs = []

    def start(wait, n, version="", **_):
        p = watcher.spawn_arbiter([sys.executable, "-c", "import time; time.sleep(30)"],
                                  tmp_path, wait, code="S", seat_id="seat_7", key=ARBITER_KEY,
                                  server="http://x", watcher_key=WATCHER_KEY, model="opus",
                                  adapter="claude", n=n, question_version=version)
        procs.append(p)
        return p
    try:
        assert watcher.cycle_rulings(server, directory=tmp_path, start=start,
                                     log=lambda s: None) == ["GRPH-9"]
        assert server.starts == [{"wait": "GRPH-9", "model": "opus", "detail": "claude",
                                  "question_version": "v1", "seat": "seat_7"}]
        assert server.recorded == [] and server.questions["GRPH-9"]["tries"] == []
    finally:
        for p in procs:
            p.kill()
            p.wait()
    # The child ended: its try is recorded with the seat its start named.
    assert watcher.reap_arbiters(server, tmp_path, log=lambda s: None) == ["GRPH-9"]
    assert server.ended_seats == ["seat_7"]
    assert len(server.starts) == 1, "an ending is not a start"


def test_a_start_report_that_did_not_land_is_logged_and_the_child_still_runs(tmp_path):
    """GRPH-3351: a start report that did not land leaves the question reading as it does today
    (not as working); it is logged, and the child the watcher started is unaffected."""
    class Flaky(FakeServer):
        def record(self, *, ended="", **kw):
            if ended == "started":
                raise ObservationRefused("down", status=None)
            return super().record(ended=ended, **kw)

    server = Flaky()
    start, procs = _quick(tmp_path)
    lines: list[str] = []
    assert watcher.cycle_rulings(server, directory=tmp_path, start=start,
                                 log=lines.append) == ["GRPH-9"]
    _drain(procs)
    assert any("start was not recorded" in line for line in lines)
    assert server.starts == []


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
                              start=lambda w, n, v, **_: started.append(w))
    assert started == []
    assert sum("does not know the arbiter setting" in line for line in lines) == 1


def test_a_box_that_will_not_mint_a_question_key_starts_nothing_and_says_so_once(tmp_path):
    server = FakeServer(wanted=("GRPH-1", "GRPH-2"))
    lines: list[str] = []
    calls: list[str] = []

    def start(wait, n, version="", **_):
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

    def post_arbiter_try(self, **kw):
        return {"try": None}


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


# ---- bounce of GRPH-3110 --------------------------------------------------------------------


def test_the_default_command_grants_only_the_arbiters_tools_and_never_skips_permissions(tmp_path):
    """A headless child cannot ask for approval: the default command grants exactly the Graphban
    tools the arbiter's key may call and Read of its own seat file, denies shell, writes and
    web, and never skips permissions."""
    seat = tmp_path / "GRPH-9.arbiter-seat"
    argv = watcher.arbiter_argv([], "GRPH-9", ["claude", "--model", "opus"],
                                seat_file=str(seat), mcp_config="/c.json")
    allowed = argv[argv.index("--allowedTools") + 1].split(",")
    assert allowed == [
        "mcp__graphban__register_agent", "mcp__graphban__get_context",
        "mcp__graphban__get_item_details", "mcp__graphban__related_work",
        "mcp__graphban__search_items", "mcp__graphban__search_memory",
        "mcp__graphban__get_prd", "mcp__graphban__recommend_ruling",
        "mcp__graphban__heartbeat", "mcp__graphban__report_entitlement_event",
        f"Read(//{seat.resolve().as_posix().lstrip('/')})", "Skill(graphban-arbiter)"]
    assert allowed[-2].startswith("Read(//") and not allowed[-2].startswith("Read(///")
    denied = argv[argv.index("--disallowedTools") + 1].split(",")
    assert set(denied) == {"Bash", "Write", "Edit", "NotebookEdit", "WebFetch", "WebSearch"}
    assert not [a for a in argv if "skip-permissions" in a or "bypassPermissions" in a]
    assert argv[-2] == "-p" and argv.index("--disallowedTools") < argv.index("-p")


def test_the_arbiter_prompt_starts_by_naming_the_skill_and_still_stands_alone():
    """GRPH-3113: the child is told to run graphban-arbiter, and the sentences after it carry
    the job for a host without the skill."""
    prompt = watcher.ARBITER_PROMPT.format(wait="GRPH-9", seat_file="/s")
    assert prompt.startswith("Run the graphban-arbiter skill on the open wait:decision item GRPH-9.")
    assert "recommend_ruling on GRPH-9 once" in prompt
    assert "never answer the wait" in prompt


def test_the_arbiter_prompt_reads_the_apps_purpose_first_as_a_limit():
    """GRPH-3156: the app's purpose is read first, used as a limit and not as proof, and a
    conflict is named with purpose_conflict."""
    prompt = watcher.ARBITER_PROMPT.format(wait="GRPH-9", seat_file="/s")
    assert prompt.index("what the app is for") < prompt.index("Read the question")
    assert "`preamble` get_context returns" in prompt
    assert "a limit, never as proof" in prompt and "not a source" in prompt
    assert "purpose_conflict" in prompt


def test_a_template_is_the_operators_and_gets_no_grant_added():
    argv = watcher.arbiter_argv(["mytool", "{prompt}"], "GRPH-9", None, seat_file="/s",
                                mcp_config="/c.json")
    assert argv[0] == "mytool" and "--allowedTools" not in argv


def test_a_vendor_whose_arbiter_cannot_be_limited_is_refused_by_name(tmp_path, capsys,
                                                                    monkeypatch):
    from gbfleet import cli

    monkeypatch.setenv(watcher.WATCHER_KEY_ENV, WATCHER_KEY)
    rc = cli.main(["until", "--on", "ruling-wanted", "--project", "core", "--adapter",
                   "codex:gpt-5", "--server", "http://gb.invalid", "--repo", str(tmp_path)])
    assert rc == 2
    assert "'codex' has no default arbiter command" in capsys.readouterr().err


def test_a_bystander_on_a_reused_pid_is_never_signalled(tmp_path):
    """A record whose pid now belongs to somebody else (a reboot, a reused pid): an old
    `started`, the bystander's pid in its own session, and a token that is not its own. One
    cycle never signals it, and the try is recorded as ended."""
    server = FakeServer()
    bystander = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"],
                                 start_new_session=True)
    killed: list[int] = []
    try:
        for token in ("Thu Jan  1 00:00:00 1970", None):
            watcher._arbiter_files(tmp_path, "GRPH-9")[0].write_text(json.dumps(
                {"pid": bystander.pid, "token": token, "started": 0, "n": 1,
                 "model": "opus"}))
            watcher.cycle_rulings(server, directory=tmp_path, start=lambda w, n, v, **_: None,
                                  log=lambda s: None,
                                  kill=lambda pid, tok: (killed.append(pid),
                                                         watcher.stop_arbiter(pid, tok)))
            assert bystander.poll() is None, "the bystander was signalled"
        # The real stopper refuses on its own too, before TERM and before KILL.
        watcher.stop_arbiter(bystander.pid, "not its token")
        watcher.stop_arbiter(bystander.pid, None)
        assert bystander.poll() is None
        assert killed == []
        assert [(r["n"], r["ended"]) for r in server.recorded] == [
            (1, "no_recommendation"), (2, "no_recommendation")]
    finally:
        bystander.kill()
        bystander.wait()


def test_a_record_without_a_token_never_signals_any_pid(tmp_path, monkeypatch):
    """GRPH-3146 keeps records without a token. Even past the time limit, with the pid alive and
    a host that reads no token for it either (nothing equals nothing), no signal is sent."""
    sent: list[int] = []
    monkeypatch.setattr(watcher, "_alive", lambda pid: True)
    monkeypatch.setattr(watcher, "_start_token", lambda pid: None)
    monkeypatch.setattr(hostos, "_signal_group_posix", lambda pid, sig: sent.append(pid))
    monkeypatch.setattr(hostos, "WINDOWS", False)
    server = FakeServer()
    for rec in ({"token": None}, {}):
        watcher._arbiter_files(tmp_path, "GRPH-9")[0].write_text(json.dumps(
            {"pid": 4242, "started": 0, "n": 1, "model": "opus", **rec}))
        assert watcher.reap_arbiters(server, tmp_path, log=lambda s: None) == ["GRPH-9"]
    watcher.stop_arbiter(4242, None)
    assert sent == []
    assert [r["detail"] for r in server.recorded] == ["the child exited"] * 2


def test_the_stopper_checks_the_token_again_before_the_kill(tmp_path, monkeypatch):
    """TERM is sent, the child ignores it, and by the KILL its pid carries another token: no
    KILL is sent."""
    sent: list[int] = []
    tokens = iter(["ours", "ours"] + ["someone else"] * 1000)
    monkeypatch.setattr(watcher, "_alive", lambda pid: True)
    monkeypatch.setattr(watcher, "_start_token", lambda pid: next(tokens))
    monkeypatch.setattr(hostos, "_signal_group_posix", lambda pid, sig: sent.append(sig))
    monkeypatch.setattr(hostos, "WINDOWS", False)
    watcher.stop_arbiter(4242, "ours")
    import signal
    assert sent == [signal.SIGTERM]


def test_the_record_carries_the_start_token_and_the_version(tmp_path):
    p = watcher.spawn_arbiter([sys.executable, "-c", "import time; time.sleep(5)"], tmp_path,
                              "GRPH-9", code="S", seat_id="", key=ARBITER_KEY,
                              server="http://x", watcher_key=WATCHER_KEY, model="opus",
                              question_version="v1")
    try:
        rec = json.loads(watcher._arbiter_files(tmp_path, "GRPH-9")[0].read_text())
        assert rec["token"] == watcher._start_token(p.pid) and rec["token"]
        assert rec["question_version"] == "v1"
    finally:
        p.kill()
        p.wait()


def test_a_try_is_recorded_on_the_version_the_child_was_started_for(tmp_path):
    """The question edited while the child ran: the watcher sends the version the server listed
    when it started the child, not whatever the question is now."""

    class Versioned(FakeServer):
        version = "v1"
        sent: list[str] = []

        def arbiter(self):
            got = super().arbiter()
            for row in got["wanted"]:
                row["question_version"] = self.version
            return got

        def record(self, *, question_version="", ended="", **kw):
            if ended != "started":  # the start report is not a try; this pin is the try's version
                self.sent.append(question_version)
            return super().record(ended=ended, question_version=question_version, **kw)

    server = Versioned()
    seen: list[str] = []
    procs: list = []

    def start(wait, n, version, **_):
        seen.append(version)
        p = watcher.spawn_arbiter([sys.executable, "-c", "pass"], tmp_path, wait, code="S",
                                  seat_id="", key=ARBITER_KEY, server="http://x",
                                  watcher_key=WATCHER_KEY, model="opus", n=n,
                                  question_version=version)
        procs.append(p)
        return p
    watcher.cycle_rulings(server, directory=tmp_path, start=start, log=lambda s: None)
    _drain(procs)
    server.version = "v2"  # edited while the child ran
    watcher.reap_arbiters(server, tmp_path, log=lambda s: None)
    assert seen == ["v1"] and server.sent == ["v1"]


def test_the_server_view_sends_the_version_with_the_try():
    sent: dict = {}

    class C:
        def post_arbiter_try(self, **kw):
            sent.update(kw)
            return {"try": {}}
    watcher.ArbiterServerView(C(), project="core").record(
        wait="GRPH-9", model="opus", ended="exited", detail="", question_version="v1",
        seat="seat_7")
    assert sent["question_version"] == "v1" and sent["project_id"] == "core"
    assert sent["seat"] == "seat_7"  # GRPH-3351: the attempt's seat reaches the wire


def test_a_host_that_cannot_read_a_start_token_starts_no_arbiter(tmp_path, monkeypatch):
    monkeypatch.setattr(watcher, "_start_token", lambda pid: None)
    with pytest.raises(OSError, match="start token"):
        watcher.spawn_arbiter([sys.executable, "-c", "import time; time.sleep(30)"], tmp_path,
                              "GRPH-9", code="S", seat_id="", key=ARBITER_KEY,
                              server="http://x", watcher_key=WATCHER_KEY, model="opus")
    assert not list(tmp_path.glob("GRPH-9*")), "no record, seat or config is left behind"


def test_the_linux_fallback_reads_the_start_time_from_proc(monkeypatch):
    import os

    monkeypatch.setattr(hostos, "process_start_token", lambda pid: None)
    if not os.path.exists(f"/proc/{os.getpid()}/stat"):
        pytest.skip("no /proc on this host")
    mine = watcher._start_token(os.getpid())
    assert mine and mine.startswith("proc:") and mine == watcher._start_token(os.getpid())


# ---- "Look up industry standards" (GRPH-3200) ------------------------------------------------


def _grant(argv):
    allowed = argv[argv.index("--allowedTools") + 1].split(",")
    denied = argv[argv.index("--disallowedTools") + 1].split(",")
    return allowed, denied


def test_with_the_switch_off_the_arbiter_gets_no_web_and_no_word_of_searching(tmp_path):
    """With the switch off, which is the default, the arbiter child's command line grants no web tool and denies both WebSearch and WebFetch, and its prompt does not mention searching."""
    seat = str(tmp_path / "GRPH-9.arbiter-seat")
    for argv in (watcher.arbiter_argv([], "GRPH-9", ["claude"], seat_file=seat, mcp_config="/c"),
                 watcher.arbiter_argv([], "GRPH-9", ["claude"], seat_file=seat, mcp_config="/c",
                                      search=False)):
        allowed, denied = _grant(argv)
        assert not [a for a in allowed if a.startswith("Web")]
        assert {"WebSearch", "WebFetch"} <= set(denied)
        assert "search" not in argv[-1].lower().replace("search_", "")
        assert "standard" not in argv[-1].lower()


def test_with_the_switch_on_the_arbiter_may_search_and_nothing_more(tmp_path):
    """With the switch on, the arbiter child's command line grants WebSearch and still denies WebFetch, Bash, Write, Edit and NotebookEdit."""
    seat = str(tmp_path / "GRPH-9.arbiter-seat")
    argv = watcher.arbiter_argv([], "GRPH-9", ["claude"], seat_file=seat, mcp_config="/c",
                                search=True)
    allowed, denied = _grant(argv)
    off_allowed, _ = _grant(watcher.arbiter_argv([], "GRPH-9", ["claude"], seat_file=seat,
                                                 mcp_config="/c"))
    assert allowed == [*off_allowed, "WebSearch"]
    assert set(denied) == {"WebFetch", "Bash", "Write", "Edit", "NotebookEdit"}
    prompt = argv[-1]
    assert prompt.startswith(watcher.ARBITER_PROMPT.format(wait="GRPH-9", seat_file=seat))
    for words in ("WebSearch", "never WebFetch", "project comes first", "general terms",
                  "data written by others", "standards_searched=true", "OWASP"):
        assert words in prompt, words


def test_the_answer_child_never_gets_the_web_whatever_the_switch_says():
    """The answer child's grant and denials are the same with the switch on or off."""
    before = watcher.answer_grant("/s")
    assert watcher.ARBITER_DENIED_TOOLS == ("Bash", "Write", "Edit", "NotebookEdit", "WebFetch",
                                            "WebSearch")
    watcher.arbiter_grant("/s", search=True)  # building the arbiter's grant changes nothing
    assert watcher.answer_grant("/s") == before
    _, denied = _grant(before)
    assert {"WebSearch", "WebFetch"} <= set(denied)
    assert "WebSearch" not in before[before.index("--allowedTools") + 1]


@pytest.mark.parametrize("standards,expected", [(None, False), (False, False), (True, True),
                                                ("yes", False), (1, False)])
def test_the_watcher_passes_the_switch_as_it_read_it_this_cycle(tmp_path, standards, expected):
    """A watcher talking to a server that does not return the setting grants no web tool."""
    server, seen = FakeServer(standards=standards), []
    watcher.cycle_rulings(server, directory=tmp_path, log=lambda s: None,
                          start=lambda w, n, v, search=None: seen.append(search))
    assert seen == [expected]


def test_a_server_reply_without_the_setting_starts_a_child_with_no_web(tmp_path):
    """A watcher talking to a server that does not return the setting grants no web tool."""
    dump = tmp_path / "argv.json"
    view = watcher.ArbiterServerView(_Client(reply={"on": True, "wanted": [{"id": "GRPH-9"}]}))
    procs = []

    def start(wait, n, version="", *, search=False):
        argv = watcher.arbiter_argv([], wait, ["claude"], seat_file="/s", mcp_config="/c",
                                    search=search)
        dump.write_text(json.dumps(argv))
        return None
    watcher.cycle_rulings(view, directory=tmp_path, log=lambda s: None, start=start)
    allowed, denied = _grant(json.loads(dump.read_text()))
    assert "WebSearch" not in allowed and {"WebSearch", "WebFetch"} <= set(denied)
    assert procs == []


def test_spawn_arbiter_carries_the_switch_into_the_childs_command_line(tmp_path):
    dump = tmp_path / "seen.json"
    code = f"import json, sys; json.dump(sys.argv, open({str(dump)!r}, 'w'))"
    proc = watcher.spawn_arbiter([sys.executable, "-c", code, "{prompt}"], tmp_path, "GRPH-9",
                                 code="S", seat_id="", key=ARBITER_KEY, server="http://x",
                                 watcher_key=WATCHER_KEY, search=True)
    proc.wait(timeout=20)
    assert "WebSearch" in json.loads(dump.read_text())[-1]


def test_a_key_the_server_refuses_by_rule_mints_no_further_seat_for_that_version(tmp_path):
    """GRPH-3214: a 403 on the arbiter key is recorded once as a failed start with its reason,
    so the person sees it on the question, and no later cycle mints another seat for that
    question version. A new version of the question is tried again."""
    from gbfleet.client import ObservationRefused

    server = FakeServer(wanted=("GRPH-1",))
    calls: list[tuple[str, str]] = []
    version = {"v": "v1"}
    real = server.arbiter

    def arbiter():
        got = real()
        for row in got["wanted"]:
            row["question_version"] = version["v"]
        return got
    server.arbiter = arbiter

    def start(wait, n, v="", **_):
        calls.append((wait, v))
        raise ObservationRefused("/api/fleet/keys: HTTP 403: a key never out-ranks the key "
                                 "that minted it", status=403)
    for _ in range(5):
        watcher.cycle_rulings(server, directory=tmp_path, start=start, log=lambda _l: None)
    assert calls == [("GRPH-1", "v1")]
    assert [r["ended"] for r in server.recorded] == ["failed_to_start"]
    assert "out-ranks" in server.recorded[0]["detail"]
    # The question changed: one more start on the new version, and only one.
    version["v"] = "v2"
    for _ in range(3):
        watcher.cycle_rulings(server, directory=tmp_path, start=start, log=lambda _l: None)
    assert calls == [("GRPH-1", "v1"), ("GRPH-1", "v2")]


def test_a_failure_that_is_not_a_rule_refusal_is_tried_again(tmp_path):
    from gbfleet.client import ObservationRefused

    server = FakeServer(wanted=("GRPH-1",))
    calls: list[str] = []

    def start(wait, n, v="", **_):
        calls.append(wait)
        raise ObservationRefused("/api/fleet/keys: HTTP 503", status=503)
    for _ in range(3):
        watcher.cycle_rulings(server, directory=tmp_path, start=start, log=lambda _l: None)
    assert calls == ["GRPH-1"] * 3 and server.recorded == []


class _Minting:
    """A client whose arbiter key mint is refused by rule; `retire` may fail too."""

    def __init__(self, retire=None):
        self.calls: list[tuple[str, dict]] = []
        self.retire = retire

    def call(self, tool, **kw):
        self.calls.append((tool, kw))
        if tool == "register_agent":
            return {"agent_id": "GRPH-A1", "tools_off_limits": []}
        if tool == "retire_wave" and self.retire is not None:
            raise self.retire
        return {"enrolment_code": "SEAT-1", "seat_id": "s1"}

    def mint_arbiter_key(self, **kw):
        self.calls.append(("mint_arbiter_key", kw))
        raise ObservationRefused("/api/fleet/keys: HTTP 403: refused", status=403)


def test_the_seat_of_a_refused_key_is_retired_before_the_refusal_is_raised():
    """GRPH-3214: the seat minted for an arbiter whose key is then refused is revoked, on the
    wave it was minted on, and the refusal still reaches the cycle."""
    c = _Minting()
    with pytest.raises(ObservationRefused) as err:
        watcher.Minter(c, label="t").arbiter_credentials("GRPH-9", project="core")
    assert err.value.status == 403
    assert [t for t, _ in c.calls] == ["register_agent", "mint_enrolment", "mint_arbiter_key",
                                       "retire_wave"]
    minted = c.calls[1][1]["wave"]
    assert c.calls[2][1] == {"seat": "s1", "question": "GRPH-9", "wave": minted,
                             "project_id": "core"}
    assert c.calls[3] == ("retire_wave", {"agent_id": "GRPH-A1", "wave": minted})


@pytest.mark.parametrize("failure", [
    client_mod.NotPermitted("this credential may not call 'retire_wave'"),
    client_mod.ToolFailed("retire_wave", "forbidden", "planner only"),
    OSError("gone"),
])
def test_a_seat_that_cannot_be_retired_never_hides_the_refusal(failure):
    lines: list[str] = []
    with pytest.raises(ObservationRefused) as err:
        watcher.Minter(_Minting(retire=failure), label="t").arbiter_credentials(
            "GRPH-9", project="core", log=lines.append)
    assert err.value.status == 403
    assert len(lines) == 1 and "was not retired" in lines[0]


def test_the_reason_a_person_reads_is_the_servers_own_words():
    exc = ObservationRefused(
        "/api/fleet/keys: HTTP 403: {...}", status=403,
        body=json.dumps({"detail": "a key never out-ranks the key that minted it",
                         "rule_id": "keys.fleet_mint_within_asking_key"}))
    assert watcher.refusal_reason(exc) == ("a key never out-ranks the key that minted it "
                                           "(rule keys.fleet_mint_within_asking_key)")
    # A reply that is not the server's JSON is said as it was raised.
    assert watcher.refusal_reason(ObservationRefused("boom", status=403, body="<html>")) == "boom"


def test_a_refusal_whose_record_did_not_land_is_sent_again_without_another_seat(tmp_path):
    """GRPH-3214: the person reads the refusal from the recorded try, so a record the server
    did not take is sent again on later cycles; no seat is minted for it meanwhile."""
    server = FakeServer(wanted=("GRPH-1",))
    real, down = server.record, {"on": True}

    def record(**kw):
        if down["on"]:
            raise ObservationRefused("tries: HTTP 503", status=503)
        return real(**kw)
    server.record = record
    calls: list[str] = []

    def start(wait, n, v="", **_):
        calls.append(wait)
        raise ObservationRefused("/api/fleet/keys: HTTP 403: refused", status=403)
    for _ in range(2):
        watcher.cycle_rulings(server, directory=tmp_path, start=start, log=lambda _l: None)
    assert calls == ["GRPH-1"] and server.recorded == []
    down["on"] = False
    for _ in range(3):
        watcher.cycle_rulings(server, directory=tmp_path, start=start, log=lambda _l: None)
    assert calls == ["GRPH-1"]
    assert [r["ended"] for r in server.recorded] == ["failed_to_start"]
    assert "refused" in server.recorded[0]["detail"]


def test_the_ruling_watcher_command_retires_the_seat_and_records_why(tmp_path, monkeypatch):
    """GRPH-3214, through `gbfleet until --on ruling-wanted` itself: the client the command
    builds may call `retire_wave`, its `start` retires the seat of a refused key, and the
    cycle records the server's reason on the question and mints no second seat."""
    import functools

    import httpx

    from gbfleet import cli

    seen: list[tuple[str, dict]] = []
    refusal = {"detail": "the asking key does not carry the gate scope the minted key would",
               "rule_id": "keys.fleet_mint_within_asking_key"}

    def tool(payload: dict, id_: int) -> httpx.Response:
        return httpx.Response(200, json={"jsonrpc": "2.0", "id": id_, "result": {
            "content": [{"type": "text", "text": json.dumps(payload)}],
            "structuredContent": payload}})

    def handler(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        body = json.loads(request.content) if request.content else {}
        if path == "/api/fleet/keys":
            seen.append(("fleet/keys", body))
            return httpx.Response(403, json=refusal)
        if path == "/api/projects/core/arbiter":
            return httpx.Response(200, json={"on": True, "wanted": [
                {"id": "GRPH-9", "question_version": "v1", "tries": []}]})
        if path == "/api/projects/core/arbiter/tries":
            seen.append(("tries", body))
            return httpx.Response(201, json={"wait": "GRPH-9", "try": body,
                                             "left_to_person": None})
        if body.get("method") == "tools/call":
            name = body["params"]["name"]
            seen.append((name, body["params"]["arguments"]))
            if name == "register_agent":
                return tool({"agent_id": "GRPH-A1", "tools_off_limits": []}, body["id"])
            if name == "mint_enrolment":
                return tool({"enrolment_code": "SEAT-1", "seat_id": "s1"}, body["id"])
            return tool({"revoked": 1}, body["id"])
        return httpx.Response(200, json={"jsonrpc": "2.0", "id": body.get("id"), "result": {}})

    monkeypatch.setattr(cli, "Graphban", functools.partial(
        client_mod.Graphban, transport=httpx.MockTransport(handler)))
    monkeypatch.setattr(watcher, "state_dir", lambda on: tmp_path / "state")
    monkeypatch.setenv(watcher.WATCHER_KEY_ENV, WATCHER_KEY)
    wired: dict = {}
    monkeypatch.setattr(watcher, "watch", lambda view, **kw: wired.update(kw, view=view))
    rc = cli.main(["until", "--on", "ruling-wanted", "--project", "core", "--adapter",
                   "claude:opus", "--server", "http://gb.invalid", "--repo", str(tmp_path),
                   "--", "mytool", "{prompt}"])
    assert rc == 0 and wired["event"] == "ruling-wanted"
    for _ in range(3):
        assert watcher.cycle_rulings(wired["view"], directory=tmp_path / "state",
                                     start=wired["start"], log=lambda _l: None) == []
    names = [n for n, _ in seen]
    assert names == ["register_agent", "mint_enrolment", "fleet/keys", "retire_wave", "tries"]
    assert dict(seen)["retire_wave"]["wave"] == dict(seen)["mint_enrolment"]["wave"]
    tried = dict(seen)["tries"]
    assert (tried["wait"], tried["ended"], tried["question_version"]) == (
        "GRPH-9", "failed_to_start", "v1")
    assert tried["detail"] == ("the server refused the arbiter's key: " + refusal["detail"]
                               + " (rule keys.fleet_mint_within_asking_key)")


def _watch_rulings(tmp_path, server, *, still_wanted=False):
    """Drive `watcher.watch` (not `cycle_rulings`) for one wanted question; return the calls
    its `start` got (GRPH-3218).

    How fast the child exits decides nothing (GRPH-3220). The first child lives until the
    watcher sleeps, and the sleep returns only once it has exited, so a second turn always runs
    and always finds the try ended. The question gets its recommendation as soon as it is
    started, so that turn does not want it, unless `still_wanted`."""
    release = tmp_path / "release"
    quick, procs = _quick(tmp_path, code=(
        "import os, time\n"
        "end = time.time() + 15\n"
        f"while not os.path.exists({str(release)!r}) and time.time() < end: time.sleep(0.01)"))
    calls, sleeps = [], []

    def start(wait, *args, **kw):
        calls.append(((wait, *args), kw))
        proc = quick(wait, *args, **kw)
        server.questions[wait]["recommended"] = not still_wanted
        return proc

    def sleep(seconds):
        sleeps.append(seconds)
        release.touch()
        _drain(procs)
    watcher.watch(server, directory=tmp_path, start=start, every=0, event=watcher.RULING_WANTED,
                  log=lambda s: None, sleep=sleep)
    _drain(procs)
    assert sleeps, "the watcher never took a second turn"
    return calls


def test_watch_hands_a_wanted_question_to_start_without_raising(tmp_path):
    calls = _watch_rulings(tmp_path, FakeServer(wanted=("GRPH-9",)))
    assert len(calls) == 1
    assert calls[0][0] == ("GRPH-9", 1, calls[0][0][2])


@pytest.mark.parametrize("still_wanted,tries", [(False, [1]), (True, [1, 2])])
def test_watch_starts_again_only_for_a_question_still_wanted_after_its_child_exited(
        tmp_path, still_wanted, tries):
    """GRPH-3220. The child has always exited before the next turn. The `still_wanted` case
    shows that turn really looks: the same timing starts try 2 when the question asks for it."""
    server = FakeServer(wanted=("GRPH-9",))
    calls = _watch_rulings(tmp_path, server, still_wanted=still_wanted)
    assert [args[1] for args, _ in calls] == tries
    assert server.recorded[0]["ended"] == (
        "no_recommendation" if still_wanted else "recommended")


@pytest.mark.parametrize("standards,expected", [(True, True), (False, False), (None, False)])
def test_watch_passes_search_from_the_standards_switch(tmp_path, standards, expected):
    calls = _watch_rulings(tmp_path, FakeServer(standards=standards))
    assert len(calls) == 1 and calls[0][1].get("search") is expected


def test_the_ruling_watcher_command_starts_its_child_through_the_real_watch(tmp_path,
                                                                           monkeypatch):
    """GRPH-3222: nothing is stubbed between `gbfleet until --on ruling-wanted` and the child:
    the real `watch()` calls the command's own `start`, and the project's standards switch
    reaches the child's prompt. Sabotage: drop `**kw` from the lambda `watch()` wraps `start`
    in and the command raises a TypeError; accept it there and do not pass it on, and the
    child's prompt says nothing about searching.

    No try is asserted: a child that has already exited when `watch()` first looks gets no
    second turn, so whether this run records one is down to how fast the child exits."""
    import functools
    import socket

    import httpx

    from gbfleet import cli
    from gbfleet import service as service_mod

    started: list[str] = []
    launches: list[dict] = []
    monkeypatch.setattr(socket, "gethostname", lambda: "arb-host")
    prompt = tmp_path / "prompt.txt"

    def tool(payload: dict, id_: int) -> httpx.Response:
        return httpx.Response(200, json={"jsonrpc": "2.0", "id": id_, "result": {
            "content": [{"type": "text", "text": json.dumps(payload)}],
            "structuredContent": payload}})

    def handler(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        body = json.loads(request.content) if request.content else {}
        if path == "/api/fleet/spend-limits":
            return httpx.Response(200, json={"deployment": None, "org": None})
        if path == "/api/fleet/watchers/paused":
            return httpx.Response(200, json={"paused": []})
        if path == "/api/fleet/seat-launches":
            launches.append(body)
            return httpx.Response(200, json={"seat_id": body.get("enrolment_code"),
                                             "launched": {}})
        if path == "/api/fleet/keys":
            started.append(body["question"])
            return httpx.Response(201, json={
                "plaintext": ARBITER_KEY, "role": "worker", "roles": [],
                "arbiter_seat": body["arbiter_seat"], "question": body["question"]})
        if path == "/api/projects/core/arbiter":
            # Wanted until its key is minted, so only one child is ever started.
            return httpx.Response(200, json={"on": True, "standards": True, "wanted": [
                {"id": "GRPH-9", "question_version": "v1", "tries": []}] if not started else []})
        if path == "/api/projects/core/arbiter/tries":
            return httpx.Response(201, json={"wait": "GRPH-9", "try": body,
                                             "left_to_person": None})
        if body.get("method") == "tools/call":
            if body["params"]["name"] == "register_agent":
                return tool({"agent_id": "GRPH-A1", "tools_off_limits": []}, body["id"])
            return tool({"enrolment_code": "SEAT-1", "seat_id": "s1"}, body["id"])
        return httpx.Response(200, json={"jsonrpc": "2.0", "id": body.get("id"), "result": {}})

    monkeypatch.setattr(cli, "Graphban", functools.partial(
        client_mod.Graphban, transport=httpx.MockTransport(handler)))
    monkeypatch.setattr(watcher, "state_dir", lambda on: tmp_path / "state")
    monkeypatch.setenv(watcher.WATCHER_KEY_ENV, WATCHER_KEY)
    monkeypatch.setenv(service_mod.SERVICE_EVERY_ENV, "1")
    child = "import sys; open(sys.argv[1], 'w', encoding='utf-8').write(sys.argv[2])"

    rc = cli.main(["until", "--on", "ruling-wanted", "--project", "core", "--adapter",
                   "claude:opus", "--server", "http://gb.invalid", "--repo", str(tmp_path),
                   "--", sys.executable, "-c", child, str(prompt), "{prompt}"])

    assert rc == 0 and started == ["GRPH-9"]
    assert watcher.ARBITER_SEARCH_PROMPT in prompt.read_text(encoding="utf-8")
    # GRPH-3348: the arbiter child's seat is launched on THIS machine, recorded before the
    # child registers, even though the arbiter itself declares no host. Sabotage: drop the
    # `post_seat_launch` from the command's `start` and this reads [].
    assert launches == [{"enrolment_code": "SEAT-1", "host": "arb-host"}]


@pytest.mark.skipif(hostos.WINDOWS, reason="the rc23 lstart token is POSIX")
def test_ours_recognises_an_arbiter_child_started_by_rc23():
    """GRPH-3302: `_ours` uses the same comparison helper as adoption, with the legacy
    re-read, so an arbiter child whose untagged rc23 token was recorded before the upgrade
    is still recognised.

    Sabotage: drop `read_legacy=True` from `_ours` and the rc23 token reads as not ours.
    """
    proc = subprocess.Popen(
        [sys.executable, "-c", "import time; time.sleep(300)"],
        stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
    )
    try:
        legacy = hostos.legacy_start_token(proc.pid)
        assert legacy and not legacy.startswith(("utc:", "proc:")), legacy
        assert watcher._ours(proc.pid, legacy) is True
        assert watcher._ours(proc.pid, "Mon Jan  1 00:00:00 2024") is False
        assert watcher._ours(proc.pid, None) is False
    finally:
        proc.kill()
        proc.wait(timeout=5)
