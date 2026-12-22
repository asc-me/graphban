"""GRPH-2639. A `--line` cycle reads stale review holds and line membership once.

The pre-seat path used to call `get_item_details` once per review-held cluster (the
brief, ~7.5s on the box) and `search_items` four times for line keys. Whatever the
number of held clusters, this cycle makes one items read and no per-hold details.

Sabotage: in `_lift_stale_review_holds`, when `rows` is passed, call
`get_item_details` per review hold instead of using the row. This file's call-count
test goes red.
"""
from __future__ import annotations

from gbfleet import until
from gbfleet.until import run

from tests.test_supervisor import KEY, _factory
from tests.test_until import _clients

LINE = {"id": "GRPH-L1", "key": "GRPH-L1"}


def _hold(item: str, *, status: str = "review", blocked_by: list | None = None,
          line: str = "L") -> dict:
    return {
        "id": item, "status": status, "line_id": line,
        "review_claimed_by": "", "blocked_by": list(blocked_by or []),
    }


class _Counting:
    """A line cycle's server. Records every call.

    `get_item_details` returns a hold row, so restoring the per-item loop fails
    the count assertion rather than raising out of the fake.
    """

    def __init__(self, n: int) -> None:
        self.n = n
        self.calls: list[tuple[str, dict]] = []
        self.server_s = 0.0

    def call(self, tool, **kw):
        self.calls.append((tool, dict(kw)))
        if tool == "get_item_details":
            # A restored per-item loop lands here. The count assertion is what goes red.
            return _hold(str(kw.get("id") or ""))
        if tool == "collision_clusters":
            clusters = []
            for i in range(self.n):
                clusters.append({
                    "items": [f"S{i}"],
                    "held_by": ["review"],
                    "held_because": [{
                        "reserved": "review", "by": f"R{i}", "live_holder": None,
                        "held": [f"S{i}"],
                    }],
                })
            clusters.append({
                "items": ["ON", "OFF"],
                "held_by": ["review"],
                "held_because": [{
                    "reserved": "review", "by": "GONE", "live_holder": None,
                    "held": ["ON", "OFF"],
                }],
            })
            clusters.append({
                "items": ["WSIB"],
                "held_by": ["review"],
                "held_because": [{
                    "reserved": "review", "by": "HELD", "live_holder": None,
                    "held": ["WSIB"],
                }],
            })
            return {"clusters": clusters, "total": len(clusters)}
        if tool == "search_items":
            rows = [_hold(f"R{i}") for i in range(1, self.n)]
            rows.append(_hold("R0", status="next"))
            rows.extend(_hold(f"S{i}", status="next") for i in range(self.n))
            rows.append(_hold("GONE", status="next"))
            rows.append(_hold("ON", status="next"))
            rows.append(_hold("OFF", status="next", line="OTHER"))
            rows.append(_hold("HELD", blocked_by=["DEP"]))
            rows.append(_hold("WSIB", status="next"))
            return {"results": rows, "fields": [
                "id", "status", "line_id", "review_claimed_by", "blocked_by"]}
        raise AssertionError(tool)


def test_a_line_cycle_reads_items_once_however_many_holds():
    """Eight review holds, one gone, one withheld. One search_items. No details."""
    server = _Counting(8)
    got = until._clusters(server, None, "L")
    searches = [c for c in server.calls if c[0] == "search_items"]
    assert len(searches) == 1, server.calls
    assert searches[0][1].get("hold") is True
    assert searches[0][1].get("line_id") == "L"
    assert [c for c in server.calls if c[0] == "get_item_details"] == []
    clusters = [c for c in server.calls if c[0] == "collision_clusters"]
    assert len(clusters) == 1 and clusters[0][1].get("line_id") == "L"

    by_items = {tuple(c.get("items") or []): c for c in got["clusters"]}
    # R0 left review: its cluster is free and the holder is back in items.
    freed = by_items[("S0", "R0")]
    assert "held_by" not in freed
    # The other seven review rows are still in review with nobody on them.
    unstaffed = [c for c in got["clusters"] if c.get("review_unstaffed")]
    assert len(unstaffed) == 7
    # GONE frees the on-line sibling and drops the off-line one.
    gone = by_items[("ON", "GONE")]
    assert "OFF" not in gone["items"]
    # WITHHELD lifts the occupation: the sibling is offered, the holder is not.
    assert ("WSIB",) in by_items
    assert all("HELD" not in (c.get("items") or []) for c in got["clusters"])


def test_a_missing_hold_row_stays_held_without_a_details_read():
    """The batch was the read. An id it does not contain is unknown, not free,
    and not a reason to open get_item_details."""
    class _P:
        def call(self, tool, **kw):
            if tool == "collision_clusters":
                return {"clusters": [{
                    "items": ["S"],
                    "held_by": ["review"],
                    "held_because": [{
                        "reserved": "review", "by": "MISSING", "live_holder": None,
                        "held": ["S"],
                    }],
                }]}
            if tool == "search_items":
                return {"results": [_hold("S", status="next")]}
            raise AssertionError(tool)

    got = until._clusters(_P(), None, "L")
    assert got["clusters"][0].get("held_by") == ["review"]


def test_the_cycle_event_is_server_time_before_the_first_delegation(
        git_repo, tmp_path, scripts, state, monkeypatch):
    """A `--line` run logs `cycle` once, with server_s, before `delegated`."""
    events: list[tuple[str, dict]] = []
    monkeypatch.setattr(until.observe, "emit", lambda kind, **kw: events.append((kind, kw)))
    workspace = tmp_path / "ws"
    backlog = [{"id": "GRPH-1", "status": "next", "line_id": "GRPH-L1",
                "description": "## Acceptance\n- ok\n", "touchpoints": ["a.py"]}]
    planner, supervisor = _clients(workspace, maintenance_line=LINE, clusters=1,
                                   cluster_items=[["GRPH-1"]], backlog=backlog)
    result = run(
        git_repo, _factory(scripts, "works_then_exits"),
        planner, supervisor, api_key=KEY, server="http://gb.invalid", adapter="fake",
        state=state, workspace=workspace, poll=0, sleep=lambda _: None, empty_ticks=3,
        line="", limits=until.Limits(max_workers=1),
    )
    assert result.spawned >= 1, result.as_json()
    names = [name for name, _ in events]
    assert "cycle" in names and "delegated" in names
    assert names.index("cycle") < names.index("delegated")
    # The server-time event stays the first `cycle`. A later one is the GitHub
    # spend for that pass (GRPH-2635); it is not this event.
    cycle = next(fields for name, fields in events
                 if name == "cycle" and fields.get("detail") == "server time before first delegation")
    assert cycle["server_s"] < 120
    assert sum(1 for name, fields in events
               if name == "cycle" and fields.get("detail") == "server time before first delegation") == 1
