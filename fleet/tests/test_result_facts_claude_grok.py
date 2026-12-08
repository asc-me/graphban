"""GRPH-2308 — the claude and grok adapters had no token reader.

**Accept:** `result_facts` reads input, output and turn counts and the answering model from a
real claude / grok `--output-format json` record; a truncated or empty stdout is `{}`; both
adapters now report tokens, so a standing watcher with a cap is no longer refused for them;
and an alias that comes back under its wire name is not reported as a substitution.

Both fixtures were copied from real runs on 2026-12-07:

    claude 2.1.339  `claude --print --output-format json --model sonnet ...`
    grok 1.0.100    `grok --prompt-file p.txt --output-format json`
"""
from __future__ import annotations

import json
from pathlib import Path

import pytest

from gbfleet import adapters, service
from gbfleet.adapters import reports_tokens, result_facts
from gbfleet.supervisor import substitution

FIXTURES = Path(__file__).parent / "fixtures"
CLAUDE = (FIXTURES / "claude_result.json").read_text()
GROK = (FIXTURES / "grok_result.json").read_text()


def test_claude_record_yields_tokens_turns_and_model():
    facts = result_facts("claude", CLAUDE)
    # input 2 + cache write 35,999 + cache read 0 — the input it actually sent.
    assert facts == {"tokens_in": 36001, "tokens_out": 4, "turns_used": 1,
                     "model": "claude-sonnet-5-5"}


def test_grok_record_yields_tokens_turns_and_model():
    facts = result_facts("grok", GROK)
    # input 18,660 + cache read 6,656; grok's own total_tokens is that plus the 32 output.
    assert facts == {"tokens_in": 25316, "tokens_out": 32, "turns_used": 1,
                     "model": "grok-4.7-build"}
    assert facts["tokens_in"] + facts["tokens_out"] == json.loads(GROK)["usage"]["total_tokens"]


@pytest.mark.parametrize("adapter,text", [("claude", CLAUDE), ("grok", GROK)])
@pytest.mark.parametrize("cut", [0, 1, 40, -2])
def test_a_truncated_or_empty_record_is_empty_never_zeros(adapter, text, cut):
    assert result_facts(adapter, text[:cut]) == {}


def test_a_record_that_never_reached_the_model_is_empty():
    """grok's guide: spend fields only "when the prompt reached the model"."""
    record = {"type": "result", "text": "", "stopReason": "hook_blocked", "is_error": True}
    assert result_facts("grok", json.dumps(record)) == {}
    assert result_facts("claude", json.dumps(record)) == {}


def test_text_printed_before_the_record_does_not_hide_it():
    assert result_facts("claude", "warming up\n" + CLAUDE)["tokens_out"] == 4


def test_the_model_that_wrote_the_answer_wins_over_a_side_model():
    record = json.loads(CLAUDE)
    record["modelUsage"]["claude-haiku-5-5"] = {"inputTokens": 900, "outputTokens": 1}
    assert result_facts("claude", json.dumps(record))["model"] == "claude-sonnet-5-5"


def test_claude_and_grok_report_tokens_so_a_capped_watcher_is_not_refused():
    assert reports_tokens("claude") is True
    assert reports_tokens("grok") is True
    for on in ("review-ready", "prd-approved"):
        for adapter in ("claude", "grok"):
            assert service.watcher_refusal([on], 1000, adapter) == ""
    # The refusal itself still stands for an adapter that prints nothing.
    assert "no token usage" in service.watcher_refusal(["review-ready"], 1000, "cursor-agent")


def test_launch_asks_for_the_record(tmp_path):
    from gbfleet.seat import Seat
    from gbfleet.worktree import Worktree

    seat = Seat(code="WORKER-X", server_url="http://gb.invalid", api_key="k")
    tree = Worktree(repo=tmp_path, path=tmp_path, branch="gb/x", base="main")
    for name in ("claude", "grok"):
        argv = adapters.ADAPTERS[name].launch(seat, tree, tmp_path / "i.txt",
                                              Path(f"/bin/{name}")).argv
        assert argv[argv.index("--output-format") + 1] == "json", name
    claude = adapters.ADAPTERS["claude"].launch(seat, tree, tmp_path / "i.txt",
                                                Path("/bin/claude")).argv
    # The pointer is positional: a flag after it would be prompt text.
    assert claude.index("--output-format") < len(claude) - 1


@pytest.mark.parametrize("adapter,asked,answered,swapped", [
    ("claude", "sonnet", "claude-sonnet-5-5", False),
    ("claude", "opus", "claude-opus-5-5[1m]", False),
    ("claude", "claude-opus-5-5", "claude-opus-5-5[1m]", False),
    ("claude", "opus", "claude-sonnet-5-5", True),
    ("grok", "grok-4.7", "grok-4.7-build", False),
    ("grok", "grok-4.6", "grok-4.7-build", True),
    ("qwen-code", "qwen3.8-max", "qwen3.7-plus", True),
])
def test_an_alias_under_its_wire_name_is_not_a_substitution(adapter, asked, answered, swapped):
    got = substitution(asked, answered, adapter)
    assert (got is not None) is swapped


def test_a_session_limit_inside_the_record_is_quoted_as_the_vendor_said_it():
    said = "You've hit your session limit · resets 12:20pm (America/New_York)"
    record = {"type": "result", "subtype": "success", "is_error": True, "result": said}
    assert adapters.ADAPTERS["claude"].account_limit(json.dumps(record), "") == said


# --- GRPH-2308 bounce: the never-registered diagnostics read the record's words ------------

def _error_record(text: str, adapter: str) -> str:
    """A claude-shaped (one line, `result` late) or grok-shaped (pretty-printed) error record,
    built from the real fixtures so the key order and layout are the measured ones."""
    record = json.loads(CLAUDE if adapter == "claude" else GROK)
    record.update(is_error=True, subtype="error", result=text)
    if adapter == "claude":
        return json.dumps(record, separators=(",", ":"))
    record["text"] = text
    return json.dumps(record, indent=2)


@pytest.mark.parametrize("adapter", ["claude", "grok"])
def test_last_output_line_quotes_the_error_not_the_json(adapter):
    """Sabotage: read raw stdout in `last_output_line` and claude's 240-char cut is timings,
    grok's last line is `}`."""
    from gbfleet.spawn import last_output_line, unregistered_exit_reason

    said = "API Error: 403 model not allowed"
    out = _error_record(said, adapter)
    assert last_output_line(out, "runtime noise")[:240] == said
    assert unregistered_exit_reason(out, "") == ("never_registered", "")
    # A line printed beside the record is still read; the record's words come last.
    assert last_output_line("warming up\n" + out, "") == said


@pytest.mark.parametrize("adapter", ["claude", "grok"])
def test_a_quota_refusal_inside_the_record_is_quoted_as_the_vendor_wrote_it(adapter):
    from gbfleet.spawn import unregistered_exit_reason

    said = "Request failed: rate_limit exceeded for this organization"
    assert unregistered_exit_reason(_error_record(said, adapter), "") == ("vendor_quota", said)


@pytest.mark.parametrize("adapter", ["claude", "grok"])
def test_a_child_exiting_with_an_error_record_reports_said_as_the_error(
    adapter, scripts, tmp_path, log_dir, caplog
):
    """End to end through `await_registration`: the `said` on the exit event and on the
    raised error is the vendor's sentence, not a slice of JSON."""
    import logging

    from gbfleet.seat import Seat
    from gbfleet.spawn import Launch, LaunchFailed, await_registration, spawn

    said = "API Error: 403 model not allowed"
    script = tmp_path / "vendor.py"
    script.write_text(f"print({_error_record(said, adapter)!r})\n", encoding="utf-8")
    seat = Seat(code="WORKER-J3J4SS", server_url="https://gb.invalid", api_key="gbk_test")
    child = spawn(Launch(adapter="fake", argv=[str(scripts["python"]), str(script)],
                         seat_path=tmp_path / "mcp.json", config=seat.mcp_config(),
                         instruction=""), tmp_path, "gb/w", log_dir)
    with caplog.at_level(logging.INFO, logger="gbfleet"):
        with pytest.raises(LaunchFailed) as exc:
            await_registration(child, lambda: {"agents": []}, window=5, poll=0.05,
                               sleep=lambda _: None)
    rows = [r for r in caplog.records if r.message == "child_exit_unregistered"]
    assert rows[0].gbfleet["said"] == said
    assert exc.value.said == said


def _stream_json(n: int) -> str:
    """A qwen/agy-style stream-json stdout: n one-line events and no result record."""
    return "\n".join(
        json.dumps({"type": "assistant", "message": {"content": [{"text": f"step {i}"}]}})
        for i in range(n)
    )


def test_a_long_stream_with_no_result_record_is_read_in_linear_time():
    """Bounce on 16943b2e: the span search tried every (first, last) pair, so 2,000 lines
    of stream JSON took 13.7s and 10k would block the spawn loop for about half an hour."""
    import time

    from gbfleet.spawn import last_output_line, unregistered_exit_reason

    stdout = _stream_json(5000)
    started = time.monotonic()
    assert adapters.result_record_span(stdout) is None
    last_output_line(stdout, "")
    unregistered_exit_reason(stdout, "")
    assert time.monotonic() - started < 2.0


def test_many_pretty_printed_objects_before_the_record_stay_linear():
    import time

    noise = "\n".join(json.dumps({"type": "event", "n": i}, indent=2) for i in range(3000))
    stdout = noise + "\n" + GROK
    started = time.monotonic()
    found = adapters.result_record_span(stdout)
    assert time.monotonic() - started < 2.0
    assert found is not None and found[0]["type"] == "result"
    lines = stdout.splitlines()
    assert lines[found[1]] == "{" and lines[found[2]] == "}"
    assert found[2] == len(lines) - 1


def test_the_last_one_line_record_wins_and_its_span_is_one_line():
    first = json.dumps({"type": "result", "result": "old"})
    last = json.dumps({"type": "result", "result": "new"})
    stdout = "\n".join([first, "noise", last, "after"])
    record, a, b = adapters.result_record_span(stdout)
    assert record["result"] == "new" and (a, b) == (2, 2)


def test_the_vendor_prefix_alone_is_not_an_alias_of_a_claude_model():
    impl = adapters.ADAPTERS["claude"]
    assert not impl.same_model("claude", "claude-opus-5-5")
    assert impl.same_model("opus", "claude-opus-5-5")
