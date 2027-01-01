"""`gbfleet until --on spec-review`: starting the spec reviewer (GRPH-3468, P165 "The reviewer").

Sabotage: make `cycle_spec_reviews` skip its `record.exists()` check and
`test_a_spec_already_being_reviewed_starts_no_second_reviewer` fails; drop the back-off test in
the same function and `test_a_review_that_ended_without_a_result_waits_out_its_back_off` fails.
"""
from __future__ import annotations

import json
import os
import subprocess
import sys

import pytest

from gbfleet import watcher
from gbfleet.client import ObservationRefused


@pytest.fixture(autouse=True)
def _start_tokens(monkeypatch):
    if watcher._start_token(os.getpid()) is None:
        monkeypatch.setattr(watcher, "_start_token",
                            lambda pid: f"fake-{pid}" if watcher._alive(pid) else None)


class View:
    def __init__(self, rows):
        self.rows = rows

    def waiting(self):
        return self.rows


def _row(slug="auth-flow", version="v1.0"):
    return {"slug": slug, "spec_version": version}


def _cycle(view, tmp_path, started, **kw):
    return watcher.cycle_spec_reviews(
        view, directory=tmp_path, log=lambda _m: None,
        start=lambda slug, version: started.append((slug, version)), **kw)


def test_one_waiting_review_starts_one_reviewer(tmp_path):
    started: list = []
    got = _cycle(View([_row()]), tmp_path, started)
    assert got == ["auth-flow"] and started == [("auth-flow", "v1.0")]


def test_a_spec_already_being_reviewed_starts_no_second_reviewer(tmp_path):
    started: list = []
    proc = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(30)"])
    try:
        record = tmp_path / f"auth-flow{watcher.SPEC_REVIEW_FILE}"
        record.write_text(json.dumps({
            "pid": proc.pid, "token": watcher._start_token(proc.pid),
            "started": __import__("time").time(), "spec_version": "v1.0"}))
        assert _cycle(View([_row()]), tmp_path, started) == []
        assert started == [] and record.exists()
    finally:
        proc.kill()
        proc.wait()


def test_a_review_that_ended_without_a_result_waits_out_its_back_off(tmp_path):
    started: list = []
    clock = [1000.0]
    record = tmp_path / f"auth-flow{watcher.SPEC_REVIEW_FILE}"
    # A child that is gone (no live pid) while its spec still waits: it ended with no review.
    record.write_text(json.dumps({"pid": 2 ** 22 + 7, "token": "gone", "started": 900.0,
                                  "spec_version": "v1.0"}))
    assert _cycle(View([_row()]), tmp_path, started, now=lambda: clock[0]) == []
    assert started == [] and not record.exists()
    clock[0] += watcher.SPEC_REVIEW_BACKOFF - 1
    assert _cycle(View([_row()]), tmp_path, started, now=lambda: clock[0]) == []
    assert started == []
    clock[0] += 2
    assert _cycle(View([_row()]), tmp_path, started, now=lambda: clock[0]) == ["auth-flow"]
    assert started == [("auth-flow", "v1.0")]


def test_a_new_spec_version_is_not_held_by_an_old_back_off(tmp_path):
    started: list = []
    (tmp_path / f"auth-flow{watcher.SPEC_REVIEW_ENDED}").write_text(
        json.dumps({"ended": 1000.0, "spec_version": "v1.0"}))
    assert _cycle(View([_row(version="v2.0")]), tmp_path, started,
                  now=lambda: 1001.0) == ["auth-flow"]


def test_a_reviewed_spec_clears_its_back_off(tmp_path):
    ended = tmp_path / f"auth-flow{watcher.SPEC_REVIEW_ENDED}"
    ended.write_text(json.dumps({"ended": 1000.0, "spec_version": "v1.0"}))
    assert _cycle(View([]), tmp_path, []) == [] and not ended.exists()


def test_a_box_without_the_route_starts_nothing(tmp_path):
    started: list = []
    assert _cycle(View(None), tmp_path, started) == [] and started == []


def test_a_start_that_fails_is_tried_again_next_cycle(tmp_path):
    calls: list = []

    def start(slug, version):
        calls.append(slug)
        raise ObservationRefused("refused", status=500)

    for _ in range(2):
        assert watcher.cycle_spec_reviews(View([_row()]), directory=tmp_path,
                                          log=lambda _m: None, start=start) == []
    assert calls == ["auth-flow", "auth-flow"]


def test_the_default_child_is_limited_to_the_reviewers_tools():
    argv = watcher.spec_review_argv([], "auth-flow", "v1.0", ["claude"], seat_file="/s",
                                    mcp_config="/c.json")
    grant = argv[argv.index("--allowedTools") + 1]
    assert "mcp__graphban__record_spec_review" in grant and "claim_next" not in grant
    assert "Bash" in argv[argv.index("--disallowedTools") + 1]


def test_the_spawned_child_never_carries_the_watchers_key(tmp_path):
    with pytest.raises(OSError):
        watcher.spawn_spec_review(
            ["echo", "{prompt}", "WATCHERKEY"], tmp_path, "auth-flow", "v1.0", code="c",
            seat_id="s", key="reviewer-key", server="http://x", watcher_key="WATCHERKEY")
