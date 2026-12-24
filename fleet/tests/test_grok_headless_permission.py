"""GRPH-2716. A grok child blocked headless is dead for a REASON, and the reason is the
failure line, not the child's own opening prose.

Measured on the ms-s1-ubt grph-prd drain, 2026-12-21 (GRPH-2633): three grok children exited
0 before registering. Each stdout was a `--output-format json` error record (`is_error: true`,
`subtype: "error"`, `stopReason: "cancelled"`, ~7s) whose `result` was the child's ordinary
first sentence — "I'll register on the bound seat, then read the item and the work already on
this branch before building." The real failure was on stderr:

    permission required: graphban__register_agent was not run, as a headless run cannot ask
    for approval

`readable_stdout` swaps the record for its `result`, and `last_output_line` prefers stdout, so
the drain quoted the prose as the death reason and `adapter_fallback` read
`grok is dead this run (grok: I'll register on the bound seat, ...)`. The verdict (three
unregistered exits) was right; the quoted cause was the child's own normal first line.

The record and the stderr below are the surviving child logs of that shape, read on the box:
`logs/watch-prd-approved-GRPH-P134-1` (`duration_ms` 7165) and
`logs/watch-prd-approved-GRPH-P129-1` (`duration_ms` 6217), both grok 2.0.21, both
`num_turns` 2. Stderr's first line is grok's hook notice, which is not the failure either.

Sabotage: drop the `_VENDOR_PERMISSION_MARKS` loop from `unregistered_exit_reason` (so the
exit falls back to `last_output_line`, i.e. the prose). The end-to-end and the fallback-detail
tests go red: `said` becomes the prose and the detail quotes the first line again. Drop
`line or` from the window branch of `await_registration` and the killed-at-its-window test
goes red the same way.
"""
from __future__ import annotations

import json
import logging
import time
from pathlib import Path

import pytest

from gbfleet import until_delegate
from gbfleet.drain_outcome import ADAPTER_DEAD_AFTER, AdapterHealth
from gbfleet.seat import Seat
from gbfleet.spawn import (
    VENDOR_PERMISSION, Launch, NeverRegistered, Reason, await_registration, spawn, stop,
    unregistered_exit_reason,
)
from gbfleet.until import Wave

from tests.test_vendor_limit import _until_exited

PROSE = ("I'll register on the bound seat, then read the item and the work already on this "
         "branch before building.")
PERMISSION = ("permission required: graphban__register_agent was not run, as a headless run "
              "cannot ask for approval")
#: Printed on stderr by every measured grok 2.0.21 child, ahead of the refusal.
HOOKS = "Hooks loaded with 4 errors. See /hooks or grok inspect."
SEAT = Seat(code="WORKER-J3J4SS", server_url="https://gb.invalid", api_key="gbk_test")


def _grok_error_record() -> str:
    """The measured grok error record: pretty-printed, `result` is the child's own prose."""
    record = {
        "text": PROSE,
        "stopReason": "cancelled",
        "num_turns": 2,
        "type": "result",
        "subtype": "error",
        "is_error": True,
        "duration_ms": 7165,
        "result": PROSE,
    }
    return json.dumps(record, indent=2)


def _grok_success_record() -> str:
    record = {
        "text": "ok", "stopReason": "end_turn", "num_turns": 1, "type": "result",
        "subtype": "success", "is_error": False, "result": "ok",
    }
    return json.dumps(record, indent=2)


def _child(scripts, tmp_path: Path, log_dir: Path, body: str, adapter: str = "grok"):
    script = tmp_path / "vendor.py"
    script.write_text(body, encoding="utf-8")
    launch = Launch(adapter=adapter, argv=[str(scripts["python"]), str(script)],
                    seat_path=tmp_path / "mcp.json", config=SEAT.mcp_config(), instruction="")
    return spawn(launch, tmp_path, "gb/w", log_dir)


def _blocked_body() -> str:
    """The measured grok child: prose first line + error record on stdout, the permission
    refusal on stderr, exit 0, never registers."""
    return (
        "import sys\n"
        "sys.stdout.reconfigure(encoding='utf-8')\n"
        "sys.stderr.reconfigure(encoding='utf-8')\n"
        f"print({PROSE!r})\n"
        f"print({_grok_error_record()!r})\n"
        f"print({HOOKS!r}, file=sys.stderr)\n"
        f"print({PERMISSION!r}, file=sys.stderr)\n"
        "sys.exit(0)\n"
    )


def _until_printed(child, name: str, text: str) -> None:
    """Wait for the stand-in to have written `text` to its `name` log (it is still running)."""
    for _ in range(400):
        if text in child.tail(name, 200):
            return
        time.sleep(0.025)
    raise AssertionError(f"the stand-in vendor never printed {text!r} to {name}")


def _blocked_child_said(scripts, tmp_path: Path, log_dir: Path) -> str:
    """Run the blocked child through `await_registration` and return the `said` it raised."""
    child = _child(scripts, tmp_path, log_dir, _blocked_body())
    _until_exited(child)
    spent = lambda: child.started_at + 10.0
    with pytest.raises(NeverRegistered) as exc:
        await_registration(child, lambda: {"agents": []}, window=0.5, poll=0.05,
                           sleep=lambda _: None, clock=spent)
    return exc.value.said


# --- the classifier reads the failure line, not the prose ----------------------------------

def test_the_permission_refusal_is_the_reason_not_the_prose():
    # The measured shape: prose in the stdout record, the failure on stderr.
    why, line = unregistered_exit_reason(_grok_error_record(), PERMISSION)
    assert why == VENDOR_PERMISSION
    assert line == PERMISSION
    assert PROSE not in line


def test_a_failure_line_after_a_prose_first_line_is_quoted_on_either_stream():
    # stdout: first line prose, the failure line later. stderr empty.
    stdout = PROSE + "\n" + PERMISSION
    assert unregistered_exit_reason(stdout, "") == (VENDOR_PERMISSION, PERMISSION)
    # stderr carries it while stdout is only the prose record.
    assert unregistered_exit_reason(_grok_error_record(), PERMISSION) == (
        VENDOR_PERMISSION, PERMISSION)


def test_a_success_record_is_not_a_permission_refusal():
    assert unregistered_exit_reason(_grok_success_record(), "") == ("never_registered", "")
    # The bare word "permission" in a crash is not this failure.
    assert unregistered_exit_reason("permission denied opening file", "") == (
        "never_registered", "")


# --- end to end through await_registration -------------------------------------------------

def test_a_grok_child_blocked_headless_reports_the_permission_line(
    scripts, tmp_path: Path, log_dir: Path, caplog,
):
    child = _child(scripts, tmp_path, log_dir, _blocked_body())
    _until_exited(child)
    spent = lambda: child.started_at + 10.0
    with caplog.at_level(logging.INFO, logger="gbfleet"):
        with pytest.raises(NeverRegistered) as exc:
            await_registration(child, lambda: {"agents": []}, window=0.5, poll=0.05,
                               sleep=lambda _: None, clock=spent)
    assert exc.value.said == PERMISSION
    assert PROSE not in exc.value.said
    rows = [r.gbfleet for r in caplog.records if r.message == "child_exit_unregistered"]
    assert rows and rows[0]["reason"] == VENDOR_PERMISSION
    assert rows[0]["said"] == PERMISSION
    assert rows[0]["exit_code"] == 0
    # How long it ran is on the same row as the exit code: the dead verdict is three of
    # these, and the child's own stdout is gone once the slot's next child starts.
    ran = rows[0]["ran_seconds"]
    assert isinstance(ran, float)
    assert 0.0 <= ran <= time.monotonic() - child.started_at + 0.1


def test_a_grok_child_killed_at_its_window_reports_the_permission_line(
    scripts, tmp_path: Path, log_dir: Path,
):
    """The other way out of `await_registration`: the child printed the refusal and its
    prose and is still running when the window ends. The kill is ours, the reason is still
    the refusal. Sabotage: `said = refusal or last_output_line(out, err)` in that branch
    and `said` is the prose again."""
    body = (
        "import sys, time\n"
        "sys.stdout.reconfigure(encoding='utf-8')\n"
        "sys.stderr.reconfigure(encoding='utf-8')\n"
        f"print({PROSE!r}, flush=True)\n"
        f"print({HOOKS!r}, file=sys.stderr, flush=True)\n"
        f"print({PERMISSION!r}, file=sys.stderr, flush=True)\n"
        "time.sleep(120)\n"
    )
    child = _child(scripts, tmp_path, log_dir, body)
    _until_printed(child, "stdout.log", PROSE)
    _until_printed(child, "stderr.log", PERMISSION)
    assert child.running
    spent = lambda: child.started_at + 10.0
    with pytest.raises(NeverRegistered) as exc:
        await_registration(child, lambda: {"agents": []}, window=0.5, poll=0.05,
                           sleep=lambda _: None, clock=spent)
    assert exc.value.said == PERMISSION
    assert PROSE not in exc.value.said
    assert not child.running


# --- the dead reason and the adapter_fallback detail quote the failure ---------------------

def _dead_grok_wave() -> Wave:
    wave = Wave()
    reason = None
    for _ in range(ADAPTER_DEAD_AFTER):
        reason = wave.adapters.unregistered("grok", PERMISSION)
    assert reason is not None
    assert wave.adapters.is_dead("grok")
    return wave


def test_the_dead_reason_and_fallback_detail_quote_the_failure_not_the_first_line(caplog):
    wave = _dead_grok_wave()
    assert PERMISSION in wave.adapters.dead["grok"]
    assert PROSE not in wave.adapters.dead["grok"]

    with caplog.at_level(logging.INFO, logger="gbfleet"):
        until_delegate._fall_back(wave, ("grok", "grok-4.7"), ("qwen-code", ""), "GRPH-2633")
    rows = [r.gbfleet for r in caplog.records if r.message == "adapter_fallback"]
    assert len(rows) == 1, [r.message for r in caplog.records]
    detail = rows[0]["detail"]
    assert PERMISSION in detail
    assert PROSE not in detail
    assert "spawning on qwen-code" in detail


def test_the_fallback_detail_from_a_real_blocked_child_quotes_the_failure(
    scripts, tmp_path: Path, log_dir: Path, caplog,
):
    """The whole chain, not just the classifier: child output -> `said` -> dead streak ->
    `adapter_fallback` detail. Sabotage the classifier back to the prose and this goes red
    too, because the detail is built from what the child actually raised."""
    said = _blocked_child_said(scripts, tmp_path, log_dir)
    wave = Wave()
    for _ in range(ADAPTER_DEAD_AFTER):
        wave.adapters.unregistered("grok", said)
    assert wave.adapters.is_dead("grok")
    with caplog.at_level(logging.INFO, logger="gbfleet"):
        until_delegate._fall_back(wave, ("grok", "grok-4.7"), ("qwen-code", ""), "GRPH-2633")
    rows = [r.gbfleet for r in caplog.records if r.message == "adapter_fallback"]
    assert len(rows) == 1
    detail = rows[0]["detail"]
    assert PERMISSION in detail
    assert PROSE not in detail


# --- a working / registered child is never declared dead -----------------------------------

def test_a_registered_grok_child_is_not_dead_and_does_not_fall_back(
    scripts, tmp_path: Path, log_dir: Path, caplog,
):
    # A grok child that does work, prints a SUCCESS record and registers: exit 0 is the
    # normal end of its life, not a death. The roster lists it on its worktree.
    body = (
        "import pathlib\n"
        "pathlib.Path('feature.py').write_text('print(1)\\n', encoding='utf-8')\n"
        f"print({_grok_success_record()!r})\n"
    )
    child = _child(scripts, tmp_path, log_dir, body)
    roster = lambda: {"agents": [{"id": "GRPH-A1", "worktree": str(tmp_path)}]}
    agent = await_registration(child, roster, window=10, poll=0.05, sleep=lambda _: None)
    assert agent["id"] == "GRPH-A1"

    health = AdapterHealth()
    health.unregistered("grok", PERMISSION)   # one earlier flake
    health.registered("grok")                 # the working child registered
    assert not health.is_dead("grok")

    wave = Wave()
    wave.adapters = health
    with caplog.at_level(logging.INFO, logger="gbfleet"):
        # grok is alive, so the lane keeps it and no fallback is emitted.
        assert until_delegate._live_lane(
            wave, ("grok", "grok-4.7"), object(), adapter="grok",
            tiers=None, launch_for=None, launch_factory=object(),
        )[1] == ("grok", "grok-4.7")
        until_delegate._fall_back(wave, ("grok", "grok-4.7"), ("grok", "grok-4.7"), "GRPH-X")
    assert not [r for r in caplog.records if r.message == "adapter_fallback"]


def test_a_grok_child_still_working_on_its_first_line_is_not_dead(
    scripts, tmp_path: Path, log_dir: Path, caplog,
):
    """The opening prose alone is not a death. A grok child that has printed its first line
    and is still running inside its window is polled, not judged; when it registers, the
    adapter's streak is untouched and nothing falls back."""
    body = (
        "import sys, time\n"
        "sys.stdout.reconfigure(encoding='utf-8')\n"
        f"print({PROSE!r}, flush=True)\n"
        "time.sleep(120)\n"
    )
    child = _child(scripts, tmp_path, log_dir, body)
    _until_printed(child, "stdout.log", PROSE)
    polls = []

    def roster() -> dict:
        polls.append(child.running)
        if len(polls) < 3:
            return {"agents": []}
        return {"agents": [{"id": "GRPH-A2", "worktree": str(tmp_path)}]}

    wave = Wave()
    try:
        with caplog.at_level(logging.INFO, logger="gbfleet"):
            agent = await_registration(child, roster, window=60, poll=0.05,
                                       sleep=lambda _: None)
            wave.adapters.registered("grok")
            until_delegate._fall_back(wave, ("grok", "grok-4.7"), ("grok", "grok-4.7"),
                                      "GRPH-X")
        assert agent["id"] == "GRPH-A2"
        # It was running at every poll that did not find it, and is running still.
        assert polls == [True, True, True] and child.running
        assert not wave.adapters.is_dead("grok")
        assert wave.adapters.streak.get("grok", 0) == 0
        messages = [r.message for r in caplog.records]
        assert "child_exit_unregistered" not in messages
        assert "adapter_fallback" not in messages
    finally:
        stop(child, Reason.NEVER_REGISTERED)
