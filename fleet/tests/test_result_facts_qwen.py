"""GRPH-982 — the child's own record was written and never read.

**Accept:** `result_facts` parses qwen's `-o json` stream for its token usage and the model
that ANSWERED; a truncated or absent stream yields `{}` rather than zeros; and a model nobody
asked for is reported as a substitution in both the wave JSON and the operator summary.

**What went wrong.** The mechanism already existed — PRD-38 D3's `result_facts` — and only
`gbagent` implemented it. So a qwen wave reported `tokens: 0, unreported: N` while the numbers
sat in `stdout.log`. Across 1489 real children:

  * **436,054,029 tokens** unreported. One child alone spent 12,170,125.
  * `init.model` said `qwen3.7-plus` 1488 times and `qwen3.8-max` once, while every measured
    cell in the preference matrix is filed under `alibaba` + model `""` — so 123 cells could
    not tell two models of one vendor apart.

And the requested model is not the answer: `-m bogus-name` runs the configured default with no
warning anywhere. Measured on 0.23.0:

    -m qwen3.8-max                 ->  init.model = "qwen3.8-max"
    -m definitely-not-a-model-zzz  ->  init.model = "qwen3.7-plus"

Recording the request as measurement is worse than recording nothing: it puts a confident wrong
number in the matrix instead of a gap.
"""
from __future__ import annotations

import dataclasses
import io
import json
import os
import time
from pathlib import Path

from gbfleet import adapters
from gbfleet.cli import report
from gbfleet.spawn import Child
from gbfleet.supervisor import Limits, Wave, watch_tick
from gbfleet.until import Report


class _Dead:
    def __init__(self, code: int = 0) -> None:
        self._code = code

    def poll(self) -> int | None:
        return self._code


class _Quiet:
    """The least client `watch_tick` will accept. Nothing here is under test — the reading is
    off the child's own log, not off the server."""

    def fleet_status(self) -> dict:
        return {"agents": []}

    def post_attempt(self, **payload):
        return None

    def call(self, tool, **args):
        return {}


def _stream(*, model: str = "qwen3.8-max", tokens_in: int = 951247,
            tokens_out: int = 409, turns: int = 15) -> str:
    return json.dumps([
        {"type": "system", "subtype": "init", "model": model, "session_id": "s"},
        {"type": "result", "subtype": "success", "num_turns": turns,
         "usage": {"input_tokens": tokens_in, "output_tokens": tokens_out,
                   "total_tokens": tokens_in + tokens_out}},
    ])


# ---- the reading -------------------------------------------------------------------------

def test_the_tokens_are_read_out_of_the_stream():
    """THE 436M. Every one of those tokens was on disk while its wave reported zero."""
    got = adapters.result_facts("qwen-code", _stream())

    assert got["tokens_in"] == 951247
    assert got["tokens_out"] == 409
    assert got["turns_used"] == 15


def test_the_model_that_answered_is_read_not_the_one_requested():
    """`result_facts` sees only the stream, so it cannot report a request even by accident —
    which is the property that makes it trustworthy for the matrix."""
    assert adapters.result_facts("qwen-code", _stream(model="qwen3.7-plus"))["model"] \
        == "qwen3.7-plus"


def test_an_absent_stream_is_not_zero():
    """`{}` leaves the ledger's fields NULL, which renders as "not reported". A zero would say
    the run was free — the absence-reads-as-clean shape, in the one table whose purpose is to
    be checkable."""
    assert adapters.result_facts("qwen-code", "") == {}
    assert adapters.result_facts("qwen-code", "   ") == {}


def test_a_truncated_stream_is_not_zero():
    """69 of 1567 real logs were truncated — children killed mid-write. Half a JSON array is
    not a measurement of anything."""
    assert adapters.result_facts("qwen-code", _stream()[:60]) == {}


def test_a_stream_that_is_not_an_array_is_refused():
    """The vendor could change shape. Guessing at a new one would put invented numbers in the
    ledger, so an unrecognised shape reports nothing."""
    assert adapters.result_facts("qwen-code", '{"usage": {"input_tokens": 5}}') == {}


def test_an_unmeasured_vendor_still_reports_nothing():
    """The control: adding qwen must not make every adapter claim numbers it cannot read."""
    assert adapters.result_facts("claude", _stream()) == {}


def test_the_last_usage_record_wins():
    """A resumed run describes the same attempt twice and the later record is the one that
    finished — the rule gbagent's reader already states, kept identical here."""
    events = json.loads(_stream(tokens_in=1))
    events.append({"type": "result", "usage": {"input_tokens": 99, "output_tokens": 1}})

    assert adapters.result_facts("qwen-code", json.dumps(events))["tokens_in"] == 99


# ---- the substitution, and its two call sites ---------------------------------------------

def test_only_two_known_and_different_models_are_a_substitution():
    """The polarity, against the real predicate. My first version of this test asserted a
    tautology about its own local variables and reached none of the code — so the decision was
    extracted into `substitution` for the test to address.

    "We could not read the stream" is not "it ran something else", and reporting it as one
    would manufacture a finding out of an absence, which is the defect this item belongs to."""
    from gbfleet.supervisor import substitution

    assert substitution("qwen3.8-max", "qwen3.7-plus") == ("qwen3.8-max", "qwen3.7-plus")

    assert substitution("qwen3.8-max", "qwen3.8-max") is None, "agreement"
    assert substitution("", "qwen3.7-plus") is None, "no request to break"
    assert substitution("qwen3.8-max", "") is None, "the stream said nothing"
    assert substitution(None, None) is None
    assert Wave().substituted == {}, "present and empty by default"


def test_the_json_report_always_carries_the_key():
    """Empty is "none observed", not "not checked". The GRPH-987 bounce was exactly this claim
    going unpinned one layer up, so it is pinned here before anyone asks."""
    assert Report(ok=True, reason="idle", exit=0, wave=Wave()).as_json()["substituted"] == {}
    assert Report(ok=True, reason="idle", exit=0, wave=None).as_json()["substituted"] == {}

    wave = Wave()
    wave.substituted = {"gb/w-1": ("qwen3.8-max", "qwen3.7-plus")}
    got = Report(ok=True, reason="idle", exit=0, wave=wave).as_json()["substituted"]
    assert got == {"gb/w-1": ["qwen3.8-max", "qwen3.7-plus"]}


def test_the_operator_summary_names_both_models_and_who_owns_the_cell():
    """CALL-side. The JSON being right does not help whoever is watching the terminal, and the
    actionable part is which model the measurement belongs to."""
    wave = Wave()
    wave.substituted = {"gb/w-1": ("qwen3.8-max", "qwen3.7-plus")}
    out = io.StringIO()

    report(wave, out=out)
    text = out.getvalue()

    assert "SUBSTITUTED gb/w-1" in text
    assert "qwen3.8-max" in text and "qwen3.7-plus" in text
    assert "belongs to qwen3.7-plus" in text


def test_the_summary_is_silent_on_a_clean_wave():
    """The other half — without it the test above could be satisfied by a line that always
    prints, and a standing "SUBSTITUTED: none" trains an operator to skip the line."""
    out = io.StringIO()
    report(Wave(), out=out)

    assert "SUBSTITUTED" not in out.getvalue()


# ---- the WIRING, which the PR #904 bounce found had no test at all -----------------------
#
# The reviewer ran four mutations at the call sites and every one stayed green, because
# `substitution` and `cli.report` were tested as units and nothing exercised the path between
# spawn and the wave:
#
#   M1  delete the parser call in _report_exits    -> 5 red, all older gbagent tests
#   M2  facts.setdefault("model", child.model)     -> 101 passed  <- bullet 4's exact concern
#   M3  drop model=launch.model from Child(...)    -> 101 passed
#   M4  substitution(child.model, child.model)     -> 101 passed
#
# M2 is the one that matters: an unreadable stream would silently record the REQUESTED model,
# which is the confident wrong number the item exists to prevent, shipping green.
#
# The fixture is a REAL stream, trimmed from p43-qwen-906's stdout.log — its init event names
# qwen3.7-plus and its result carries 185,200 tokens. The synthetic two-event version could not
# have caught a parser that tripped over the assistant/user events real runs interleave.

FIXTURE = Path(__file__).parent / "fixtures" / "qwen_stdout.json"


def _qwen_child(log_dir: Path, *, model: str, stream: str | None) -> Child:
    """An exited qwen-code child whose stdout.log holds `stream` (None writes no file)."""
    log_dir.mkdir(parents=True, exist_ok=True)
    if stream is not None:
        (log_dir / "stdout.log").write_text(stream)
    return Child(adapter="qwen-code", worktree=Path("/tmp/wt"), branch="gb/q-1", base="",
                 seat_path=Path("/tmp/seat.json"), process=_Dead(0),
                 started_at=time.monotonic() - 30, log_dir=log_dir,
                 binary_version="0.23.0", seat_id=None, model=model)


def test_a_real_stream_reaches_the_wave_and_names_the_substitution(tmp_path: Path):
    """(a) from the bounce. Asked for qwen3.8-max; the recorded stream says qwen3.7-plus, which
    is what 1488 of 1489 real children actually ran."""
    wave = Wave()
    child = _qwen_child(tmp_path / "logs", model="qwen3.8-max", stream=FIXTURE.read_text())

    watch_tick(wave, [child], Limits(), _Quiet(), debug=False)

    assert wave.spend["gb/q-1"]["model"] == "qwen3.7-plus"
    assert wave.spend["gb/q-1"]["tokens_in"] == 184566
    assert wave.substituted["gb/q-1"] == ("qwen3.8-max", "qwen3.7-plus")


def test_an_unreadable_stream_records_no_model_and_no_substitution(tmp_path: Path):
    """(b), and THE ONE THAT KILLS M2. With `facts.setdefault("model", child.model)` the wave
    would record qwen3.8-max — a model that never ran — from a stream nobody could read. A gap
    is the correct output; a confident wrong number is the defect."""
    wave = Wave()
    child = _qwen_child(tmp_path / "logs", model="qwen3.8-max",
                        stream=FIXTURE.read_text()[:120])  # truncated mid-array

    watch_tick(wave, [child], Limits(), _Quiet(), debug=False)

    assert "model" not in wave.spend.get("gb/q-1", {})
    assert "gb/q-1" not in wave.substituted


def test_no_stream_at_all_records_no_model_and_no_substitution(tmp_path: Path):
    """The other absence: a child killed before it wrote anything. 9 of 1567 real logs were
    empty, so this is the ordinary case rather than a corner."""
    wave = Wave()
    child = _qwen_child(tmp_path / "logs", model="qwen3.8-max", stream=None)

    watch_tick(wave, [child], Limits(), _Quiet(), debug=False)

    assert "model" not in wave.spend.get("gb/q-1", {})
    assert "gb/q-1" not in wave.substituted


def test_a_stream_naming_the_model_that_was_asked_for_is_no_substitution(tmp_path: Path):
    """The control, and it kills M4 (`substitution(child.model, child.model)`): agreement must
    record nothing, or every wave would report a substitution against itself."""
    wave = Wave()
    stream = FIXTURE.read_text().replace("qwen3.7-plus", "qwen3.8-max")
    child = _qwen_child(tmp_path / "logs", model="qwen3.8-max", stream=stream)

    watch_tick(wave, [child], Limits(), _Quiet(), debug=False)

    assert wave.spend["gb/q-1"]["model"] == "qwen3.8-max"
    assert "gb/q-1" not in wave.substituted


def test_spawn_carries_the_requested_model_onto_the_child():
    """(c), which kills M3. Without `model=launch.model` the child's request is always "", so
    `substitution` can never fire in a real wave however correct it is in isolation."""
    import inspect

    from gbfleet import spawn as spawn_mod

    src = inspect.getsource(spawn_mod.spawn)
    assert "model=launch.model" in src, "the launch's model is not carried onto the Child"
    # And the field exists to be carried into.
    assert "model" in {f.name for f in dataclasses.fields(Child)}


# ---- the ledger, when the stream was killed before it could say (GRPH-2715) --------------
#
# Measured: attempt at_4960aa2bfbd9, qwen4-max, stopped by the wall clock. The stream was
# empty. The chat file named session add95376-8853-44aa-8f17-010604501268, and the ledger
# held 62 rows summing to input 4,638,696 and output 21,787. The box recorded NULL.

_SESSION = "add95376-8853-44aa-8f17-010604501268"
_LEDGER_IN = 4_638_696
_LEDGER_OUT = 21_787


class _Posts(_Quiet):
    def __init__(self) -> None:
        self.posts: list[dict] = []

    def post_attempt(self, **payload):
        self.posts.append(payload)
        return {"id": "at-1"}


def _plant(root: Path, worktree: Path, sessions: list[tuple[str, float]],
          rows: list[dict] | None) -> None:
    """A Qwen runtime: chat files dated in the window, and the usage rows those sessions own."""
    from gbfleet.adapters.qwen_code import project_key

    chats = root / "projects" / project_key(str(worktree)) / "chats"
    chats.mkdir(parents=True)
    for session, mtime in sessions:
        path = chats / f"{session}.jsonl"
        path.write_text("{}\n")
        os.utime(path, (mtime, mtime))
    # A sidecar Qwen writes beside the chat. It is not a second session.
    side = chats / f"{_SESSION}.ledger.jsonl"
    side.write_text("{}\n")
    os.utime(side, (time.time(), time.time()))
    if rows is None:
        return
    usage = root / "usage"
    usage.mkdir(parents=True, exist_ok=True)
    (usage / "token-usage-2026-12.jsonl").write_text(
        "".join(json.dumps(row) + "\n" for row in rows))


def _rows(session: str = _SESSION) -> list[dict]:
    """Two real rows that sum to the measured incident, plus a bool row that must not count."""
    return [
        {"sessionId": session, "timestamp": "2026-12-21T15:00:00Z", "model": "other",
         "inputTokens": True, "outputTokens": False, "cachedTokens": 4_518_648,
         "thoughtsTokens": 9},
        {"sessionId": session, "timestamp": "2026-12-21T15:30:00Z", "model": "qwen3.7-plus",
         "inputTokens": 1_000_000, "outputTokens": 10_000, "cachedTokens": 900_000},
        {"sessionId": session, "timestamp": "2026-12-21T16:50:00Z", "model": "qwen4-max",
         "inputTokens": 3_638_696, "outputTokens": 11_787, "cachedTokens": 3_618_648},
        {"sessionId": "someone-else", "timestamp": "2026-12-21T16:59:00Z", "model": "qwen4-max",
         "inputTokens": 50, "outputTokens": 50},
    ]


def _held(log_dir: Path, worktree: Path, *, model: str, stream: str | None,
          seat_id: str = "enr-wall") -> Child:
    log_dir.mkdir(parents=True, exist_ok=True)
    if stream is not None:
        (log_dir / "stdout.log").write_text(stream)
    return Child(adapter="qwen-code", worktree=worktree, branch="gb/q-wall", base="",
                 seat_path=Path("/tmp/seat.json"), process=_Dead(0),
                 started_at=time.monotonic() - 600, log_dir=log_dir,
                 binary_version="0.23.0", seat_id=seat_id, model=model)


def test_an_empty_stream_sums_the_one_session_the_worktree_wrote(tmp_path, monkeypatch):
    """The wall-clock kill. The stream is empty; the ledger has the calls. The reap posts
    the sum and says the source was the ledger. Dropping that call in `_report_exits`
    leaves the post with no tokens, and this fails."""
    monkeypatch.setenv("QWEN_RUNTIME_DIR", str(tmp_path / "runtime"))
    worktree = tmp_path / "watch-prd-approved-GRPH-P134-2-bounce"
    when = time.time() - 60
    _plant(tmp_path / "runtime", worktree, [(_SESSION, when)], _rows())
    client = _Posts()
    wave = Wave()
    child = _held(tmp_path / "logs", worktree, model="qwen4-max", stream="")

    watch_tick(wave, [child], Limits(), client, debug=False)

    assert len(client.posts) == 1
    posted = client.posts[0]
    assert posted["tokens_in"] == _LEDGER_IN
    assert posted["tokens_out"] == _LEDGER_OUT
    assert posted["token_source"] == "ledger"
    assert posted["model"] == "qwen4-max"
    assert posted["served_model"] == "qwen4-max"
    assert "ledger:" not in (posted.get("exit_meaning") or "")
    assert wave.spend["gb/q-wall"]["tokens_in"] == _LEDGER_IN
    assert wave.spend["gb/q-wall"]["token_source"] == "ledger"


def test_no_session_in_the_window_stays_null_and_names_the_reason(tmp_path, monkeypatch):
    """Nothing written during the attempt. Recording zero would say the run was free."""
    monkeypatch.setenv("QWEN_RUNTIME_DIR", str(tmp_path / "runtime"))
    worktree = tmp_path / "wt-none"
    _plant(tmp_path / "runtime", worktree, [(_SESSION, time.time() - 10_000)], _rows())
    client = _Posts()

    watch_tick(Wave(), [_held(tmp_path / "logs", worktree, model="qwen4-max", stream=None)],
               Limits(), client, debug=False)

    posted = client.posts[0]
    assert "tokens_in" not in posted and "tokens_out" not in posted
    assert "token_source" not in posted
    assert posted["exit_meaning"].endswith("ledger: no session")


def test_two_sessions_in_the_window_stay_null_and_name_the_count(tmp_path, monkeypatch):
    """Two chats in the window. Picking one would attribute the other's spend."""
    monkeypatch.setenv("QWEN_RUNTIME_DIR", str(tmp_path / "runtime"))
    worktree = tmp_path / "wt-two"
    when = time.time() - 60
    _plant(tmp_path / "runtime", worktree,
           [(_SESSION, when), ("bbbbbbbb-8853-44aa-8f17-010604501268", when)], _rows())
    client = _Posts()

    watch_tick(Wave(), [_held(tmp_path / "logs", worktree, model="qwen4-max", stream="")],
               Limits(), client, debug=False)

    posted = client.posts[0]
    assert "tokens_in" not in posted and "tokens_out" not in posted
    assert posted["exit_meaning"].endswith("ledger: 2 sessions match")


def test_a_session_with_no_numeric_rows_is_not_recorded_as_zero(tmp_path, monkeypatch):
    """The session is named and its rows are not counts. Zero would be a measurement."""
    monkeypatch.setenv("QWEN_RUNTIME_DIR", str(tmp_path / "runtime"))
    worktree = tmp_path / "wt-blank"
    _plant(tmp_path / "runtime", worktree, [(_SESSION, time.time() - 30)], [
        {"sessionId": _SESSION, "timestamp": "2026-12-21T16:00:00Z", "model": "qwen4-max",
         "inputTokens": True, "outputTokens": "nope"},
    ])
    client = _Posts()

    watch_tick(Wave(), [_held(tmp_path / "logs", worktree, model="qwen4-max", stream="")],
               Limits(), client, debug=False)

    posted = client.posts[0]
    assert "tokens_in" not in posted and "tokens_out" not in posted
    assert posted["exit_meaning"].endswith("ledger: no rows")


def test_a_stream_that_carries_usage_wins_over_the_ledger(tmp_path, monkeypatch):
    """The stream's numbers are the measurement. The ledger is the gap-filler, not a second
    opinion that replaces a record we could already read."""
    monkeypatch.setenv("QWEN_RUNTIME_DIR", str(tmp_path / "runtime"))
    worktree = tmp_path / "wt-stream"
    _plant(tmp_path / "runtime", worktree, [(_SESSION, time.time() - 30)], _rows())
    client = _Posts()
    stream = _stream(model="qwen3.8-max", tokens_in=10, tokens_out=2)

    watch_tick(Wave(), [_held(tmp_path / "logs", worktree, model="qwen3.8-max", stream=stream)],
               Limits(), client, debug=False)

    posted = client.posts[0]
    assert posted["tokens_in"] == 10
    assert posted["tokens_out"] == 2
    assert posted["token_source"] == "stream"
    assert posted["model"] == "qwen3.8-max"
    assert "ledger:" not in (posted.get("exit_meaning") or "")


def test_the_project_key_replaces_every_character_qwen_does(monkeypatch):
    """Qwen's `sanitizeCwd`: every character outside ASCII `A-Z`, `a-z` and `0-9` becomes `-`.

    Measured off the installed binary on macOS, where `/Users/alex/.grok/x` is
    `-Users-alex--grok-x`. On Windows Qwen lowercases the cwd first
    (QwenLM/qwen-code#1768) so `E:\\Work` and `e:\\work` share one projects
    directory. Both branches are asserted here; the host's `os.name` is not
    the contract.
    """
    from gbfleet.adapters import qwen_code

    monkeypatch.setattr(qwen_code.os, "name", "posix")
    assert qwen_code.project_key("/Users/alex/.grok/x") == "-Users-alex--grok-x"
    monkeypatch.setattr(qwen_code.os, "name", "nt")
    assert qwen_code.project_key("/Users/alex/.grok/x") == "-users-alex--grok-x"


def _attempts_file(path: Path, rows: list[dict]) -> None:
    path.write_text("".join(json.dumps(row) + "\n" for row in rows) + "\n")


def test_qwen_ledger_fills_a_fixture_and_names_what_it_could_not(tmp_path, monkeypatch, capsys):
    """The command, against a fixture ledger. One session is posted. The ambiguous rows
    are printed and not posted, including as zero."""
    from gbfleet.cli import main

    runtime = tmp_path / "home"
    one = tmp_path / "wt-one"
    two = tmp_path / "wt-two"
    none = tmp_path / "wt-none"
    now = time.time()
    _plant(runtime, one, [(_SESSION, now - 30)], _rows())
    _plant(runtime, two, [(_SESSION, now - 30), ("second-session", now - 30)], None)
    _plant(runtime, none, [], None)
    inside = {"started": now - 120, "ended": now - 10, "adapter": "qwen-code"}
    path = tmp_path / "attempts.jsonl"
    _attempts_file(path, [
        {"enrolment_id": "enr-one", "worktree": str(one), **inside},
        {"enrolment_id": "enr-two", "worktree": str(two), **inside},
        {"enrolment_id": "enr-none", "worktree": str(none), **inside},
        {"enrolment_id": "enr-old", "worktree": str(one), "adapter": "qwen-code",
         "started": now - 10 * 86400 - 100, "ended": now - 10 * 86400},
        {"enrolment_id": "enr-claude", "worktree": str(one), **inside, "adapter": "claude"},
        {"id": "no-seat", "worktree": str(one), **inside},
        {"enrolment_id": "enr-bare", **inside},
    ])
    posts: list[dict] = []

    def _land(self, **payload):
        posts.append(payload)
        return {"id": "at"}

    monkeypatch.setenv("GBFLEET_API_KEY", "test-key")
    monkeypatch.setattr("gbfleet.client.Graphban.post_attempt", _land)

    code = main(["qwen-ledger", "--days", "7", "--attempts", str(path),
                 "--home", str(runtime), "--server", "http://127.0.0.1:9"])
    text = capsys.readouterr().out

    assert code == 0
    assert posts == [{
        "enrolment_id": "enr-one", "adapter": "qwen-code",
        "tokens_in": _LEDGER_IN, "tokens_out": _LEDGER_OUT,
        "token_source": "ledger", "served_model": "qwen4-max",
        "backfill": True,
    }]
    assert f"filled enr-one: tokens_in={_LEDGER_IN} tokens_out={_LEDGER_OUT} model=qwen4-max source=ledger" in text
    assert "could not enr-two: ledger: 2 sessions match" in text
    assert "could not enr-none: ledger: no session" in text
    assert "skipped enr-old: outside the last 7 days" in text
    assert "skipped enr-claude: not qwen-code" in text
    assert "could not no-seat: no enrolment" in text
    assert "could not enr-bare: no worktree" in text


def test_qwen_ledger_says_when_the_post_did_not_land(tmp_path, monkeypatch, capsys):
    from gbfleet.cli import main

    runtime = tmp_path / "home"
    worktree = tmp_path / "wt"
    now = time.time()
    _plant(runtime, worktree, [(_SESSION, now - 30)], _rows())
    path = tmp_path / "attempts.jsonl"
    _attempts_file(path, [{
        "enrolment_id": "enr-one", "worktree": str(worktree), "adapter": "qwen-code",
        "started": now - 120, "ended": now - 10,
    }])
    monkeypatch.setenv("GBFLEET_API_KEY", "test-key")
    monkeypatch.setattr("gbfleet.client.Graphban.post_attempt", lambda self, **payload: None)

    code = main(["qwen-ledger", "--days", "7", "--attempts", str(path),
                 "--home", str(runtime), "--server", "http://127.0.0.1:9"])

    assert code == 1
    assert "could not enr-one: the attempt post did not land" in capsys.readouterr().out


def test_qwen_ledger_refuses_a_list_it_cannot_read_and_a_bad_window(tmp_path, capsys):
    from gbfleet.cli import main

    assert main(["qwen-ledger", "--days", "0"]) == 2
    bad = tmp_path / "bad.jsonl"
    bad.write_text("{not json}\n")
    assert main(["qwen-ledger", "--attempts", str(bad)]) == 2
    err = capsys.readouterr().err
    assert "--days must be at least 1" in err
    assert "not JSON" in err
