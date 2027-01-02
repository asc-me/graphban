"""A drain restarted by its service says a long-merged item once (GRPH-2320).

GRPH-1645 persisted the merge receipts a process had already said, but only when
`until.run` was handed a `state` directory. The CLI and the service never hand one, so
in production the receipts lived in memory, and a line drain restarted every poll
interval emitted `already merged and recorded` for every long-merged item on every
cycle: 350 events a cycle, a 226 MB log. These tests start the supervisor the way the
service does — no `state` — twice against the same default state root.
"""
from __future__ import annotations

import json
import tempfile
from pathlib import Path

import httpx
import pytest

from gbfleet import observe, until
from gbfleet.client import Graphban
from gbfleet.supervisor import Merger

from tests.test_idle_drain import PRD, _clients, _mcp
from tests.test_supervisor import KEY, _factory

LINE = "GRPH-L1"


def _merged_row(n: int, **extra) -> dict:
    return {
        "id": f"GRPH-{n}", "status": "done", **extra,
        "evidence": [{"kind": "url", "commit": f"{n:06d}abcdef",
                      "detail": f"merged by gbfleet: squash of #{n} landed as {n:06d}abcdef",
                      "url": f"https://example.test/pull/{n}"}],
    }


@pytest.fixture
def default_root(tmp_path: Path, monkeypatch) -> Path:
    """The default state root, moved under tmp_path so the real one is never touched."""
    root = tmp_path / "tmp"
    root.mkdir()
    monkeypatch.setattr(tempfile, "tempdir", str(root))
    return root


@pytest.fixture
def merge_events(monkeypatch) -> list[dict]:
    said: list[dict] = []
    real = observe.emit

    def spy(event, **fields):
        if event == "merge":
            said.append(fields)
        real(event, **fields)

    monkeypatch.setattr(observe, "emit", spy)
    return said


def _run_as_the_service(git_repo, scripts, workspace, planner, supervisor):
    # No `state=`: that is how `gbfleet until` and the service drain call it.
    return until.run(
        git_repo, _factory(scripts, "works_then_exits"),
        planner, supervisor, api_key=KEY, server="http://gb.invalid", adapter="fake",
        workspace=workspace, poll=0, sleep=lambda _: None,
        empty_ticks=1, prd=PRD, merge=True,
    )


def test_two_service_starts_say_each_long_merged_item_on_the_first_only(
    git_repo, tmp_path, scripts, default_root, merge_events,
):
    done = [_merged_row(n, prd_id=PRD) for n in range(1, 6)]
    workspace = tmp_path / "ws"

    planner, supervisor = _clients(workspace, [], done=done)
    first = _run_as_the_service(git_repo, scripts, workspace, planner, supervisor)
    assert first.reason == "idle", first.as_json()
    assert sorted(e["item"] for e in merge_events) == [f"GRPH-{n}" for n in range(1, 6)]
    assert all(e["skipped"] and "already merged and recorded" in e["detail"]
               for e in merge_events)
    # The receipts landed in the default root, keyed to this repository.
    saved = until.verified_merges_path(git_repo)
    assert default_root in saved.parents and saved.is_file()

    merge_events.clear()
    planner, supervisor = _clients(workspace, [], done=done)
    second = _run_as_the_service(git_repo, scripts, workspace, planner, supervisor)
    assert second.reason == "idle", second.as_json()
    assert merge_events == []


def test_a_newly_merged_item_is_still_said_once_after_a_restart(
    git_repo, tmp_path, scripts, default_root, merge_events,
):
    workspace = tmp_path / "ws"
    planner, supervisor = _clients(workspace, [], done=[_merged_row(1, prd_id=PRD)])
    _run_as_the_service(git_repo, scripts, workspace, planner, supervisor)
    assert [e["item"] for e in merge_events] == ["GRPH-1"]

    merge_events.clear()
    done = [_merged_row(1, prd_id=PRD), _merged_row(2, prd_id=PRD)]
    planner, supervisor = _clients(workspace, [], done=done)
    _run_as_the_service(git_repo, scripts, workspace, planner, supervisor)
    assert [e["item"] for e in merge_events] == ["GRPH-2"]
    assert "https://example.test/pull/2" in merge_events[0]["detail"]

    merge_events.clear()
    planner, supervisor = _clients(workspace, [], done=done)
    _run_as_the_service(git_repo, scripts, workspace, planner, supervisor)
    assert merge_events == []


def test_a_line_merger_in_a_fresh_process_reads_the_receipts_the_last_one_saved(
    git_repo, tmp_path, default_root, merge_events,
):
    """The `--line` scope the incident ran under: two Mergers, one per process."""
    rows = [_merged_row(n, line_id=LINE) for n in range(1, 4)]
    rows.append(_merged_row(9, line_id="GRPH-L2"))

    def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        if body.get("method") == "tools/list":
            return httpx.Response(200, json={"jsonrpc": "2.0", "id": body["id"],
                                             "result": {"tools": []}})
        return _mcp({"results": rows, "total": len(rows), "has_more": False}, body["id"])

    path = until.verified_merges_path(git_repo)

    def a_process() -> None:
        client = Graphban("http://gb.invalid", KEY, allowed={"search_items"},
                          transport=httpx.MockTransport(handler))
        merger = Merger(git_repo, client, enabled=True, line_id=LINE, verified_path=path)
        merger.tick(until.Wave())

    a_process()
    assert sorted(e["item"] for e in merge_events) == ["GRPH-1", "GRPH-2", "GRPH-3"]
    merge_events.clear()
    a_process()
    assert merge_events == []
