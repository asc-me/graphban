"""A stall names the frame the loop was stuck in, not only "last action: start" (GRPH-2617).

The 2026-12-17 drains exited `no progress for ~1600s; last action: start` for hours. A
SIGUSR1 dump placed them in `supervisor.sync_cross_project_waits` → `get_item_details`, but
only because a person sent the signal. These tests block the loop's thread inside that call,
past the stall window, through the real client, and read what the exit says.
"""
from __future__ import annotations

import io
import json
import time

import httpx
import pytest

from gbfleet import observe
from gbfleet import watchdog as watchdog_mod
from gbfleet.client import Graphban
from gbfleet.supervisor import sync_cross_project_waits

#: Longer than the stall window below, so the call is still in flight past it.
BLOCK_S = 0.9
STALL_S = 0.4


def _reply(request_id, payload: dict) -> httpx.Response:
    return httpx.Response(200, json={"jsonrpc": "2.0", "id": request_id, "result": {
        "content": [{"type": "text", "text": json.dumps(payload)}],
        "structuredContent": payload}})


def _server(request: httpx.Request) -> httpx.Response:
    """One open item in `next`; its brief takes `BLOCK_S` to come back.

    The pass then searches the other statuses. Those later calls are instant, and a sample
    that lands in one of them (in flight 0.0s) is what CI at c3c05dd4 reported instead of
    this brief. `test_a_later_shorter_call_does_not_replace_where_the_stall_was_spent`
    pins that without waiting on the scheduler.
    """
    body = json.loads(request.content)
    params = body.get("params") or {}
    tool, args = params.get("name"), params.get("arguments") or {}
    if tool == "search_items":
        rows = ([{"id": "GRPH-1", "status": "next", "prd_id": "PRD-1"}]
                if args.get("status") == "next" and not args.get("offset") else [])
        return _reply(body["id"], {"results": rows, "total": len(rows)})
    if tool == "get_item_details":
        time.sleep(BLOCK_S)
        return _reply(body["id"], {"id": "GRPH-1", "blocker": "",
                                   "brief": {"cross_project_waits": []}})
    return _reply(body["id"], {})


def _events(buf: io.StringIO) -> list[dict]:
    return [json.loads(line) for line in buf.getvalue().splitlines() if line.startswith("{")]


@pytest.fixture
def log(tmp_path):
    buf = io.StringIO()
    observe.configure(tmp_path, stream=buf)
    return buf


@pytest.fixture
def err(monkeypatch):
    buf = io.StringIO()
    monkeypatch.setattr(watchdog_mod, "_dump_file", buf)
    return buf


def _stall_in_sync(cycles: int = 1) -> tuple[watchdog_mod.Stalled, watchdog_mod.Watchdog]:
    """The loop's shape: do the cycle's work, then `check`. The work blocks past the window."""
    client = Graphban(base_url="http://graphban.test", api_key="k",
                      transport=httpx.MockTransport(_server), deadline=5.0,
                      allowed=frozenset({"search_items", "get_item_details", "update_item"}))
    dog = watchdog_mod.Watchdog(STALL_S)
    dog.start_sampler(every=0.05)
    try:
        for _ in range(cycles):
            sync_cross_project_waits(client, prd="PRD-1")
            try:
                dog.check(live=False)
            except watchdog_mod.Stalled as exc:
                stalled = exc
                continue
            raise AssertionError("the watchdog did not fire past its window")
    finally:
        dog.stop_sampler()
        client.close()
    return stalled, dog


def test_the_stall_exit_names_the_function_and_the_rpc_in_flight(log, err):
    exc, _ = _stall_in_sync()
    detail = str(exc)
    assert "stuck in" in detail, detail
    assert "supervisor.sync_cross_project_waits" in detail, detail
    assert "get_item_details" in detail, detail
    assert "RPC in flight" in detail, detail
    # The frame `check` ran in is not where it was stuck.
    assert "watchdog" not in detail.split("; last action")[0], detail

    stall = [e for e in _events(log) if e["event"] == "stall"]
    assert len(stall) == 1, stall
    assert "supervisor.sync_cross_project_waits" in stall[0]["stuck_in"]
    assert stall[0]["rpc"] == "get_item_details"
    assert stall[0]["rpc_in_flight"] >= STALL_S


def test_the_full_stack_goes_to_the_err_log_once(log, err):
    _, dog = _stall_in_sync(cycles=2)
    text = err.getvalue()
    assert text.count("gbfleet stall: loop thread stack") == 1, text
    assert "sync_cross_project_waits" in text and "_post_within" in text, text


def test_a_later_shorter_call_does_not_replace_where_the_stall_was_spent(log, err, monkeypatch):
    """The read that made CI red: after the window, a search that just started is not the stall.

    No threads and no sleep. The first read is the blocked brief; the second is the search
    the wait pass does after that brief returns. `check` only runs once the brief has returned.
    """
    clock = [0.0]
    dog = watchdog_mod.Watchdog(STALL_S, lambda: clock[0])
    reads = [
        watchdog_mod.Where(
            ["supervisor.sync_cross_project_waits", "supervisor._absorb_wait"],
            "get_item_details", BLOCK_S, "stack-brief"),
        watchdog_mod.Where(
            ["supervisor._search_status", "supervisor._search_status_pages"],
            "search_items", 0.0, "stack-search"),
    ]
    monkeypatch.setattr(watchdog_mod, "where_is", lambda ident: reads.pop(0))
    clock[0] = STALL_S / 2
    dog.sample()
    clock[0] = STALL_S + 0.1
    dog.sample()
    with pytest.raises(watchdog_mod.Stalled) as exc:
        dog.check(live=False)
    detail = str(exc.value)
    assert "get_item_details" in detail, detail
    assert "sync_cross_project_waits" in detail, detail
    assert "search_items" not in detail, detail
    stall = [e for e in _events(log) if e["event"] == "stall"]
    assert stall[0]["rpc"] == "get_item_details"
    assert stall[0]["rpc_in_flight"] >= STALL_S


def test_progress_clears_the_place(log, err):
    clock = [0.0]
    dog = watchdog_mod.Watchdog(10, lambda: clock[0])
    dog.stuck = watchdog_mod.Where(["supervisor.x"], "get_item_details", 1.0, "stack")
    dog.progress("cycle")
    clock[0] += 11
    with pytest.raises(watchdog_mod.Stalled) as exc:
        dog.check(live=False)
    assert str(exc.value) == "no progress for 11s; last action: cycle"
    assert err.getvalue() == ""


def test_run_starts_and_stops_the_sampler(monkeypatch, tmp_path, git_repo):
    import gbfleet.until as until_mod

    seen = []
    monkeypatch.setattr(watchdog_mod.Watchdog, "start_sampler",
                        lambda self, every=1.0: seen.append("start"))
    monkeypatch.setattr(watchdog_mod.Watchdog, "stop_sampler",
                        lambda self: seen.append("stop"))
    monkeypatch.setattr(until_mod, "resolve_wave_base",
                        lambda *a, **k: (_ for _ in ()).throw(watchdog_mod.Stalled("stop")))

    class _Down:
        allowed = frozenset()

        def call(self, tool, /, **kw):
            raise AssertionError(tool)

    report = until_mod.run(git_repo, lambda *a: None, _Down(), _Down(), api_key="k",
                           server="http://x", adapter="", state=tmp_path / "state")
    assert report.reason == "stall"
    assert seen == ["start", "stop"]
