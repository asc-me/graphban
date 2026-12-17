"""GRPH-2612. A drain records how long items waited on a reservation, and on which path.

The summary names the time and the paths. An unread recorder is not "nothing waited".
A file path is stored whole: the whole-file fallback stays one reservation, and an
unknown symbol must not read as no collision.

Sabotage, each run against this file:
- In `_wanted_workers`, drop the `_reservation_waits.observe` call: the caller tests
  that a held cluster and an empty divvy are measured both fail.
- In `_delegate_next`, drop the `_reservation_waits.seated` call: the delegate test
  leaves the item still waiting.
- In `Report.as_json`, drop `reservation_waits`: the printed summary test fails.
- In `DrainLeases.keep`, stop reading the recorder: the keep test posts no waits.
"""
from __future__ import annotations

import json
from pathlib import Path

import pytest

from gbfleet import heartbeat, until
from gbfleet.until_delegate import _reservation_waits

PATH = "fleet/src/gbfleet/until.py:run"
OTHER = "backend/app/services/drains.py"


def _hold(item="GRPH-9", reserved=PATH, holder="GRPH-A2", *, held_by=None):
    return {
        "items": [item] if isinstance(item, str) else list(item),
        "held_by": held_by if held_by is not None else [holder],
        "held_because": [{"area": "fleet", "reserved": reserved, "by": holder, "rule": "file"}],
    }


@pytest.fixture(autouse=True)
def _clean_recorder():
    _reservation_waits.reset()
    yield
    _reservation_waits.reset()


def test_a_reservation_opens_a_wait_and_a_review_or_a_lease_does_not():
    rec = _reservation_waits
    rec.clock = lambda: 10
    rec.observe([_hold()], now=10)
    got = rec.summary(now=14)
    assert got["measured"] is True
    assert got["total_seconds"] == 4
    [item] = got["items"]
    assert item["item"] == "GRPH-9" and item["seated"] is False
    assert item["holder"] == "GRPH-A2"
    # The reserved string is a path the server already sent. It is not split on ':'.
    assert item["reserved"] == PATH
    assert got["paths"] == [{"path": PATH, "waits": 1, "seconds": 4}]

    rec.reset()
    rec.observe([{
        "items": ["GRPH-1"],
        "held_by": ["GRPH-A2"],
        "held_because": [{"reserved": "review", "by": "GRPH-A2"}],
    }])
    assert rec.summary()["items"] == [] and rec.summary()["total_seconds"] == 0

    rec.reset()
    rec.observe([{"items": ["GRPH-1"], "held_by": ["host box-a"],
                  "held_because": [{"by": "host box-a"}]}])
    assert rec.summary()["items"] == [] and rec.summary()["measured"] is True


def test_the_clock_stays_and_a_path_is_not_split_and_two_paths_share_one_episode():
    rec = _reservation_waits
    rec.observe([_hold(reserved=PATH, holder="GRPH-A2")], now=10)
    rec.observe([_hold(reserved=OTHER, holder="GRPH-A3")], now=20)
    rec.seated(["GRPH-9"], now=25)
    got = rec.summary()
    [item] = got["items"]
    assert item["seconds"] == 15 and item["seated"] is True
    assert item["holder"] == "GRPH-A2, GRPH-A3"
    assert PATH in item["reserved"] and OTHER in item["reserved"]
    # The episode is counted once on the item and in full on each path.
    assert got["total_seconds"] == 15
    by_path = {row["path"]: row for row in got["paths"]}
    assert by_path[PATH] == {"path": PATH, "waits": 1, "seconds": 15}
    assert by_path[OTHER] == {"path": OTHER, "waits": 1, "seconds": 15}
    assert ":" in PATH and PATH in by_path


def test_an_item_that_leaves_the_divvy_is_not_credited_and_seating_an_unknown_is_a_no_op():
    rec = _reservation_waits
    rec.observe([_hold()], now=1)
    rec.observe([{"items": ["GRPH-OTHER"]}], now=5)
    assert rec.summary()["items"] == [] and rec.summary()["paths"] == []
    rec.seated(["GRPH-9"], now=9)
    assert rec.summary()["items"] == []


def test_unmeasured_is_not_a_measured_zero_and_a_missing_file_starts_clean(tmp_path: Path):
    rec = _reservation_waits
    assert rec.summary() == {"measured": False, "total_seconds": None, "items": [], "paths": []}
    rec.observe([], now=1)
    assert rec.summary()["measured"] is True and rec.summary()["total_seconds"] == 0

    path = tmp_path / "reservation-waits.json"
    rec.bind(path)
    assert rec.summary()["measured"] is False, "a missing file must not keep the previous waits"
    rec.observe([_hold()], now=3)
    assert path.is_file()
    rec.reset()
    rec.bind(path)
    assert rec.open["GRPH-9"]["holds"][0]["reserved"] == PATH
    assert rec.summary(now=3)["items"][0]["reserved"] == PATH


def test_two_items_in_one_cluster_each_wait_the_episode_once():
    rec = _reservation_waits
    rec.observe([{
        "items": ["GRPH-1", "GRPH-2"],
        "held_by": ["GRPH-A2"],
        "held_because": [{"reserved": PATH, "by": "GRPH-A2"}],
    }], now=0)
    rec.seated(["GRPH-1", "GRPH-2"], now=5)
    got = rec.summary()
    assert sorted(row["item"] for row in got["items"]) == ["GRPH-1", "GRPH-2"]
    assert all(row["seconds"] == 5 for row in got["items"])
    assert got["total_seconds"] == 10
    assert got["paths"] == [{"path": PATH, "waits": 2, "seconds": 10}]


class _Clusters:
    def __init__(self, clusters):
        self.clusters = clusters

    def call(self, tool, **_kw):
        if tool == "collision_clusters":
            return {"clusters": self.clusters}
        if tool == "fleet_status":
            return {"agents": []}
        raise AssertionError(tool)


def test_wanted_workers_records_the_hold_it_refused_to_seat():
    """CALL. `_wanted_workers` is what looks. Dropping `observe` leaves this unmeasured."""
    planner = _Clusters([_hold()])
    assert until._wanted_workers(planner, planner, live_n=0, max_workers=2) == 0
    got = _reservation_waits.summary(now=0)
    assert got["measured"] is True
    assert got["items"][0]["item"] == "GRPH-9"
    assert got["items"][0]["seated"] is False
    assert got["items"][0]["reserved"] == PATH


def test_wanted_workers_ignores_a_review_hold_and_a_free_cluster():
    review = _Clusters([{
        "items": ["GRPH-9"],
        "held_by": ["GRPH-A2"],
        "held_because": [{"reserved": "review", "by": "GRPH-A2"}],
    }])
    assert until._wanted_workers(review, review, live_n=0, max_workers=2) == 0
    assert _reservation_waits.summary()["items"] == []
    assert _reservation_waits.summary()["measured"] is True

    _reservation_waits.reset()
    free = _Clusters([{"items": ["GRPH-9"]}])
    assert until._wanted_workers(free, free, live_n=0, max_workers=2) == 1
    assert _reservation_waits.summary()["items"] == []
    assert _reservation_waits.summary()["total_seconds"] == 0


def test_an_empty_divvy_was_looked_at():
    """CALL with an empty argument. Skipping observe when nothing is held reads as unmeasured."""
    planner = _Clusters([])
    assert until._wanted_workers(planner, planner, live_n=0, max_workers=2) == 0
    got = _reservation_waits.summary()
    assert got["measured"] is True and got["total_seconds"] == 0 and got["items"] == []


class _Planner:
    def __init__(self, clusters, details):
        self.clusters = clusters
        self.details = details
        self.delegated: list[str] = []

    def call(self, tool, **kw):
        if tool == "collision_clusters":
            return {"clusters": self.clusters}
        if tool == "get_item_details":
            return dict(self.details[kw["id"]])
        if tool == "related_work":
            return {"results": []}
        if tool == "delegate":
            self.delegated.append(kw["id"])
            reply = {"enrolment_code": f"WORKER-{kw['id']}"}
            if kw["id"] != "A":
                reply["delegation_id"] = "dlg_A"
            else:
                reply["delegation_id"] = "dlg_A"
            return reply
        raise AssertionError(tool)


def _ready(item_id):
    return {
        "id": item_id, "status": "next", "blocker": "",
        "touchpoints": ["fleet/src/gbfleet/until.py"],
        "brief": {"lane": {"value": "backend"}, "tier": {"value": "frontier"},
                  "reach": {"value": "repo"}, "blocked_by": []},
    }


def test_delegate_closes_the_wait_including_batch_mates(tmp_path: Path):
    """CALL. The wait ends when delegate succeeds, not when the cluster goes free."""
    _reservation_waits.clock = lambda: 10
    _reservation_waits.observe([{
        "items": ["A", "B"],
        "held_by": ["GRPH-A2"],
        "held_because": [{"reserved": PATH, "by": "GRPH-A2"}],
    }], now=10)
    planner = _Planner(
        [{"items": ["A", "B"]}],
        {"A": _ready("A"), "B": _ready("B")},
    )
    flags: dict = {}
    _reservation_waits.clock = lambda: 16
    seed, code, _want = until._delegate_next(
        planner, "GRPH-A1", "w", set(), None, repo=tmp_path, base="",
        bound_out=flags, batch_cap=3)
    assert seed == "A" and code == "WORKER-A"
    assert [item for item, _code in flags["batch"]] == ["A", "B"]
    got = _reservation_waits.summary()
    seated = {row["item"]: row for row in got["items"]}
    assert seated["A"]["seated"] is True and seated["A"]["seconds"] == 6
    assert seated["B"]["seated"] is True and seated["B"]["seconds"] == 6
    assert got["paths"][0]["path"] == PATH and got["paths"][0]["waits"] == 2


def test_the_printed_summary_names_the_wait(capsys):
    """CALL. `as_json` is what `emit` prints. Dropping the key leaves the summary silent."""
    _reservation_waits.observe([_hold()], now=0)
    _reservation_waits.seated(["GRPH-9"], now=4)
    report = until.Report(ok=True, reason="idle", exit=0)
    payload = report.as_json()
    assert payload["reservation_waits"]["measured"] is True
    assert payload["reservation_waits"]["items"][0]["item"] == "GRPH-9"
    assert payload["reservation_waits"]["items"][0]["seconds"] == 4
    assert payload["reservation_waits"]["paths"][0]["path"] == PATH
    until.emit(report)
    printed = json.loads(capsys.readouterr().out.strip().splitlines()[-1])
    assert printed["reservation_waits"]["total_seconds"] == 4


def test_keep_posts_the_measurement_and_not_every_open_second():
    """CALL. `keep` is what the Fleet page hears. Not reading the recorder posts nothing."""
    from types import SimpleNamespace

    _reservation_waits.clock = lambda: 10
    _reservation_waits.observe([_hold()], now=10)

    class _Server:
        def __init__(self):
            self.declared: list[dict] = []

        def post_drain_host(self, **kw):
            self.declared.append(kw)
            return {"lease_seconds": 150, "lost": [], "renewed": []}

    server = _Server()
    leases = heartbeat.DrainLeases(
        server, drain="main", agent_id="GRPH-A1", host="box-a",
        tip=lambda _branch: (True, "a" * 40), clock=lambda: 0.0)
    child = SimpleNamespace(branch="gb/w", running=True, worktree=None)
    leases.held["GRPH-9"] = ["GRPH-9"]
    got = leases.keep([child], {"GRPH-9": child}, capacity=1, adapters=("claude",))
    assert got is not None
    posted = server.declared[-1]["reservation_waits"]
    assert posted["measured"] is True
    assert posted["items"][0]["item"] == "GRPH-9"
    assert posted["items"][0]["reserved"] == PATH
    # The open elapsed moved. The throttle key does not, so this cycle does not post.
    _reservation_waits.clock = lambda: 40
    assert leases.keep([child], {"GRPH-9": child}, capacity=1, adapters=("claude",)) is None
    assert len(server.declared) == 1
