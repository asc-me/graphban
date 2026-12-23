"""GRPH-2619: a line or shared drain that keeps exiting without progress tells a person.

Retrospective on GRPH-2614 (2026-12-17): after the 0.18.75 upgrade both GRPH-L1 line drains
exited `stall` every 15-30 minutes for hours with `spawned 0`. Their services restarted them
each time and nothing reached a person — the no-progress backstop counts passes that seated
children, and a stall exit seats none; `notify_outcome` posts only for a PRD. This counts the
run EXITS themselves, one record per repository and scope, and raises one notice after two
failing runs in a row, cleared by the next run that moves.

Sabotage (each fails the run-level tests below, which drive the real `run`):
- skip the line/drain branch in `until.run._stamp` (never call `note_stall_exit`): no notice
  is posted however many runs stall.
- `note_stall_exit` never marks `noticed`: every failing run past the second posts again.
- drop the progress reset: a healthy run leaves the stall notice standing.
"""
from __future__ import annotations

from pathlib import Path

import pytest

from gbfleet import service, until, watchdog
from gbfleet.drain_outcome import STALLED, WORKING
from gbfleet.supervisor import Limits
from gbfleet.until import Report, run
from gbfleet.until_notices import (
    STALL_EXIT_AFTER, note_stall_exit, stall_exits_path, stall_exits_record,
)

from tests.test_supervisor import KEY, _factory
from tests.test_until import _clients
from tests.test_until_drain_record import Board, Ledger, _drain_clients, _scope

LINE = {"id": "GRPH-L1", "key": "GRPH-L1"}
#: What the watchdog's stuck-frame sampler records (GRPH-2617) and a `stall` exit carries.
FRAME = "stuck in collision_clusters (RPC)"


@pytest.fixture
def service_env(monkeypatch, tmp_path):
    """This process runs as the installed service `drain`, so notices reach its record."""
    monkeypatch.setattr(service, "CONFIG_DIR", tmp_path / "svc")
    monkeypatch.setenv(until._SERVICE_NAME_ENV, "drain")
    monkeypatch.setenv(until._SERVICE_EVERY_ENV, "300")
    return "drain"


def _exit(reason: str, *, spawned: int = 0, detail: str = "") -> Report:
    ok = reason in ("idle", "idle-with-waits")
    return Report(ok=ok, reason=reason, exit=0 if ok else 1, spawned=spawned, detail=detail)


def _note(report, *, name="GRPH-L1", kind="line", repo, state, notices):
    return note_stall_exit(report, name=name, kind=kind, scope=name, repo=repo, state=state,
                           on_notice=notices.append)


# ---- the counter ------------------------------------------------------------------------------

def test_three_stalled_line_runs_post_one_notice_then_a_healthy_run_clears_it(
    git_repo: Path, state: Path, service_env,
):
    """THE ACCEPTANCE WALK: three stalled runs, then a healthy one. One notice, then cleared."""
    notices: list[dict] = []
    path = stall_exits_path(git_repo, state, scope="GRPH-L1")
    for n in (1, 2, 3):
        got = _note(_exit("stall", detail=FRAME), repo=git_repo, state=state, notices=notices)
        assert stall_exits_record(path)["count"] == n
        if n == STALL_EXIT_AFTER:
            assert got is not None and len(notices) == 1
        else:
            assert got is None, notices
    notice = notices[0]
    assert notice["drain"] == "GRPH-L1" and notice["kind"] == "line"
    assert notice["outcome"] == STALLED and notice["reason"] == "stall"
    assert notice["detail"] == FRAME and notice["count"] == STALL_EXIT_AFTER
    assert notice["since"] and notice["stalled_for"] >= 0
    assert notice["open"][0]["item"] == "GRPH-L1"
    assert FRAME in notice["open"][0]["reason"]
    assert service.last_notice(service_env)["outcome"] == STALLED

    got = _note(_exit("idle"), repo=git_repo, state=state, notices=notices)
    assert got is None and len(notices) == 1  # the clear is recorded, not re-hooked
    assert stall_exits_record(path) == {}
    assert service.last_notice(service_env)["outcome"] == WORKING


def test_three_stalled_drain_runs_name_the_record(git_repo: Path, state: Path, service_env):
    notices: list[dict] = []
    for _ in range(3):
        _note(_exit("stall", detail=FRAME), name="main", kind="drain",
              repo=git_repo, state=state, notices=notices)
    assert len(notices) == 1, notices
    assert notices[0]["drain"] == "main" and notices[0]["kind"] == "drain"
    assert service.last_notice(service_env)["open"][0]["item"] == "main"
    _note(_exit("idle"), name="main", kind="drain", repo=git_repo, state=state, notices=notices)
    assert len(notices) == 1
    assert service.last_notice(service_env)["outcome"] == WORKING


def test_a_single_stall_then_a_healthy_run_posts_nothing(git_repo: Path, state: Path, service_env):
    notices: list[dict] = []
    _note(_exit("stall", detail=FRAME), repo=git_repo, state=state, notices=notices)
    _note(_exit("idle"), repo=git_repo, state=state, notices=notices)
    assert notices == []
    assert service.last_notice(service_env) is None
    assert stall_exits_record(stall_exits_path(git_repo, state, scope="GRPH-L1")) == {}


def test_a_stall_that_seated_work_is_progress_not_a_stall(git_repo: Path, state: Path, service_env):
    notices: list[dict] = []
    # A run that seated a child moved, even when it later stalled: it never counts.
    _note(_exit("stall", spawned=1, detail=FRAME), repo=git_repo, state=state, notices=notices)
    assert stall_exits_record(stall_exits_path(git_repo, state, scope="GRPH-L1")) == {}
    # ... and it clears a notice an earlier streak raised.
    for _ in range(STALL_EXIT_AFTER):
        _note(_exit("stall", detail=FRAME), repo=git_repo, state=state, notices=notices)
    assert len(notices) == 1
    _note(_exit("stall", spawned=1, detail=FRAME), repo=git_repo, state=state, notices=notices)
    assert len(notices) == 1
    assert service.last_notice(service_env)["outcome"] == WORKING


def test_a_cap_or_wait_exit_neither_counts_nor_clears(git_repo: Path, state: Path, service_env):
    notices: list[dict] = []
    path = stall_exits_path(git_repo, state, scope="GRPH-L1")
    _note(_exit("stall", detail=FRAME), repo=git_repo, state=state, notices=notices)
    for reason in ("cap", "waiting", "vendor_limit", "merge-pending"):
        _note(_exit(reason), repo=git_repo, state=state, notices=notices)
        assert stall_exits_record(path)["count"] == 1
    _note(_exit("stall", detail=FRAME), repo=git_repo, state=state, notices=notices)
    assert len(notices) == 1 and notices[0]["count"] == STALL_EXIT_AFTER


# ---- the CALL: the real `run`, exit boundary and all -------------------------------------------

def _stalled_loop(*_a, **_k):
    raise watchdog.Stalled(FRAME)


def _line_run(git_repo, workspace, state, notices, *, planner, supervisor, scripts):
    return run(
        git_repo, _factory(scripts, "works_then_exits"), planner, supervisor,
        api_key=KEY, server="http://gb.invalid", adapter="fake", state=state,
        workspace=workspace, poll=0, sleep=lambda _: None, empty_ticks=3,
        line="", limits=Limits(max_workers=1), on_notice=notices.append,
    )


def test_three_stalled_line_runs_raise_one_notice_through_run(
    git_repo: Path, tmp_path: Path, scripts, state: Path, service_env, monkeypatch,
):
    """Three `until --line` processes that exit `stall` with spawned 0, as the service
    restarts them: one notice naming the line, the reason and the stuck frame. A fourth
    run that exits idle clears it. Sabotage: skip the line/drain branch in `_stamp`."""
    workspace = tmp_path / "ws"
    planner, supervisor = _clients(workspace, maintenance_line=LINE)
    notices: list[dict] = []
    with monkeypatch.context() as m:
        m.setattr(until, "_loop", _stalled_loop)
        for n in (1, 2, 3):
            result = _line_run(git_repo, workspace, state, notices,
                               planner=planner, supervisor=supervisor, scripts=scripts)
            assert result.reason == "stall" and result.spawned == 0, result.as_json()
            assert len(notices) == (1 if n >= STALL_EXIT_AFTER else 0), notices
    assert notices[0]["drain"] == "GRPH-L1" and notices[0]["kind"] == "line"
    assert notices[0]["reason"] == "stall" and notices[0]["detail"] == FRAME
    assert service.last_notice(service_env)["outcome"] == STALLED

    result = _line_run(git_repo, workspace, state, notices,
                       planner=planner, supervisor=supervisor, scripts=scripts)
    assert result.reason == "idle", result.as_json()
    assert len(notices) == 1
    assert service.last_notice(service_env)["outcome"] == WORKING
    assert stall_exits_record(stall_exits_path(git_repo, state, scope="GRPH-L1")) == {}


def test_three_stalled_drain_runs_raise_one_notice_naming_the_record(
    git_repo: Path, tmp_path: Path, scripts, state: Path, service_env, monkeypatch,
):
    """The same walk for `until --drain`: the notice names the record, not a scope."""
    workspace = tmp_path / "ws"
    board = Board(Ledger([_scope("GRPH-P1")]))
    planner, supervisor = _drain_clients(workspace, board)
    notices: list[dict] = []

    def _drain_run():
        return run(
            git_repo, _factory(scripts, "works_then_exits"), planner, supervisor,
            api_key=KEY, server="http://gb.invalid", adapter="fake", state=state,
            workspace=workspace, poll=0, sleep=lambda _: None, empty_ticks=3,
            drain="main", limits=Limits(max_workers=1), on_notice=notices.append,
        )

    with monkeypatch.context() as m:
        m.setattr(until, "_loop", _stalled_loop)
        for n in (1, 2, 3):
            result = _drain_run()
            assert result.reason == "stall" and result.spawned == 0, result.as_json()
            assert len(notices) == (1 if n >= STALL_EXIT_AFTER else 0), notices
    assert notices[0]["drain"] == "main" and notices[0]["kind"] == "drain"
    assert notices[0]["detail"] == FRAME
    assert service.last_notice(service_env)["open"][0]["item"] == "main"

    result = _drain_run()
    assert result.reason == "idle", result.as_json()
    assert len(notices) == 1
    assert service.last_notice(service_env)["outcome"] == WORKING
    assert stall_exits_record(stall_exits_path(git_repo, state, scope="main")) == {}
