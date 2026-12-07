"""`gbfleet until --on prd-approved` (GRPH-P115 D1): one drain per approved, opted-in PRD."""
from __future__ import annotations

import os
import subprocess

from gbfleet import watcher


class FakeView:
    def __init__(self, *prds: dict) -> None:
        self._prds = list(prds)

    def prds(self) -> list[dict]:
        return self._prds


def _prd(pid="GRPH-P1", status="approved", opt=True, tasks=3) -> dict:
    return {"id": pid, "status": status, "watcher_opt_in": opt, "task_count": tasks}


def _run(view, tmp_path, started, logs):
    def start(prd):
        started.append(prd)
        (tmp_path / f"{prd}.pid").write_text(str(os.getpid()))  # a live pid
    return watcher.cycle(view, directory=tmp_path, start=start, log=logs.append)


def test_one_cycle_starts_one_drain_and_a_second_starts_none(tmp_path):
    started, logs = [], []
    view = FakeView(_prd())
    assert _run(view, tmp_path, started, logs) == ["GRPH-P1"]
    assert _run(view, tmp_path, started, logs) == []
    assert started == ["GRPH-P1"]
    assert any("already running" in line for line in logs)


def test_dead_drain_is_started_again(tmp_path):
    (tmp_path / "GRPH-P1.pid").write_text("999999999")
    started: list[str] = []
    assert _run(FakeView(_prd()), tmp_path, started, []) == ["GRPH-P1"]


def test_not_opted_in_not_approved_or_no_tasks_start_nothing_and_say_why(tmp_path):
    started, logs = [], []
    view = FakeView(_prd("A", opt=False), _prd("B", status="draft"), _prd("C", tasks=0))
    assert _run(view, tmp_path, started, logs) == []
    assert started == []
    text = "\n".join(logs)
    assert "A skipped: not opted in" in text
    assert "B skipped: status is 'draft'" in text
    assert "C skipped: no tasks filed" in text


def test_child_argv_swaps_on_for_prd():
    argv = ["--repo", "/r", "--on", "prd-approved", "--server", "http://s", "--adapter", "claude"]
    assert watcher.child_argv(argv, "GRPH-P1") == [
        "--repo", "/r", "--server", "http://s", "--adapter", "claude", "--prd", "GRPH-P1"]
    assert watcher.child_argv(["--on=prd-approved", "--repo", "/r"], "P") == [
        "--repo", "/r", "--prd", "P"]


def test_spawn_drain_records_a_live_pid(tmp_path, monkeypatch):
    seen = {}

    class P:
        pid = os.getpid()

    monkeypatch.setattr(subprocess, "Popen", lambda cmd, **kw: seen.update(cmd=cmd) or P())
    watcher.spawn_drain(["--on", "prd-approved", "--repo", "/r"], tmp_path, "GRPH-P1")
    assert seen["cmd"][1:] == ["until", "--repo", "/r", "--prd", "GRPH-P1"]
    assert watcher.drain_running(tmp_path, "GRPH-P1")
