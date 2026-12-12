"""Review coverage comes from the drain record (GRPH-2398, PRD GRPH-P122 "Merge and review").

A planner that serves a drain record declares the RECORD (`capabilities.scope.drain`) and
nothing else. The review-ready watcher reads that record's scopes from `fleet_status.drains`
every cycle, so a PRD `add_to_drain` wrote is covered on the next cycle and one
`remove_from_drain` took out is the watcher's again, with no list on the planner to keep in
step. The roster and drain rows below are the shapes `fleet_status(view="full")` returns
(`list_agents`, `drains.payload`).

Sabotage anchors: drop the `DRAIN_RECORD` branch from `ReviewServerView.drain_scopes` and
every "is covered" test starts a reviewer; make `_record_scopes` answer `set()` when the
drain records were not read and `test_unread_drain_records_start_nothing_scoped` starts one.
"""
from __future__ import annotations

import os

from gbfleet import watcher

from tests.test_watcher_review_ready import _agent, _item


def _drain(name="main", *scopes, did="d-1"):
    """A drain record as `drains.payload` renders it; `scopes` are (key, kind) pairs."""
    return {"id": did, "name": name, "project_id": "p", "repo": None, "repo_known": False,
            "max_workers": None, "spend_cap": None, "merge": False, "tiers": {}, "allows": [],
            "scopes": [{"scope": key, "kind": kind, "priority": 0, "tiers": {}, "allow": [],
                        "max_seats": None, "added_by": "ag-planner", "added_at": None}
                       for key, kind in scopes],
            "merger": {"agent_id": None, "expires_at": None, "live": False}}


class _Server:
    """`fleet_status` and `search_items` as the watcher's credential reads them. `drains` is
    the project's drain records; None plays a server whose reply has no such key."""

    def __init__(self, items, agents, drains):
        self.items, self.agents, self.drains = items, agents, drains

    def call(self, tool, **kw):
        if tool == "search_items":
            assert kw.get("status") == "review"
            return {"results": self.items, "total": len(self.items), "fields": "full"}
        if tool == "fleet_status":
            assert kw.get("view") == "full"  # only `full` carries capabilities
            reply = {"agents": self.agents, "view": "full"}
            if self.drains is not None:
                reply["drains"] = self.drains
            return reply
        raise AssertionError(tool)


def _cycle(server, tmp_path, name="a"):
    """One review-ready cycle in its own state directory: (item ids started, log lines)."""
    directory = tmp_path / name
    directory.mkdir()
    logs: list[str] = []

    def start(item, code):
        (directory / f"review-{item}.pid").write_text(str(os.getpid()))

    view = watcher.ReviewServerView(server, log=logs.append)
    got = watcher.review_cycle(view, adapter="claude", model="sonnet", directory=directory,
                               mint=lambda row: "CODE", start=start, log=logs.append)
    return got, logs


def _planner(drain="main", **kw):
    return _agent("ag-drain", scope={watcher.DRAIN_RECORD: drain}, **kw)


BUILDER = _agent("ag-builder", state="offline", vendor="xai")


def test_every_scope_of_the_served_drain_record_is_covered(tmp_path):
    # One planner, one record, two PRDs and the line: none of them is on the planner.
    drains = [_drain("main", ("GRPH-P1", "prd"), ("GRPH-P2", "prd"), ("GRPH-L1", "line"))]
    items = [_item("GRPH-1", prd="GRPH-P1"), _item("GRPH-2", prd="GRPH-P2"),
             _item("GRPH-3", prd=None, line="GRPH-L1"), _item("GRPH-4", prd="GRPH-P9")]
    got, logs = _cycle(_Server(items, [BUILDER, _planner()], drains), tmp_path)
    assert got == ["GRPH-4"]  # the one PRD the record does not hold
    assert any("GRPH-1 skipped: PRD GRPH-P1 has a live drain" in line for line in logs)
    assert any("GRPH-2 skipped: PRD GRPH-P2 has a live drain" in line for line in logs)
    assert any("GRPH-3 skipped: line GRPH-L1 has a live drain" in line for line in logs)


def test_a_scope_added_to_the_record_is_covered_on_the_next_cycle(tmp_path):
    # The planner registered once, before GRPH-P2 joined. Nothing about it changes.
    agents = [BUILDER, _planner()]
    server = _Server([_item("GRPH-2", prd="GRPH-P2")], agents, [_drain("main", ("GRPH-P1", "prd"))])
    assert _cycle(server, tmp_path, "before")[0] == ["GRPH-2"]
    server.drains = [_drain("main", ("GRPH-P1", "prd"), ("GRPH-P2", "prd"))]  # add_to_drain
    assert server.agents is agents
    got, logs = _cycle(server, tmp_path, "after")
    assert got == [] and any("PRD GRPH-P2 has a live drain" in line for line in logs)


def test_a_scope_removed_from_the_record_is_the_watchers_again(tmp_path):
    server = _Server([_item("GRPH-1")], [BUILDER, _planner()],
                     [_drain("main", ("GRPH-P1", "prd"), ("GRPH-P2", "prd"))])
    assert _cycle(server, tmp_path, "before")[0] == []
    server.drains = [_drain("main", ("GRPH-P2", "prd"))]  # remove_from_drain GRPH-P1
    assert _cycle(server, tmp_path, "after")[0] == ["GRPH-1"]


def test_only_the_served_record_covers_and_it_is_found_by_name_or_id(tmp_path):
    drains = [_drain("main", ("GRPH-P1", "prd"), did="d-1"),
              _drain("other", ("GRPH-P2", "prd"), did="d-2")]
    items = [_item("GRPH-1", prd="GRPH-P1"), _item("GRPH-2", prd="GRPH-P2")]
    # Nobody serves `other`: a record alone is not a live drain.
    assert _cycle(_Server(items, [BUILDER, _planner("main")], drains), tmp_path, "a")[0] \
        == ["GRPH-2"]
    assert _cycle(_Server(items, [BUILDER, _planner("d-2")], drains), tmp_path, "b")[0] \
        == ["GRPH-1"]


def test_a_record_nobody_live_serves_covers_nothing(tmp_path):
    drains = [_drain("main", ("GRPH-P1", "prd"))]
    for name, planner in (("dead", _planner(state="offline")),
                          ("retired", _planner(retired=True))):
        got, _ = _cycle(_Server([_item("GRPH-1")], [BUILDER, planner], drains), tmp_path, name)
        assert got == ["GRPH-1"], name
    # And a record with no planner at all, live or not.
    assert _cycle(_Server([_item("GRPH-1")], [BUILDER], drains), tmp_path, "none")[0] \
        == ["GRPH-1"]


def test_unread_drain_records_start_nothing_scoped(tmp_path):
    # A live planner serves a record and the reply carries no `drains`: the record's scopes
    # are unknown, and unknown is not "covers nothing".
    items = [_item("GRPH-1", prd="GRPH-P1"), _item("GRPH-2", prd=None, line="GRPH-L1")]
    got, logs = _cycle(_Server(items, [BUILDER, _planner()], None), tmp_path)
    assert got == []
    assert any("K-ag-drain serves drain main" in line and "unknown" in line for line in logs)
    assert any("GRPH-1 skipped: a live drain's record could not be read, so GRPH-P1 may be "
               "one of its scopes" in line for line in logs)
    assert any("GRPH-2 skipped: a live drain's record could not be read" in line
               for line in logs)
    assert any("read 2 review items, skipped 2, started 0" in line for line in logs)


def test_unread_drain_records_keep_an_unscoped_seat_off_the_drains_items(tmp_path):
    # An item on no PRD and no line is in no drain, but its seat reaches the whole project.
    items = [_item("GRPH-1", prd="GRPH-P1"), _item("GRPH-9", prd=None, line=None)]
    got, logs = _cycle(_Server(items, [BUILDER, _planner()], None), tmp_path)
    assert got == []
    assert any("GRPH-9 skipped: a seat for" in line and "could also claim GRPH-1" in line
               for line in logs)


def test_no_drains_in_the_reply_changes_nothing_when_no_planner_serves_a_record(tmp_path):
    # Today's planners name a PRD or a line; a server with no drain records reads as before.
    agents = [BUILDER, _agent("ag-prd", scope={"prd": "GRPH-P1"})]
    items = [_item("GRPH-1", prd="GRPH-P1"), _item("GRPH-2", prd="GRPH-P2")]
    got, logs = _cycle(_Server(items, agents, None), tmp_path)
    assert got == ["GRPH-2"]
    assert not any("could not be read" in line for line in logs)


def test_a_served_record_the_project_does_not_have_covers_nothing_and_says_so(tmp_path):
    # The drain records WERE read and `gone` is not one: nothing for that planner to work.
    drains = [_drain("main", ("GRPH-P1", "prd"))]
    got, logs = _cycle(_Server([_item("GRPH-1")], [BUILDER, _planner("gone")], drains), tmp_path)
    assert got == ["GRPH-1"]
    assert any("K-ag-drain serves drain gone" in line and "covers no scope" in line
               for line in logs)


def test_a_record_with_no_scopes_idles_and_covers_nothing(tmp_path):
    got, logs = _cycle(_Server([_item("GRPH-1")], [BUILDER, _planner()], [_drain("main")]),
                       tmp_path)
    assert got == ["GRPH-1"]
    assert not any("serves drain" in line for line in logs)  # read and empty: nothing to say


def test_a_drain_service_between_runs_still_covers_its_records_scopes(tmp_path):
    # GRPH-2378 holds for a record too: the service's run exited idle and the next is due.
    from datetime import UTC, datetime

    now = 1_800_000_000.0
    planner = {**_agent("ag-drain", state="offline",
                        drain={"service": "drain", "every": 300, "prd": None},
                        scope={watcher.DRAIN_RECORD: "main"}),
               "last_seen_at": datetime.fromtimestamp(now - 200, tz=UTC).isoformat()}
    server = _Server([_item("GRPH-1")], [BUILDER, planner], [_drain("main", ("GRPH-P1", "prd"))])
    logs: list[str] = []
    view = watcher.ReviewServerView(server, now=lambda: now, log=logs.append)
    assert view.reviews() and view.drain_scopes() == {"GRPH-P1"}
    late = watcher.ReviewServerView(
        server, now=lambda: now + watcher.drain_grace(planner["capabilities"]), log=logs.append)
    assert late.reviews() and late.drain_scopes() == set()


def test_the_planners_registration_carries_the_record_and_no_scope_list(tmp_path):
    # What a drain planner registers with, built by the function `until` registers through.
    from gbfleet.until import registration_capabilities

    caps = registration_capabilities(None, host="box", scope={watcher.DRAIN_RECORD: "main"})
    assert caps["scope"] == {"drain": "main"}  # the record, not the PRDs in it
    server = _Server([_item("GRPH-1")], [BUILDER, _agent("ag-drain", **caps)],
                     [_drain("main", ("GRPH-P1", "prd"))])
    got, logs = _cycle(server, tmp_path)
    assert got == [] and any("PRD GRPH-P1 has a live drain" in line for line in logs)
