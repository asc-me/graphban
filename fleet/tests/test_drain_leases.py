"""This host's cluster leases on its drain (GRPH-2411, PRD GRPH-P122 "Outposts").

Acceptance: "Two hosts attached to one drain never build the same cluster. When one host stops,
its leased work becomes available to the other after lease expiry." The server half (one grant
per item, lapse on the presence timeout) is `backend/tests/test_drain_leases.py`. This is the
host half:

- `until --drain` leases a cluster before it seats it, and seats nothing the server refused or
  did not answer; a cluster the record shows another host leasing is held, not offered;
- once the other host's lease is gone (it expired on the server), the same item is seated here;
- every cycle the host declares its capacity, adapters and seats, and keeps only the leases its
  live seats build;
- a lapsed lease with a branch is taken only when that branch did not move; when it moved the
  cluster is held for a person; an unread remote takes nothing.
"""
from __future__ import annotations

import json

from gbfleet import heartbeat, scheduler as sched

from tests.test_until_drain_record import P1, Board, Ledger, _go, _scope
from tests.test_drain_remove_rekey import kind, world  # noqa: F401 — fixtures


class _RecordLedger(Ledger):
    """A record that also carries `leases` (what `fleet_status.drains[].leases` returns)."""

    def __init__(self, *a, leases=None, **kw):
        super().__init__(*a, **kw)
        self.leases = list(leases or [])

    def payload(self) -> list[dict]:
        return [{**row, "leases": json.loads(json.dumps(self.leases))}
                for row in super().payload()]


# ---- until --drain, two hosts on one server ------------------------------------------------------

def test_a_cluster_another_host_leased_is_never_seated_here(git_repo, tmp_path, scripts, state):
    """Host B holds GRPH-1's cluster on the server. This host seats GRPH-2 and never GRPH-1.

    Sabotage: drop the `leases.acquire` check in `_delegate_next` and GRPH-1 is delegated too —
    two hosts building one cluster."""
    board = Board(Ledger([_scope(P1)]), {"GRPH-1": {"prd_id": P1}, "GRPH-2": {"prd_id": P1}})
    board.leases["GRPH-1"] = "GRPH-HOSTB"
    delegations: list[dict] = []
    result = _go(git_repo, tmp_path, scripts, state, board, delegations=delegations)
    assert [d["id"] for d in delegations] == ["GRPH-2"]
    asked = [(p["items"], p["agent_id"]) for p in board.lease_posts if not p.get("release")]
    assert (["GRPH-1"], board.lease_posts[0]["agent_id"]) in asked
    assert board.leases["GRPH-1"] == "GRPH-HOSTB"
    assert result.spawned == 1


def test_a_stopped_hosts_work_is_seated_here_after_its_lease_expires(
        git_repo, tmp_path, scripts, state):
    """The acceptance's second sentence, host side: the first run is refused GRPH-1; host B
    stops and its lease expires on the server; the next cycle seats it here."""
    board = Board(Ledger([_scope(P1)]), {"GRPH-1": {"prd_id": P1}})
    board.leases["GRPH-1"] = "GRPH-HOSTB"
    first: list[dict] = []
    _go(git_repo, tmp_path, scripts, state, board, delegations=first)
    assert first == []
    del board.leases["GRPH-1"]  # B's lease lapsed: the server grants it to the next asker
    second: list[dict] = []
    result = _go(git_repo, tmp_path, scripts, state, board, delegations=second)
    assert [d["id"] for d in second] == ["GRPH-1"] and result.spawned == 1


def test_a_cluster_the_record_shows_leased_elsewhere_is_held_without_asking(
        git_repo, tmp_path, scripts, state):
    """The record's `leases` hold the cluster in the scheduler, so it is not counted as free
    work here and the server is not asked for it at all."""
    ledger = _RecordLedger([_scope(P1)], leases=[
        {"item": "GRPH-1", "agent_id": "GRPH-HOSTB", "host": "box-b", "live": True,
         "expires_at": "2999-01-01T00:00:00+00:00"}])
    board = Board(ledger, {"GRPH-1": {"prd_id": P1}, "GRPH-2": {"prd_id": P1}})
    board.leases["GRPH-1"] = "GRPH-HOSTB"
    delegations: list[dict] = []
    _go(git_repo, tmp_path, scripts, state, board, delegations=delegations)
    assert [d["id"] for d in delegations] == ["GRPH-2"]
    assert all("GRPH-1" not in p["items"] for p in board.lease_posts)


def test_the_host_declares_itself_and_gives_back_a_finished_seats_lease(
        git_repo, tmp_path, scripts, state):
    board = Board(Ledger([_scope(P1)]), {"GRPH-1": {"prd_id": P1}})
    _go(git_repo, tmp_path, scripts, state, board)
    assert board.host_posts, "the host never declared itself on its drain"
    first = board.host_posts[0]
    assert first["drain"] == "main" and first["host"]
    assert isinstance(first["seats"], int) and isinstance(first["adapters"], list)
    # The cluster was leased before it was seated...
    assert [p["items"] for p in board.lease_posts] == [["GRPH-1"]]
    # ...and the seat finished and was reaped: its lease is given back, not left to lapse.
    assert board.host_posts[-1]["keep"] == [] and "GRPH-1" not in board.leases


# ---- DrainLeases, without a server -------------------------------------------------------------

class _Server:
    def __init__(self, replies):
        self.replies = list(replies)
        self.asks: list[dict] = []
        self.declared: list[dict] = []
        self.down = False

    def post_cluster_lease(self, **kw):
        self.asks.append(kw)
        if self.down:
            raise RuntimeError("HTTP 503")
        return self.replies.pop(0)

    def post_drain_host(self, **kw):
        self.declared.append(kw)
        return {"lease_seconds": 150, "lost": [], "renewed": [r["item"] for r in kw["keep"]]}


def _leases(server, tip=lambda branch: (True, "a" * 40)):
    return heartbeat.DrainLeases(server, drain="main", agent_id="GRPH-A1", host="box-a",
                                 tip=tip, clock=lambda: 0.0)


LAPSED = {"granted": False, "held_by": [], "lapsed": [
    {"item": "GRPH-1", "host": "box-b", "branch": "gb/wave-9", "head": "a" * 40,
     "lapsed_at": "2026-12-11T12:02:30+00:00"}]}


def test_an_unread_lease_seats_nothing():
    server = _Server([])
    server.down = True
    leases = _leases(server)
    assert leases.acquire("GRPH-1", ["GRPH-1"]) is False and leases.held == {}


def test_a_lapsed_lease_whose_branch_did_not_move_is_taken_over():
    server = _Server([LAPSED, {"granted": True}])
    leases = _leases(server)
    assert leases.acquire("GRPH-1", ["GRPH-1", "GRPH-2"]) is True
    assert server.asks[1]["takeover"] is True
    assert leases.held == {"GRPH-1": ["GRPH-1", "GRPH-2"]}


def test_a_lapsed_lease_whose_branch_moved_is_held_for_a_person():
    """Sabotage: compare nothing (`moved` always False) and the cluster is taken over — built
    twice — instead of held."""
    server = _Server([LAPSED, {"held": True, "blocked": ["GRPH-1"]}])
    leases = _leases(server, tip=lambda branch: (True, "b" * 40))
    assert leases.acquire("GRPH-1", ["GRPH-1"]) is False
    hold = server.asks[1]
    assert hold["hold"] is True and "takeover" not in hold
    assert "gb/wave-9 moved after its cluster lease lapsed" in hold["reason"]
    assert leases.held == {}


def test_an_unread_remote_takes_no_lapsed_lease():
    server = _Server([LAPSED])
    leases = _leases(server, tip=lambda branch: (False, None))
    assert leases.acquire("GRPH-1", ["GRPH-1"]) is False
    assert len(server.asks) == 1


def test_moved_reads_the_remote_against_the_last_reported_head():
    leases = _leases(_Server([]), tip=lambda branch: (True, None))
    assert leases.moved("gb/x", "a" * 40) is False  # gone from the remote: moved nowhere
    leases.tip = lambda branch: (True, "a" * 40)
    assert leases.moved("gb/x", "a" * 40) is False
    assert leases.moved("gb/x", None) is True  # present, nothing to compare: a person looks


class _Child:
    def __init__(self, branch, running=True):
        self.branch, self.running, self.worktree = branch, running, None


def test_keep_renews_live_seats_and_drops_finished_ones():
    server = _Server([{"granted": True}, {"granted": True}])
    leases = _leases(server)
    assert leases.acquire("GRPH-1", ["GRPH-1"]) and leases.acquire("GRPH-3", ["GRPH-3"])
    live, done = _Child("gb/w-1"), _Child("gb/w-3", running=False)
    got = leases.keep([live], {"GRPH-1": live, "GRPH-3": done}, capacity=2,
                      adapters=("claude", "codex"))
    assert got is not None
    [posted] = server.declared
    assert posted["keep"] == [{"item": "GRPH-1", "branch": "gb/w-1"}]
    assert posted["seats"] == 1 and posted["capacity"] == 2
    assert posted["adapters"] == ["claude", "codex"]
    assert leases.held == {"GRPH-1": ["GRPH-1"]}
    # Nothing changed and the interval has not passed: no second post.
    assert leases.keep([live], {"GRPH-1": live}, capacity=2, adapters=("claude", "codex")) is None


def test_foreign_names_only_other_hosts_live_leases():
    leases = _leases(_Server([]))
    got = leases.foreign([
        {"item": "GRPH-1", "agent_id": "GRPH-A1", "live": True, "host": "box-a"},
        {"item": "GRPH-2", "agent_id": "GRPH-B", "live": True, "host": "box-b",
         "expires_at": "2999-01-01T00:00:00+00:00"},
        {"item": "GRPH-3", "agent_id": "GRPH-B", "live": False, "host": "box-b"},
    ])
    assert list(got) == ["GRPH-2"] and got["GRPH-2"]["host"] == "box-b"


def test_the_scheduler_holds_a_cluster_with_a_member_leased_elsewhere():
    clusters = [{"items": ["GRPH-1", "GRPH-2"]}, {"items": ["GRPH-3"]}]
    got = sched.hold_leased(clusters, {"GRPH-2": {"host": "box-b", "free_in": 40}})
    assert got[0]["held_by"] == ["host box-b"] and got[0]["free_in"] == 40
    assert "held_by" not in got[1]
