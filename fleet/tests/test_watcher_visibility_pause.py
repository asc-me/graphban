"""A standing watcher's notices and pause (GRPH-2292, P115 D3).

Sabotage: make `watcher.paused_now` always return False and
`test_paused_watcher_starts_nothing_and_logs_it` fails; drop the `notify("started", ...)` in
`watch.begin` and `test_start_and_idle_finish_each_notify_once` fails.
"""
from __future__ import annotations

import pytest

from gbfleet import watcher

REC = watcher.drain_record_name(watcher.PRD_APPROVED)


class FakeView:
    def __init__(self, *prds):
        self._prds = list(prds)

    def prds(self):
        return self._prds


class Record:
    """The watcher's one drain record (GRPH-2729), in memory."""

    name = REC

    def __init__(self):
        self.scopes: list[str] = []

    def prds(self):
        return list(self.scopes)

    def add(self, prd):
        self.scopes.append(prd)

    def remove(self, prd):
        self.scopes.remove(prd)


class Child:
    def __init__(self, code):
        self.code = code

    def poll(self):
        return self.code


PRD = {"id": "GRPH-P1", "status": "approved", "watcher_opt_in": True, "task_count": 2}


def test_start_and_idle_finish_each_notify_once(tmp_path):
    seen, started = [], []

    def start(rec, merge_prds=()):
        started.append(rec)
        return Child(0)

    watcher.watch(FakeView(PRD), directory=tmp_path, start=start, every=1, sleep=lambda s: None,
                  record=Record(), log=lambda m: None,
                  announce=lambda kind, subject: seen.append((kind, subject)))
    assert seen == [("started", REC), ("idle", REC)]


def test_a_failed_drain_notifies_stuck(tmp_path):
    seen = []
    watcher.watch(FakeView(PRD), directory=tmp_path,
                  start=lambda rec, merge_prds=(): Child(3), every=1,
                  record=Record(), sleep=lambda s: None, log=lambda m: None,
                  announce=lambda kind, subject: seen.append((kind, subject)))
    assert seen == [("started", REC), ("stuck", REC)]


def test_paused_watcher_starts_nothing_and_logs_it(tmp_path):
    started, logs, seen = [], [], []
    watcher.watch(FakeView(PRD), directory=tmp_path,
                  start=lambda rec, merge_prds=(): started.append(rec),
                  every=1, record=Record(), sleep=lambda s: None, log=logs.append,
                  paused=lambda: True,
                  announce=lambda kind, subject: seen.append(kind))
    assert started == [] and seen == []
    assert any("paused" in line for line in logs)


def test_unreadable_pause_does_not_stop_the_watcher(tmp_path):
    logs = []

    def boom():
        raise RuntimeError("server down")

    assert watcher.paused_now(boom, logs.append) is False
    assert "could not read its pause state" in logs[0]


# ---- the cycle report (GRPH-2342): Home tells a silent watcher from zero stalled drains -------

def test_every_unpaused_cycle_reports_and_a_paused_one_does_not(tmp_path):
    reports = []
    watcher.watch(FakeView(), directory=tmp_path, start=lambda rec, merge_prds=(): Child(0),
                  every=1, record=Record(), sleep=lambda s: None, log=lambda m: None,
                  report=lambda: reports.append(1))
    assert reports == [1]
    reports.clear()
    watcher.watch(FakeView(), directory=tmp_path, start=lambda rec, merge_prds=(): Child(0),
                  every=1, record=Record(), sleep=lambda s: None, log=lambda m: None,
                  paused=lambda: True, report=lambda: reports.append(1))
    assert reports == []


def test_a_report_that_does_not_land_does_not_stop_the_cycle(tmp_path):
    started, logs = [], []

    def boom():
        raise RuntimeError("server down")

    watcher.watch(FakeView(PRD), directory=tmp_path,
                  start=lambda rec, merge_prds=(): (started.append(rec), Child(0))[1], every=1,
                  record=Record(), sleep=lambda s: None, log=logs.append, report=boom)
    assert started == [REC]
    assert any("cycle report did not land" in line for line in logs)


def test_the_client_posts_the_report_to_its_fixed_path():
    from gbfleet.client import WATCHER_REPORT_PATH, Graphban

    sent = []

    class C(Graphban):
        def _post(self, path, payload, *, timeout, strict=False):
            sent.append((path, payload))
            return {"ok": True}

    c = C(base_url="http://x", api_key="k", project_id="p1")
    c.post_watcher_report(watcher="watch-stuck-", event="stuck", every=300)
    assert sent == [(WATCHER_REPORT_PATH, {"watcher": "watch-stuck-", "event": "stuck",
                                           "every": 300, "project_id": "p1"})]
