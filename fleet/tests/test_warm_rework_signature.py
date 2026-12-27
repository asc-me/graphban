"""GRPH-2450 (P125 Warm rework, part 9) — each adapter names its exact "context full" signature.

Each resume-capable adapter module names the one thing it treats as "context full"
(`CONTEXT_FULL`), and the fixtures here are what its CLI printed when that happened:

- `claude_context_full.json` — claude 2.1.340, one turn larger than the model's window.
- `claude_context_full_resume.json` — the same session resumed with a one-line turn.
- `codex_context_full.jsonl` — codex 0.174.0, one turn over the model's window.

Any other failure of a resume, an unknown or changed error included, is "session gone".
Both outcomes start a fresh child with the notes of every earlier attempt, so a misread
signal costs only the warm context.

The drain is driven through `_spawn_one` with `test_warm_rework`'s stand-in, and the two
real adapters through a real child that prints the measured output and exits unregistered.

Sabotage, each run and restored:

- `warm.decide` always fresh: `test_the_same_rework_resumes_when_none_of_the_three_holds`
  fails.
- `ClaudeCode.context_full` / `Codex.context_full` return "": the signature tests, the exit
  post test and the real-child test fail.
- `warm.resume_failed` always `SESSION_GONE`, or always `CONTEXT_FULL`: the drain tests fail.
- `_spawn_one` without its second `start()`: every failed-resume test fails.
"""
from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace

import pytest

from gbfleet import adapters, warm
from gbfleet.adapters import claude as claude_mod
from gbfleet.adapters import codex as codex_mod
from gbfleet.seat import Seat
from gbfleet.spawn import Launch, NeverRegistered, VendorLimit, await_registration, spawn
from gbfleet.supervisor import _report_exits
from tests.test_warm_rework import NOTES, REASON, SESSION, _Drain, _rework, fake  # noqa: F401

FIXTURES = Path(__file__).parent / "fixtures"
CLAUDE_FULL = (FIXTURES / "claude_context_full.json").read_text(encoding="utf-8")
CLAUDE_FULL_RESUMED = (FIXTURES / "claude_context_full_resume.json").read_text(encoding="utf-8")
CLAUDE_OK = (FIXTURES / "claude_result.json").read_text(encoding="utf-8")
CODEX_FULL = (FIXTURES / "codex_context_full.jsonl").read_text(encoding="utf-8")

CODEX_SAID = ("Codex ran out of room in the model's context window. Start a new thread or "
              "clear earlier history before retrying.")
CODEX_OK = ('{"type":"thread.started","thread_id":"01a270f1-4863-7e72-847d-9b9e0e363494"}\n'
            '{"type":"turn.started"}\n'
            '{"type":"turn.completed","usage":{"input_tokens":5,"output_tokens":1}}\n')

#: What each CLI printed for a session it does not hold (measured, GRPH-2447).
CLAUDE_GONE = f"No conversation found with session ID: {SESSION}"
CODEX_GONE = ("Error: thread/resume: thread/resume failed: no rollout found for thread id "
              f"{SESSION}")
#: Codex's OTHER size error: a turn over its own character cap. Not a full thread.
CODEX_TOO_LARGE = (
    "Error: turn/start: turn/start failed: Input exceeds the maximum length of 1048576 "
    'characters. (code -32602), data: {"input_error_code":"input_too_large",'
    '"max_chars":1048576,"actual_chars":1600061}')

#: Every resume-capable adapter, with its module and what its CLI printed when full.
SIGNATURES = {"claude": (claude_mod, CLAUDE_FULL), "codex": (codex_mod, CODEX_FULL)}

#: Resume-capable adapters with NO measured "context full" signal (GRPH-2787). grok 1.0.116
#: resumes by id, and no grok log on the measuring host shows a full window: its exit-1
#: error objects are the API's 403 refusal and the background-wait timeout, neither of which
#: is a full context. The resume cap is its only limit, and its `context_full` matches nothing.
NO_SIGNATURE = {"grok"}


# ---- each adapter names one signature ---------------------------------------------------------

def test_every_resume_capable_adapter_names_a_signature_pinned_here():
    """A new adapter that can resume has to name its signature here, or say it has none."""
    capable = {name for name, impl in adapters.ADAPTERS.items()
               if getattr(impl, "resumes", False)}
    assert capable == set(SIGNATURES) | NO_SIGNATURE
    for name, (module, measured) in SIGNATURES.items():
        assert isinstance(module.CONTEXT_FULL, str) and module.CONTEXT_FULL
        assert module.CONTEXT_FULL in measured, "the name is in what the CLI printed"
        assert adapters.context_full(name, measured, "")
    # An adapter with no such signal matches nothing, whatever it is shown.
    everything = CLAUDE_FULL + CODEX_FULL
    for name in (set(adapters.ADAPTERS) - capable) | NO_SIGNATURE:
        assert adapters.context_full(name, everything, everything) == ""


def _claude(**changes) -> str:
    """The measured resume record with fields changed; None removes one."""
    record = {**json.loads(CLAUDE_FULL_RESUMED), **changes}
    return json.dumps({k: v for k, v in record.items() if v is not None})


def test_claude_context_full_is_the_exit_records_terminal_reason():
    assert claude_mod.CONTEXT_FULL == "prompt_too_long"
    for measured in (CLAUDE_FULL, CLAUDE_FULL_RESUMED):
        record = json.loads(measured)
        assert record["terminal_reason"] == claude_mod.CONTEXT_FULL
        assert record["is_error"] is True and record["total_cost_usd"] == 0
    assert adapters.context_full("claude", CLAUDE_FULL_RESUMED, "") == "Prompt is too long"
    first = adapters.context_full("claude", CLAUDE_FULL, "")
    assert first.startswith("Prompt is too long · the request is ~1162802 tokens")
    # The field decides, not the words: a record that says nothing still reads as full.
    assert (adapters.context_full("claude", _claude(result=""), "")
            == "terminal_reason: prompt_too_long")
    # Other lines printed beside the record do not hide it.
    assert adapters.context_full("claude", f"a warning line\n{CLAUDE_FULL_RESUMED}", "noise")


@pytest.mark.parametrize("stdout, stderr", [
    (CLAUDE_OK, ""),
    ("", ""),
    # The words without the field: a child's own last message, or an older CLI's record.
    (_claude(terminal_reason="completed"), ""),
    (_claude(terminal_reason=None), ""),
    # The CLI's other terminal reasons, the two that read like a context limit included.
    (_claude(terminal_reason="blocking_limit"), ""),
    (_claude(terminal_reason="rapid_refill_breaker"), ""),
    (_claude(terminal_reason="max_turns"), ""),
    (_claude(terminal_reason="api_error"), ""),
    (_claude(terminal_reason="PROMPT_TOO_LONG"), ""),
    # The field outside the exit record, and the words outside any record.
    ('{"type":"system","terminal_reason":"prompt_too_long"}', ""),
    ("Prompt is too long", "Prompt is too long"),
    ('"terminal_reason":"prompt_too_long"', '"terminal_reason":"prompt_too_long"'),
    ("", CLAUDE_GONE),
    # The record on stderr is not the exit record.
    ("", CLAUDE_FULL_RESUMED),
])
def test_claude_reads_nothing_else_as_context_full(stdout, stderr):
    assert adapters.context_full("claude", stdout, stderr) == ""


def _event(kind: str, message: object) -> str:
    if kind == "turn.failed":
        return json.dumps({"type": kind, "error": {"message": message}})
    return json.dumps({"type": kind, "message": message})


def test_codex_context_full_is_its_failure_events_message():
    assert codex_mod.CONTEXT_FULL == "Codex ran out of room in the model's context window."
    assert CODEX_SAID.startswith(codex_mod.CONTEXT_FULL)
    events = [json.loads(line) for line in CODEX_FULL.splitlines()]
    assert [e["type"] for e in events] == ["thread.started", "turn.started", "error",
                                           "turn.failed"]
    assert events[2]["message"] == CODEX_SAID == events[3]["error"]["message"]
    assert adapters.context_full("codex", CODEX_FULL, "") == CODEX_SAID
    # Either failure event alone is the signature, on either stream.
    for kind in ("error", "turn.failed"):
        assert adapters.context_full("codex", _event(kind, CODEX_SAID), "") == CODEX_SAID
        assert adapters.context_full("codex", "", _event(kind, CODEX_SAID)) == CODEX_SAID
    # The sentence is the signature; the advice after it may change.
    reworded = codex_mod.CONTEXT_FULL + " Run /compact."
    assert adapters.context_full("codex", _event("error", reworded), "") == reworded


@pytest.mark.parametrize("stdout, stderr", [
    (CODEX_OK, ""),
    ("", ""),
    # The sentence somewhere a failure is not reported: the model's message, a command's
    # output (a child that printed this adapter's source), a bare line.
    (json.dumps({"type": "item.completed",
                 "item": {"type": "agent_message", "text": CODEX_SAID}}), ""),
    (json.dumps({"type": "item.completed",
                 "item": {"type": "command_execution", "aggregated_output": CODEX_SAID}}), ""),
    (CODEX_SAID, CODEX_SAID),
    # A failure event that says something else, a changed wording included.
    (_event("error", "You've hit your usage limit. Try again at 4:05 PM."), ""),
    (_event("turn.failed", "stream disconnected before completion"), ""),
    (_event("error", "Codex ran out of space in the model's context window."), ""),
    (_event("error", "context window exceeded"), ""),
    (_event("error", "Error: " + CODEX_SAID), ""),
    (_event("error", 7), ""),
    # The two measured failures that are not a full thread.
    ("", CODEX_TOO_LARGE),
    ("", CODEX_GONE),
])
def test_codex_reads_nothing_else_as_context_full(stdout, stderr):
    assert adapters.context_full("codex", stdout, stderr) == ""


# ---- the signature reaches the ledger at a child's exit ---------------------------------------

@pytest.mark.parametrize("adapter, full, fine", [
    ("claude", CLAUDE_FULL_RESUMED, CLAUDE_OK),
    ("codex", CODEX_FULL, CODEX_OK),
])
def test_a_real_adapters_signature_is_posted_as_context_full_at_exit(adapter, full, fine):
    """The call, not only the reader: the exit post carries `context_full` for the measured
    output and omits it for an ordinary exit, so the next rework starts fresh."""
    posts: list[dict] = []
    client = SimpleNamespace(post_attempt=lambda **payload: posts.append(payload))

    def child(stdout: str):
        return SimpleNamespace(
            running=False, reported=False, process=SimpleNamespace(poll=lambda: 1),
            stdout_text=lambda: stdout, tail=lambda *a, **k: "", adapter=adapter,
            seat_id="seat-1", binary_version="", started_at=0.0, turn_budget=None,
            diff_shape=None, stopped_because=None, model="", branch="gb/w-3")

    _report_exits([child(full)], client)
    _report_exits([child(fine)], client)
    assert posts[0]["context_full"] is True and posts[0]["session_id"]
    assert "context_full" not in posts[1] and posts[1]["session_id"]


# ---- the three things that start a fresh child with every note --------------------------------

def test_the_same_rework_resumes_when_none_of_the_three_holds(tmp_path, monkeypatch, fake):
    """The control for the tests below: one earlier resume, a session the adapter holds and
    no context signal. Sabotage: always start fresh, and this fails."""
    drain = _Drain(tmp_path, monkeypatch)
    drain.spawn(_rework(resumes=1))

    assert fake.calls == [(SESSION, tmp_path)]
    (launch,), (turn,) = drain.launches, drain.turns
    assert launch.argv[-2:] == ["--resume", SESSION]
    assert REASON in turn and not any(note in turn for note in NOTES)
    assert drain.named("warm_fresh") == [] and drain.named("warm_resume_failed") == []


@pytest.mark.parametrize("drain_kw, session, resumed_first, why", [
    # The adapter reports the session gone: claude's measured line, off a failed resume.
    ({"gone": True}, {}, True, "treated as gone"),
    # A third resume on one item.
    ({}, {"resumes": 2}, False, "already resumed 2 times"),
    # A full context: recorded at the builder's exit, or reported by the resume itself.
    ({}, {"context_full": True}, False, "context is full"),
    ({"gone": "error: CONTEXT WINDOW EXCEEDED"}, {}, True, "context is full"),
], ids=["session-gone", "third-resume", "context-full-at-exit", "context-full-on-resume"])
def test_session_gone_a_third_resume_and_a_full_context_each_start_fresh_with_every_note(
        tmp_path, monkeypatch, fake, drain_kw, session, resumed_first, why):
    """Acceptance 1. Each of the three ends in ONE running child that is fresh, and its
    instruction carries the notes of every earlier attempt, not only the last."""
    drain = _Drain(tmp_path, monkeypatch, **drain_kw)
    drain.spawn(_rework(**session))

    assert len(drain.launches) == (2 if resumed_first else 1)
    assert fake.calls == ([(SESSION, tmp_path)] if resumed_first else [])
    fresh, turn = drain.launches[-1], drain.turns[-1]
    assert "--resume" not in fresh.argv
    assert SESSION not in " ".join(fresh.argv), "a fresh child never writes to that session"
    for note in NOTES:
        assert note in turn
    assert REASON in turn
    assert turn.startswith("Register with `register_agent`"), "a fresh child's own instruction"
    assert "enrolment_code='WORKER-7F3K'" in turn
    assert len(drain.wave.spawned) == 1
    assert drain.wave.failures == [] and drain.wave.unredeemed == []
    assert why in drain.named("warm_fresh")[-1]["detail"]


# ---- any other failure of a resume is "session gone" ------------------------------------------

@pytest.mark.parametrize("said", [
    "Error: an error nobody has seen before (code 77)",
    # Near the fake adapter's signature, and not it: a changed wording is not recognised.
    "error: the context window was exceeded",
    "error: context window exceeded",
    "",
    "adapter 'fake': still not registered after 240s (pid 4242). Killed.",
    "Segmentation fault: 11",
    CLAUDE_GONE,
])
def test_an_unrecognised_resume_failure_is_treated_as_session_gone(
        tmp_path, monkeypatch, fake, said):
    """Acceptance 2. Whatever a failed resume printed that is not the adapter's exact
    signature — unknown, changed, or nothing at all — is "session gone": a fresh child with
    the notes, on the same seat, and the failure is not counted against the adapter."""
    drain = _Drain(tmp_path, monkeypatch, gone=said)
    drain.spawn(_rework())

    resumed, fresh = drain.launches
    assert "--resume" in resumed.argv and "--resume" not in fresh.argv
    (failed,) = drain.named("warm_resume_failed")
    assert failed["outcome"] == warm.SESSION_GONE and failed["session"] == SESSION
    assert "read as session gone" in failed["detail"]
    assert "treated as gone" in drain.named("warm_fresh")[0]["detail"]
    assert all(note in drain.turns[1] for note in NOTES)
    assert "enrolment_code='WORKER-7F3K'" in drain.turns[1], "the same seat, never redeemed"
    assert len(drain.wave.spawned) == 1
    assert drain.wave.failures == [] and drain.wave.unredeemed == []
    assert drain.wave.unused_seats == 0
    assert drain.wave.adapters.streak.get("fake", 0) == 0


def test_a_resume_that_reports_a_full_context_is_read_as_that_and_still_starts_fresh(
        tmp_path, monkeypatch, fake):
    """The other outcome, and only the adapter's own module can produce it."""
    drain = _Drain(tmp_path, monkeypatch, gone="error: CONTEXT WINDOW EXCEEDED")
    drain.spawn(_rework())

    (failed,) = drain.named("warm_resume_failed")
    assert failed["outcome"] == warm.CONTEXT_FULL
    assert "read as context full" in failed["detail"]
    detail = drain.named("warm_fresh")[0]["detail"]
    assert "context is full (context window exceeded)" in detail
    assert "treated as gone" not in detail
    assert "--resume" not in drain.launches[1].argv
    assert drain.wave.adapters.streak.get("fake", 0) == 0


def test_resume_failed_has_two_answers_and_no_third(fake):
    assert warm.resume_failed("fake", SESSION, "CONTEXT WINDOW EXCEEDED")[0] == warm.CONTEXT_FULL
    for adapter, said in [
        ("fake", "anything else"), ("fake", ""), ("fake", None),
        # An adapter with no signal, and one nobody registered: never "context full".
        ("plain", "CONTEXT WINDOW EXCEEDED"), ("no-such-adapter", CODEX_FULL), ("", CLAUDE_FULL),
        # One adapter's signature is not another's.
        ("claude", CODEX_FULL), ("codex", CLAUDE_FULL),
    ]:
        outcome, why = warm.resume_failed(adapter, SESSION, said)
        assert outcome == warm.SESSION_GONE, (adapter, said)
        assert SESSION in why and "treated as gone" in why


# ---- the two real adapters, off a real child that exits unregistered --------------------------

@pytest.mark.parametrize("adapter, stdout, stderr, outcome", [
    ("claude", CLAUDE_FULL_RESUMED, "", warm.CONTEXT_FULL),
    ("claude", CLAUDE_FULL, "", warm.CONTEXT_FULL),
    ("claude", "", CLAUDE_GONE, warm.SESSION_GONE),
    ("claude", "", "TypeError: undefined is not a function", warm.SESSION_GONE),
    ("codex", CODEX_FULL, "", warm.CONTEXT_FULL),
    ("codex", "", CODEX_GONE, warm.SESSION_GONE),
    ("codex", "", CODEX_TOO_LARGE, warm.SESSION_GONE),
    ("codex", '{"type":"error","message":"a new error codex has not printed before"}\n', "",
     warm.SESSION_GONE),
], ids=["claude-full-resumed", "claude-full-first-turn", "claude-gone", "claude-unknown",
        "codex-full", "codex-gone", "codex-too-large", "codex-unknown"])
def test_what_a_failed_resume_leaves_behind_is_read_by_the_adapters_own_module(
        scripts, tmp_path, log_dir, adapter, stdout, stderr, outcome):
    """The boundary: a child prints what the CLI printed and exits 1 before registering, and
    the failure `_start` records for it — the text `_spawn_one` hands over — still holds the
    signature. A failure text that cut the record short would read every full context as
    "session gone"."""
    out_file, err_file = tmp_path / "out.txt", tmp_path / "err.txt"
    out_file.write_text(stdout, encoding="utf-8")
    err_file.write_text(stderr, encoding="utf-8")
    script = tmp_path / "vendor.py"
    script.write_text(
        "import pathlib, sys\n"
        "sys.stdout.reconfigure(encoding='utf-8')\n"
        "sys.stderr.reconfigure(encoding='utf-8')\n"
        f"sys.stdout.write(pathlib.Path({str(out_file)!r}).read_text(encoding='utf-8'))\n"
        f"sys.stderr.write(pathlib.Path({str(err_file)!r}).read_text(encoding='utf-8'))\n"
        "sys.exit(1)\n", encoding="utf-8")
    seat = Seat(code="WORKER-7F3K", server_url="https://gb.invalid", api_key="gbk_test")
    launch = Launch(adapter=adapter, argv=[str(scripts["python"]), str(script)],
                    seat_path=tmp_path / "mcp.json", config=seat.mcp_config(), instruction="")
    child = spawn(launch, tmp_path, "gb/w-3", log_dir)

    with pytest.raises(NeverRegistered) as exc:
        await_registration(child, lambda: {"agents": []}, window=30, poll=0.05,
                           sleep=lambda _: None)
    assert not isinstance(exc.value, VendorLimit), "a full context is not an empty account"

    said = f"w-3: {exc.value}"  # what `_start` appends to `wave.failures`
    got, why = warm.resume_failed(adapter, SESSION, said)
    assert got == outcome, why
    if outcome == warm.CONTEXT_FULL:
        assert f"{adapter} reported the session's context is full" in why
