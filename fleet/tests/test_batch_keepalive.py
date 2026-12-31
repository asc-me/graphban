"""GRPH-3576 — a batched child is several agents, and all of its items keep their lease.

The fake server below keeps a clock and does what the real sweep does: a roster read
releases every item whose lease is past. Only a lease post under the holder moves it.

Sabotage: delete the `note_batch_holders(...)` line in `watch_tick`. The three-item test
fails with only the seed still held.
"""
from __future__ import annotations

import time
from datetime import datetime, timezone
from pathlib import Path

from gbfleet import heartbeat, observe
from gbfleet.spawn import Child
from gbfleet.supervisor import Limits, Wave, watch_tick

LEASE = 600
ITEMS = ("GRPH-1", "GRPH-2", "GRPH-3")


class _Proc:
    pid = 4242

    def __init__(self) -> None:
        self.code: int | None = None

    def poll(self) -> int | None:
        return self.code


class _Server:
    def __init__(self, worktree: Path) -> None:
        self.worktree = str(worktree)
        self.now = 0
        self.items = {item: {"status": "in_progress", "claimed_by": f"A-{n}", "at": 0}
                      for n, item in enumerate(ITEMS, 1)}
        self.posts: list[dict] = []
        self.allowed = frozenset()
        # Rows added after the child has registered, and ids left off the roster.
        self.extra_agents: list[dict] = []
        self.omit_agents: set[str] = set()

    def post_observation(self, **payload):
        self.posts.append(payload)
        row = self.items[payload["item_id"]]
        live = (row["status"] == "in_progress"
                and row["claimed_by"] == payload["agent_id"])
        if live:
            row["at"] = self.now
        return {"recorded": True, "extended": live}

    def fleet_status(self) -> dict:
        requeued = []
        for item, row in self.items.items():
            if row["status"] == "in_progress" and self.now - row["at"] > LEASE:
                row.update(status="next", claimed_by="")
                requeued.append(item)
        stamp = datetime.now(timezone.utc).isoformat()
        agents = [{
            "id": f"A-{n}", "state": "offline", "worktree": self.worktree,
            "registered_at": stamp,
            # The seat this child redeemed for that item. A row on this path with
            # a different delegation is another agent (GRPH-3576).
            "delegation_id": f"dlg-{n}", "enrolment_id": f"seat-{n}",
            "holdings": [{"id": item, "hold": "build"} for item, row in self.items.items()
                         if row["claimed_by"] == f"A-{n}"
                         and row["status"] == "in_progress"],
        } for n in range(1, len(ITEMS) + 1) if f"A-{n}" not in self.omit_agents]
        agents.extend(self.extra_agents)
        return {"agents": agents, "requeued": requeued,
                "presence_ttl_seconds": 150, "heartbeat_interval_seconds": 50}

    def post_attempt(self, **_payload):
        return None

    def call(self, tool, **args):
        row = self.items.get(args.get("id"), {})
        return {"status": row.get("status"), "claimed_by": row.get("claimed_by")}

    def held(self) -> dict[str, str]:
        return {item: row["claimed_by"] for item, row in self.items.items()
                if row["status"] == "in_progress"}


def _child(tmp_path: Path, batch: tuple | None = None) -> Child:
    if batch is None:
        batch = tuple((item, f"dlg-{n}") for n, item in enumerate(ITEMS, 1))
    child = Child(
        adapter="fake", worktree=tmp_path, branch="gb/obs", base="",
        seat_path=tmp_path / "seat.json", process=_Proc(),
        started_at=time.monotonic(), log_dir=tmp_path,
        # The roster shows the child under one of its seats, here the newest.
        agent_id="A-3", held_items=["GRPH-3"],
    )
    child.batch = batch
    return child


def _tick(server: _Server, child: Child, seconds: int = 60) -> None:
    server.now += seconds
    child.lease_kept_at = 0.0  # due every tick; the cadence is test_lease_keepalive's
    watch_tick(Wave(), [child], Limits(), server)


def test_all_three_batch_items_outlive_the_lease(tmp_path: Path):
    server, child = _Server(tmp_path), _child(tmp_path)
    for _ in range(15):  # 900s, past the 600s lease
        _tick(server, child)
    server.fleet_status()
    assert server.held() == {"GRPH-1": "A-1", "GRPH-2": "A-2", "GRPH-3": "A-3"}


def test_an_item_in_review_or_held_by_another_agent_is_not_extended(tmp_path: Path, monkeypatch):
    events: list[tuple] = []
    monkeypatch.setattr(observe, "emit", lambda name, **kw: events.append((name, kw)))
    server, child = _Server(tmp_path), _child(tmp_path)
    _tick(server, child)
    server.items["GRPH-1"]["status"] = "review"
    server.items["GRPH-2"]["claimed_by"] = "B-9"
    # A different seat, registered on this child's worktree after it started, now holding
    # GRPH-2. Same path and a fresh stamp used to count as this child.
    server.extra_agents.append({
        "id": "B-9", "state": "offline", "worktree": server.worktree,
        "registered_at": datetime.now(timezone.utc).isoformat(),
        "delegation_id": "dlg-other", "enrolment_id": "seat-other",
        "holdings": [{"id": "GRPH-2", "hold": "build"}],
    })
    _tick(server, child)
    server.posts.clear()
    _tick(server, child)
    assert [(p["item_id"], p["agent_id"]) for p in server.posts] == [("GRPH-3", "A-3")]
    said = [kw["item"] for name, kw in events if name == "batch_item_requeued_live_child"]
    assert said == ["GRPH-2"]


def test_a_batch_mate_that_registers_after_the_first_tick_is_kept(tmp_path: Path):
    server, child = _Server(tmp_path), _child(tmp_path)
    server.omit_agents.add("A-1")
    _tick(server, child)
    server.omit_agents.clear()
    server.posts.clear()
    _tick(server, child)
    _tick(server, child)
    assert ("GRPH-1", "A-1") in {(p["item_id"], p["agent_id"]) for p in server.posts}


def test_posts_stop_for_every_item_when_the_process_exits(tmp_path: Path):
    server, child = _Server(tmp_path), _child(tmp_path)
    _tick(server, child)
    child.process.code = 0
    server.posts.clear()
    _tick(server, child)
    assert server.posts == []


def test_a_single_item_child_posts_only_its_own_hold(tmp_path: Path):
    server, child = _Server(tmp_path), _child(tmp_path, batch=())
    _tick(server, child)
    _tick(server, child)
    assert {(p["item_id"], p["agent_id"], p["branch"]) for p in server.posts} == {
        ("GRPH-3", "A-3", "gb/obs")}


def test_a_batch_item_requeued_under_a_live_child_is_said(tmp_path: Path, monkeypatch):
    events: list[tuple] = []
    monkeypatch.setattr(observe, "emit", lambda name, **kw: events.append((name, kw)))
    server, child = _Server(tmp_path), _child(tmp_path)
    _tick(server, child)
    server.items["GRPH-2"].update(status="next", claimed_by="")
    _tick(server, child)
    _tick(server, child)
    said = [(kw["item"], kw["agent"], kw["pid"]) for name, kw in events
            if name == "batch_item_requeued_live_child"]
    assert said == [("GRPH-2", "A-2", 4242)]


def test_an_item_branch_commit_is_posted_for_that_item_only(tmp_path: Path, monkeypatch):
    server, child = _Server(tmp_path), _child(tmp_path)
    monkeypatch.setattr(heartbeat, "branch_commit", lambda _c: "a" * 40)
    monkeypatch.setattr(heartbeat, "_checked_out", lambda _c: "gb/obs--GRPH-2")
    _tick(server, child)
    server.posts.clear()
    _tick(server, child)
    assert {p["item_id"]: (p["branch"], p.get("commit")) for p in server.posts} == {
        "GRPH-1": ("gb/obs", None),
        "GRPH-2": ("gb/obs--GRPH-2", "a" * 40),
        "GRPH-3": ("gb/obs", None),
    }
