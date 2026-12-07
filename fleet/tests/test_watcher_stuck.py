"""`gbfleet until --on stuck` (GRPH-P115 D1): one unstick child per stuck drain and reason."""
from __future__ import annotations

import os

from gbfleet import watcher


class FakeView:
    def __init__(self, *rows: dict) -> None:
        self.rows = list(rows)
        self.alerts: list[tuple] = []

    def stuck(self):
        return [dict(r, alert_open=any(a[:2] == (r["drain"], r["reason"]) for a in self.alerts))
                for r in self.rows]

    def post_alert(self, drain, reason, text):
        self.alerts.append((drain, reason, text))


def _row(reason="stuck", **kw):
    return {"drain": "D1", "reason": reason, "prd": "P1", **kw}


def _cycle(view, tmp_path, started, logs):
    def start(drain, reason):
        started.append((drain, reason))
        (tmp_path / f"{watcher.stuck_key(drain, reason)}.pid").write_text(str(os.getpid()))
    return watcher.cycle_stuck(view, directory=tmp_path, start=start, log=logs.append)


def test_one_cycle_spawns_one_child_and_a_second_none_while_live(tmp_path):
    started, logs = [], []
    view = FakeView(_row())
    assert _cycle(view, tmp_path, started, logs) == ["D1--stuck"]
    assert _cycle(view, tmp_path, started, logs) == []
    assert len(started) == 1 and any("still running" in x for x in logs)


def test_same_reason_after_child_exit_posts_one_alert_and_no_second_child(tmp_path):
    started, logs = [], []
    view = FakeView(_row())
    (tmp_path / "D1--stuck.pid").write_text("999999999")  # exited
    for _ in range(3):
        assert _cycle(view, tmp_path, started, logs) == []
    assert started == [] and len(view.alerts) == 1


def test_waiting_drains_are_not_stuck_and_the_log_says_why(tmp_path):
    started, logs = [], []
    view = FakeView(_row("idle", ci_running=True), _row("review-unclaimed", live=True),
                    {**_row("idle"), "drain": "D2", "open_decision": True})
    for _ in range(3):
        _cycle(view, tmp_path, started, logs)
    assert started == []
    text = "\n".join(logs)
    assert "CI run is in progress" in text and "live child or lease" in text
    assert "wait:decision" in text


def test_idle_one_cycle_spawns_nothing_and_the_second_spawns_one(tmp_path):
    started, logs = [], []
    view = FakeView(_row("idle"))
    assert _cycle(view, tmp_path, started, logs) == []
    assert _cycle(view, tmp_path, started, logs) == ["D1--idle"]


def test_recorded_seat_blocks_spawn_and_expired_seat_does_not(tmp_path):
    started, logs = [], []
    assert _cycle(FakeView(_row(seat="unused")), tmp_path, started, logs) == []
    assert started == []
    assert _cycle(FakeView(_row(seat=None)), tmp_path, started, logs) == ["D1--stuck"]


def test_person_act_spawns_no_child_and_posts_one_alert(tmp_path):
    started, logs = [], []
    view = FakeView(_row(person_act="GRPH-9: owner-close needed"))
    for _ in range(3):
        _cycle(view, tmp_path, started, logs)
    assert started == [] and len(view.alerts) == 1
    assert "GRPH-9" in view.alerts[0][2]


def test_unstick_argv_names_drain_and_skill():
    argv = watcher.unstick_argv([], "D1", "stuck", ["claude"])
    assert argv[:2] == ["claude", "-p"] and "graphban-unstick" in argv[2] and "D1" in argv[2]
