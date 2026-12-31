"""GRPH-3432: an arbiter child's ending is read from its harness's own final error record."""
import json
from datetime import datetime, timezone
from pathlib import Path

import pytest

from gbfleet import arbiter_exit, watcher
from gbfleet.arbiter_exit import classify, reset_time

NOW = datetime(2026, 12, 31, 10, 0, tzinfo=timezone.utc)


def _out(tmp_path, result, is_error=True):
    p = tmp_path / "arbiter-w.out"
    p.write_text(json.dumps({"type": "result", "is_error": is_error, "result": result}) + "\n")
    return p


def test_quota_with_reset(tmp_path):
    p = _out(tmp_path, "You've hit your session limit · resets 12:20pm (America/New_York)")
    kind, at = classify(p, "claude", now=NOW)
    assert kind == "out_of_quota"
    assert at == "2026-12-31T17:20:00+00:00"


def test_quota_without_reset(tmp_path):
    assert classify(_out(tmp_path, "You've hit your session limit"), "claude", now=NOW) == (
        "out_of_quota", "")


def test_signed_out(tmp_path):
    assert classify(_out(tmp_path, "Not logged in · Please run /login"), "claude") == (
        "signed_out", "")


def test_ticket_text_in_a_normal_result_is_not_a_pause(tmp_path):
    p = _out(tmp_path, "the ticket says: session limit hit, quota exceeded", is_error=False)
    assert classify(p, "claude") == ("", "")
    assert classify(tmp_path / "missing.out", "claude") == ("", "")


def test_reset_time_unreadable():
    assert reset_time("resets whenever", NOW) == ""


class _View:
    def __init__(self):
        self.calls = []

    def record(self, **kw):
        self.calls.append(kw)
        return {}


def _reap(tmp_path, result, is_error, read_exit):
    (tmp_path / "w.arbiter").write_text(json.dumps(
        {"pid": 0, "token": None, "started": 0, "harness": "claude", "model": "m"}))
    _out(tmp_path, result, is_error)
    view = _View()
    watcher.reap_arbiters(view, tmp_path, log=lambda *_: None, read_exit=read_exit)
    return view.calls[0]


@pytest.mark.parametrize("clock, reset_at", [
    (datetime(2026, 12, 31, 20, 59, tzinfo=timezone.utc), "2026-12-31T21:00:00+00:00"),
    (datetime(2026, 12, 31, 21, 0, tzinfo=timezone.utc), "2027-01-01T21:00:00+00:00"),
    (datetime(2027, 6, 15, 10, 0, tzinfo=timezone.utc), "2027-06-15T21:00:00+00:00"),
])
def test_reap_reports_only_kind_and_reset(tmp_path, monkeypatch, clock, reset_at):
    class _Clock(datetime):
        @classmethod
        def now(cls, tz=None):
            return clock.astimezone(tz)

    monkeypatch.setattr(arbiter_exit, "datetime", _Clock)
    call = _reap(tmp_path, "You've hit your session limit · resets 9pm (UTC) sk-secret", True, True)
    assert call["ended"] == "out_of_quota"
    assert call["reset_at"] == reset_at
    assert "sk-secret" not in json.dumps(call)


def test_reap_normal_exit_and_per_project_form(tmp_path):
    assert _reap(tmp_path, "quota exceeded", False, True)["ended"] == "exited"
    assert _reap(tmp_path, "You've hit your session limit", True, False)["ended"] == "exited"
