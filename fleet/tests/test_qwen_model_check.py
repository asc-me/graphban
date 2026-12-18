"""GRPH-2662 — the model a qwen-code tier asked for is not the model that ran.

A free sign-in ignores `-m`. Measured 2026-12-17: `-m qwen4-max` recorded
`qwen3.7-plus` in `~/.qwen/usage/token-usage-*.jsonl`, exit 0, no warning, and the
`-o json` init event can echo the request. gbfleet was storing the request.

The usage record is what ran. It is stored beside the request. When they differ, one
`model_substituted` event names both, and the run carries one drain notice. Doctor
PASS only when a one-prompt probe's record equals the model it was asked to check.
An unreadable record is not a pass.
"""
from __future__ import annotations

import io
import json
import os
import stat
import sys
import time
from pathlib import Path

from gbfleet import doctor
from gbfleet.adapters.qwen_code import (
    probe_served_model,
    served_model_for_session,
    usage_directory,
)
from gbfleet.cli import main, report
from gbfleet.doctor import FAIL, PASS, UNKNOWN
from gbfleet.spawn import Child
from gbfleet.supervisor import Limits, Wave, watch_tick
from gbfleet.until import Report


class _Dead:
    def poll(self) -> int:
        return 0


class _Capture:
    """The least client `watch_tick` accepts, plus the exit post it actually sends."""

    def __init__(self) -> None:
        self.attempts: list[dict] = []

    def fleet_status(self) -> dict:
        return {"agents": []}

    def post_attempt(self, **payload):
        self.attempts.append(payload)
        return None

    def call(self, tool, **args):
        return {}


def _stream(session: str, model: str) -> str:
    return json.dumps([
        {"type": "system", "subtype": "init", "session_id": session, "model": model},
        {"type": "result", "subtype": "success", "num_turns": 1,
         "usage": {"input_tokens": 3, "output_tokens": 1}},
    ])


def _ledger(directory: Path, session: str, model: str, *,
            stamp: str = "2026-12-17T00:00:00.000Z") -> None:
    directory.mkdir(parents=True, exist_ok=True)
    row = {"schemaVersion": 1, "sessionId": session, "model": model, "timestamp": stamp}
    path = directory / "token-usage-2026-12.jsonl"
    with path.open("a", encoding="utf-8") as handle:
        handle.write(json.dumps(row) + "\n")


def _child(log_dir: Path, *, model: str, stream: str, branch: str) -> Child:
    log_dir.mkdir(parents=True, exist_ok=True)
    (log_dir / "stdout.log").write_text(stream)
    return Child(
        adapter="qwen-code", worktree=Path("/tmp/wt"), branch=branch, base="",
        seat_path=Path("/tmp/seat.json"), process=_Dead(),
        started_at=time.monotonic() - 30, log_dir=log_dir,
        binary_version="0.30.6", seat_id="seat-1", model=model,
    )


def _events(monkeypatch) -> list[tuple[str, dict]]:
    found: list[tuple[str, dict]] = []

    def emit(event, **fields):
        found.append((event, fields))

    monkeypatch.setattr("gbfleet.supervisor.observe.emit", emit)
    return found


def _finding(report, name: str):
    for finding in report.findings:
        if finding.name == name:
            return finding
    raise AssertionError(
        f"no check named {name!r}. Present: {[f.name for f in report.findings]}"
    )


# ---- the exit path, through watch_tick (the caller) ------------------------------------------


def test_a_usage_record_that_disagrees_is_the_served_model(tmp_path, monkeypatch):
    """The bug. The stream echoes `qwen4-max`. The ledger says `qwen3.7-plus`. The
    attempt stores the ledger beside the request, and one event names both."""
    monkeypatch.setenv("QWEN_RUNTIME_DIR", str(tmp_path / "runtime"))
    _ledger(tmp_path / "runtime" / "usage", "sess-a", "qwen3.7-plus")
    events = _events(monkeypatch)
    client = _Capture()
    wave = Wave()
    child = _child(
        tmp_path / "logs", model="qwen4-max", branch="gb/q-1",
        stream=_stream("sess-a", "qwen4-max"),
    )

    watch_tick(wave, [child], Limits(), client, debug=False)

    assert wave.served["gb/q-1"] == "qwen3.7-plus"
    assert wave.spend["gb/q-1"]["served_model"] == "qwen3.7-plus"
    # The stream's echo stays the stream's fact. The served model does not replace it.
    assert wave.spend["gb/q-1"]["model"] == "qwen4-max"
    assert wave.substituted["gb/q-1"] == ("qwen4-max", "qwen3.7-plus")
    substituted = [fields for event, fields in events if event == "model_substituted"]
    assert substituted == [{
        "requested": "qwen4-max", "served": "qwen3.7-plus",
        "branch": "gb/q-1", "adapter": "qwen-code",
    }]
    assert "qwen4-max" in wave.model_notice and "qwen3.7-plus" in wave.model_notice
    assert "free sign-in ignores -m" in wave.model_notice
    assert client.attempts[0]["served_model"] == "qwen3.7-plus"
    assert client.attempts[0]["model"] == "qwen4-max"


def test_one_notice_for_the_run_and_one_event_per_child(tmp_path, monkeypatch):
    """Two children can each substitute. The log names both. The notice is the first,
    and a later child does not replace it."""
    monkeypatch.setenv("QWEN_RUNTIME_DIR", str(tmp_path / "runtime"))
    usage = tmp_path / "runtime" / "usage"
    _ledger(usage, "sess-a", "qwen3.7-plus", stamp="2026-12-17T00:00:01.000Z")
    _ledger(usage, "sess-b", "qwen3.6-plus", stamp="2026-12-17T00:00:02.000Z")
    events = _events(monkeypatch)
    wave = Wave()
    children = [
        _child(tmp_path / "a", model="qwen4-max", branch="gb/a",
               stream=_stream("sess-a", "qwen4-max")),
        _child(tmp_path / "b", model="qwen4-max", branch="gb/b",
               stream=_stream("sess-b", "qwen4-max")),
    ]

    watch_tick(wave, children, Limits(), _Capture(), debug=False)

    names = [fields["served"] for event, fields in events if event == "model_substituted"]
    assert names == ["qwen3.7-plus", "qwen3.6-plus"]
    assert wave.model_notice.count("qwen3.7-plus") == 1
    assert "qwen3.6-plus" not in wave.model_notice
    text = io.StringIO()
    report(wave, out=text)
    assert text.getvalue().count("NOTICE ") == 1
    assert Report(ok=True, reason="idle", exit=0, wave=wave).as_json()["model_notice"] \
        == wave.model_notice


def test_a_missing_usage_record_is_not_the_request(tmp_path, monkeypatch):
    """Recording the request because the ledger could not be read is the defect.
    The stream echoes the request here, so there is no substitution of either kind."""
    monkeypatch.setenv("QWEN_RUNTIME_DIR", str(tmp_path / "runtime"))
    (tmp_path / "runtime" / "usage").mkdir(parents=True)
    events = _events(monkeypatch)
    wave = Wave()
    child = _child(
        tmp_path / "logs", model="qwen4-max", branch="gb/q-1",
        stream=_stream("sess-a", "qwen4-max"),
    )

    watch_tick(wave, [child], Limits(), _Capture(), debug=False)

    assert "gb/q-1" not in wave.served
    assert "served_model" not in wave.spend["gb/q-1"]
    assert "gb/q-1" not in wave.substituted
    assert wave.model_notice == ""
    assert not [e for e, _ in events if e == "model_substituted"]


def test_the_stream_still_reports_a_substitution_when_the_ledger_is_absent(tmp_path, monkeypatch):
    """GRPH-982 stays. No usage row: the stream's model is the answer, and it does not
    raise the usage-record notice."""
    monkeypatch.setenv("QWEN_RUNTIME_DIR", str(tmp_path / "empty"))
    events = _events(monkeypatch)
    wave = Wave()
    child = _child(
        tmp_path / "logs", model="qwen3.8-max", branch="gb/q-1",
        stream=_stream("sess-a", "qwen3.7-plus"),
    )

    watch_tick(wave, [child], Limits(), _Capture(), debug=False)

    assert wave.substituted["gb/q-1"] == ("qwen3.8-max", "qwen3.7-plus")
    assert "gb/q-1" not in wave.served
    assert wave.model_notice == ""
    assert not [e for e, _ in events if e == "model_substituted"]


def test_a_usage_record_that_matches_the_request_is_not_a_substitution(tmp_path, monkeypatch):
    """The ledger agrees with the request even when the stream does not. What ran is
    the ledger, so this is not a substitution, and the stream model is left as the
    stream's own fact."""
    monkeypatch.setenv("QWEN_RUNTIME_DIR", str(tmp_path / "runtime"))
    _ledger(tmp_path / "runtime" / "usage", "sess-a", "qwen4-max")
    events = _events(monkeypatch)
    wave = Wave()
    child = _child(
        tmp_path / "logs", model="qwen4-max", branch="gb/q-1",
        stream=_stream("sess-a", "qwen3.7-plus"),
    )

    watch_tick(wave, [child], Limits(), _Capture(), debug=False)

    assert wave.served["gb/q-1"] == "qwen4-max"
    assert wave.spend["gb/q-1"]["model"] == "qwen3.7-plus"
    assert "gb/q-1" not in wave.substituted
    assert not [e for e, _ in events if e == "model_substituted"]


def test_an_unknown_usage_model_is_not_stored_as_served(tmp_path, monkeypatch):
    """Qwen writes `"unknown"` when the event carried no model. That is an absence."""
    monkeypatch.setenv("QWEN_RUNTIME_DIR", str(tmp_path / "runtime"))
    usage = tmp_path / "runtime" / "usage"
    _ledger(usage, "sess-a", "qwen3.7-plus", stamp="2026-12-17T00:00:01.000Z")
    _ledger(usage, "sess-a", "unknown", stamp="2026-12-17T00:00:02.000Z")

    assert served_model_for_session(usage, "sess-a") is None


def test_a_later_usage_row_wins(tmp_path):
    usage = tmp_path / "usage"
    _ledger(usage, "sess-a", "qwen3.7-plus", stamp="2026-12-17T00:00:01.000Z")
    _ledger(usage, "sess-a", "qwen4-max", stamp="2026-12-17T00:00:02.000Z")

    assert served_model_for_session(usage, "sess-a") == "qwen4-max"
    assert served_model_for_session(usage, "") is None
    assert served_model_for_session(usage, "nobody") is None


def test_pytest_does_not_read_the_operator_ledger_unless_told(monkeypatch):
    """The fixture session lives in a real ~/.qwen on a machine that has used qwen.
    An unconfigured test must not consult it. Production, with the pytest mark unset,
    still reads the home ledger."""
    monkeypatch.delenv("QWEN_RUNTIME_DIR", raising=False)
    assert usage_directory() is None

    monkeypatch.setenv("QWEN_RUNTIME_DIR", "/tmp/qwen-runtime")
    assert usage_directory() == Path("/tmp/qwen-runtime/usage")

    monkeypatch.delenv("QWEN_RUNTIME_DIR", raising=False)
    monkeypatch.delenv("PYTEST_CURRENT_TEST", raising=False)
    assert usage_directory() == Path.home() / ".qwen" / "usage"


def test_a_clean_wave_carries_an_empty_notice_and_prints_none():
    """Empty means looked and none, which a missing key would also say."""
    assert Report(ok=True, reason="idle", exit=0, wave=Wave()).as_json()["model_notice"] == ""
    assert Report(ok=True, reason="idle", exit=0, wave=None).as_json()["model_notice"] == ""
    out = io.StringIO()
    report(Wave(), out=out)
    assert "NOTICE" not in out.getvalue()


# ---- doctor, through doctor.run (the caller) --------------------------------------------------


def test_doctor_fails_when_the_recorded_model_is_not_the_one_asked(git_repo):
    """CALL-side. If `doctor.run` never calls the check, this finding is absent and
    the test fails. The remedy names the free sign-in."""
    report = doctor.run(
        repo=git_repo, out=io.StringIO(), adapter="qwen-code", model="qwen4-max",
        qwen_probe=lambda asked: "qwen3.7-plus",
    )
    finding = _finding(report, "qwen-code served model")
    assert finding.status == FAIL
    assert "qwen3.7-plus" in finding.detail
    assert "qwen4-max" in finding.detail
    assert "free sign-in serves a fixed model" in finding.remedy
    assert report.ok is False


def test_doctor_passes_only_when_the_recorded_model_matches(git_repo):
    report = doctor.run(
        repo=git_repo, out=io.StringIO(), adapter="qwen-code", model="qwen4-max",
        qwen_probe=lambda asked: "qwen4-max",
    )
    assert _finding(report, "qwen-code served model").status == PASS


def test_an_unreadable_record_is_not_a_pass(git_repo):
    report = doctor.run(
        repo=git_repo, out=io.StringIO(), adapter="qwen-code", model="qwen4-max",
        qwen_probe=lambda asked: None,
    )
    finding = _finding(report, "qwen-code served model")
    assert finding.status == UNKNOWN
    assert finding.status != PASS


def test_doctor_without_a_model_does_not_probe(git_repo):
    calls: list[str] = []
    report = doctor.run(
        repo=git_repo, out=io.StringIO(), adapter="qwen-code",
        qwen_probe=lambda asked: calls.append(asked) or "qwen3.7-plus",
    )
    assert calls == []
    assert all(f.name != "qwen-code served model" for f in report.findings)


def test_another_adapter_ignores_the_model_flag(git_repo):
    calls: list[str] = []
    doctor.run(
        repo=git_repo, out=io.StringIO(), adapter="claude", model="opus",
        qwen_probe=lambda asked: calls.append(asked) or "opus",
    )
    assert calls == []


def test_the_doctor_command_asks_run_for_the_named_model(monkeypatch, tmp_path):
    """The flag is the call. A `run` that grew a `model` parameter the command never
    passes would leave this empty."""
    seen: dict = {}

    def fake_run(**kw):
        seen.update(kw)
        return doctor.Report()

    monkeypatch.setattr("gbfleet.cli.doctor.run", fake_run)
    assert main(["doctor", "--repo", str(tmp_path), "--adapter", "qwen-code",
                 "--model", "qwen4-max"]) == 0
    assert seen["adapter"] == "qwen-code"
    assert seen["model"] == "qwen4-max"


#: What the stand-in does: ignore `-m` and append one usage row for this session.
_FAKE_QWEN = """\
import json, os
from pathlib import Path
root = Path(os.environ["QWEN_RUNTIME_DIR"]) / "usage"
root.mkdir(parents=True, exist_ok=True)
served = os.environ.get("QWEN_FAKE_SERVED", "qwen3.7-plus")
row = {"schemaVersion": 1, "sessionId": "probe-session", "model": served,
       "timestamp": "2026-12-17T01:00:00.000Z"}
with (root / "token-usage-2026-12.jsonl").open("a", encoding="utf-8") as fh:
    fh.write(json.dumps(row) + "\\n")
print(json.dumps([{"subtype": "init", "session_id": "probe-session",
                   "model": served}]))
"""


def _qwen_binary(path: Path, source: str) -> Path:
    """A qwen stand-in the probe executes by path. Returns the path to invoke.

    An extensionless ``#!/usr/bin/env python3`` file is not a Win32 application.
    CreateProcess reports WinError 193, ``probe_served_model`` treats that as
    "could not read" and returns None — the Windows fleet failure of
    ``test_the_probe_reads_what_the_process_recorded`` (the same hole as
    GRPH-588). A ``.cmd`` that runs this interpreter is the executable there.
    The returned path is not ``path`` on Windows; callers must use it.
    """
    if os.name == "nt":
        script = path.with_suffix(".py")
        script.write_text(source, encoding="utf-8")
        target = path.with_suffix(".cmd")
        # No ``%*``. The stand-in ignores argv, and forwarding the probe's
        # prompt through cmd would let a metacharacter in it eat the launch.
        target.write_text(
            "@echo off\n"
            f"\"{sys.executable}\" \"{script}\"\n",
            encoding="utf-8",
        )
        return target
    path.write_text("#!/usr/bin/env python3\n" + source, encoding="utf-8")
    path.chmod(path.stat().st_mode | stat.S_IEXEC)
    return path


def test_the_probe_reads_what_the_process_recorded(tmp_path, monkeypatch):
    """The reader, end to end, against a binary that ignores `-m` and appends a row.
    Rows already in the file do not answer for this prompt."""
    usage = tmp_path / "runtime" / "usage"
    usage.mkdir(parents=True)
    _ledger(usage, "older", "qwen3.6-plus", stamp="2026-11-01T00:00:00.000Z")
    binary = _qwen_binary(tmp_path / "qwen", _FAKE_QWEN)
    monkeypatch.setenv("QWEN_FAKE_SERVED", "qwen3.7-plus")

    assert probe_served_model(str(binary), "qwen4-max", usage=usage, timeout=10) \
        == "qwen3.7-plus"


def test_a_probe_that_writes_nothing_is_not_the_request(tmp_path):
    binary = _qwen_binary(tmp_path / "qwen", "raise SystemExit(0)\n")
    assert probe_served_model(
        str(binary), "qwen4-max", usage=tmp_path / "runtime" / "usage", timeout=10,
    ) is None
