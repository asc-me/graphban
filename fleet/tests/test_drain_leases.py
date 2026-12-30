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
  cluster is held for a person; an unread remote takes nothing;
- GRPH-2677: a move whose PR is merged with an identical tree already landed and is taken, an
  unread landing still holds, and the hold ask names the moved branch so only its owner is held.
"""
from __future__ import annotations

import json

import subprocess
from types import SimpleNamespace

import pytest

from gbfleet import heartbeat, observe, scheduler as sched, worktree as wt_mod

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


def test_a_moved_branch_belonging_to_a_sibling_allows_takeover():
    """Only the other item owns the moved branch. The server declines the hold for this
    item, so the host can take it after checking the rest of the cluster."""
    server = _Server([LAPSED, {"held": False, "blocked": [], "held_by": [], "unowned": True},
                      {"granted": True}])
    leases = _leases(server, tip=lambda branch: (True, "b" * 40))
    assert leases.acquire("GRPH-1", ["GRPH-1"]) is True
    assert server.asks[1]["hold"] is True and server.asks[1]["branch"] == "gb/wave-9"
    assert server.asks[2]["takeover"] is True
    assert leases.held == {"GRPH-1": ["GRPH-1"]}


def test_a_refused_hold_without_an_ownership_verdict_does_not_allow_takeover():
    for reply in (None, {"held": False, "blocked": [], "held_by": []},
                  {"held": False, "held_by": [{"item": "GRPH-1"}]}):
        server = _Server([LAPSED, reply])
        leases = _leases(server, tip=lambda branch: (True, "b" * 40))
        assert leases.acquire("GRPH-1", ["GRPH-1"]) is False
        assert len(server.asks) == 2 and leases.held == {}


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


# ---- GRPH-2990: a move only to the item's own recorded commits is not a hold -------------------

def _lapsed_with(known):
    return {"granted": False, "held_by": [], "lapsed": [
        {"item": "GRPH-1", "host": "box-a", "branch": "gb/wave-9", "head": "a" * 40,
         "lapsed_at": "2026-12-24T00:53:59+00:00", "known_commits": known}]}


def test_a_lapsed_lease_whose_tip_is_a_recorded_commit_of_the_item_is_taken_over():
    """Acceptance: the lease lapsed while the same drain's child kept building; the branch tip
    is a commit gbfleet recorded on the item that owns the branch. Nothing is held; the
    cluster is taken over.

    Sabotage: drop the `known_tip` consult in `acquire` and this asks for a hold."""
    server = _Server([_lapsed_with(["c" * 40, "b" * 9]), {"granted": True}])
    leases = _leases(server, tip=lambda branch: (True, "b" * 40))
    assert leases.acquire("GRPH-1", ["GRPH-1"]) is True
    assert server.asks[1]["takeover"] is True
    assert not any(a.get("hold") for a in server.asks), "held the item over its own commits"
    assert leases.held == {"GRPH-1": ["GRPH-1"]}


def test_a_lapsed_lease_whose_tip_is_not_recorded_on_the_item_is_still_held():
    """Acceptance: a tip the ledger does not know still holds for a person — with other
    recorded commits, with none, and with the field absent (an older server)."""
    for reply in (_lapsed_with(["c" * 40]), _lapsed_with([]), LAPSED):
        server = _Server([reply, {"held": True, "blocked": ["GRPH-1"]}])
        leases = _leases(server, tip=lambda branch: (True, "b" * 40))
        assert leases.acquire("GRPH-1", ["GRPH-1"]) is False
        assert server.asks[1]["hold"] is True and "takeover" not in server.asks[1]
        assert leases.held == {}


# ---- GRPH-3059: a remote behind the reported head did not move ---------------------------------

BRANCH = "gb/wave-9"


def _g(cwd, *args) -> str:
    done = subprocess.run(["git", "-c", "user.email=a@b.c", "-c", "user.name=t", *args],
                          cwd=cwd, capture_output=True, text=True)
    assert done.returncode == 0, done.stderr
    return done.stdout.strip()


def _commit(cwd, name: str) -> str:
    (cwd / name).write_text(name, encoding="utf-8")
    _g(cwd, "add", name)
    _g(cwd, "commit", "-qm", name)
    return _g(cwd, "rev-parse", "HEAD")


@pytest.fixture
def killed(git_repo, tmp_path):
    """The dead host's clone (`git_repo`): `first` was pushed, `reported` is a local commit on
    top of it that never was. `other` is a clone made from the remote, without `reported`."""
    remote = tmp_path / "remote.git"
    _g(tmp_path, "init", "-q", "--bare", "-b", "main", str(remote))
    _g(git_repo, "remote", "add", "origin", str(remote))
    _g(git_repo, "push", "-q", "origin", "main")
    _g(git_repo, "checkout", "-q", "-b", BRANCH)
    first = _commit(git_repo, "first.txt")
    _g(git_repo, "push", "-q", "origin", BRANCH)
    reported = _commit(git_repo, "reported.txt")
    _g(git_repo, "checkout", "-q", "main")
    other = tmp_path / "clone"
    _g(tmp_path, "clone", "-q", str(remote), str(other))
    return SimpleNamespace(repo=git_repo, other=other, first=first, reported=reported)


def _lapse(head, known=()):
    return {"granted": False, "held_by": [], "lapsed": [
        {"item": "GRPH-1", "host": "box-a", "branch": BRANCH, "head": head,
         "lapsed_at": "2026-12-25T18:45:00+00:00", "known_commits": list(known)}]}


def _acquire(repo, reply, monkeypatch):
    """One `acquire` with the real git probes `until` wires. `(granted, server, events)`."""
    events: list[tuple[str, str]] = []
    monkeypatch.setattr(observe, "emit",
                        lambda event, **kw: events.append((event, kw.get("detail") or "")))
    server = _Server([reply])
    server.post_cluster_lease = lambda **kw: (server.asks.append(kw) or (
        {"held": True, "blocked": ["GRPH-1"]} if kw.get("hold")
        else {"granted": True} if kw.get("takeover") else reply))
    leases = heartbeat.DrainLeases(
        server, drain="main", agent_id="GRPH-A1", host="box-a", clock=lambda: 0.0,
        tip=heartbeat.remote_tip(repo), behind=heartbeat.remote_behind(repo),
        place=heartbeat.continue_at(repo))
    return leases.acquire("GRPH-1", ["GRPH-1"]), server, events


def _resumed_head(repo, path) -> str:
    """The head a rework seat starts from: what `_start` picks, then checks out."""
    row = {"status": "next", "branch": BRANCH}
    branch = wt_mod.prior_branch_of(repo, row, "main", "GRPH-1")
    assert branch == BRANCH
    return wt_mod.resume_bounced(repo, path, branch, "main").resumed_head


def _assert_held(got):
    granted, server, events = got
    assert granted is False
    assert server.asks[-1]["hold"] is True
    assert not any(a.get("takeover") for a in server.asks)
    assert "cluster_held_for_person" in [e for e, _ in events]


def test_a_remote_behind_the_reported_head_is_taken_over(killed, monkeypatch):
    """The reported head was never pushed and the remote tip, recorded nowhere, is its parent.

    Sabotage: drop the `behind` check in `acquire` and this is held for a person."""
    granted, server, events = _acquire(killed.repo, _lapse(killed.reported), monkeypatch)
    assert granted is True and server.asks[-1]["takeover"] is True
    assert not any(a.get("hold") for a in server.asks)
    assert "cluster_held_for_person" not in [e for e, _ in events]
    said = dict(events)
    assert "is behind the reported head" in said["cluster_lapse_remote_behind"]
    assert "the remote is behind the reported head" in said["cluster_taken_over"]


@pytest.mark.parametrize("local", ["at-head", "gone", "older"])
def test_rework_continues_from_the_reported_head_the_clone_has(
        killed, monkeypatch, tmp_path, local):
    """The clone has the commit, whatever its local ref says.

    Sabotage: return before the `update-ref` in `continue_at` and `gone` and `older` resume
    the remote tip."""
    if local == "gone":
        _g(killed.repo, "branch", "-D", BRANCH)
    elif local == "older":
        _g(killed.repo, "branch", "-f", BRANCH, killed.first)
    granted, _server, events = _acquire(killed.repo, _lapse(killed.reported), monkeypatch)
    assert granted is True
    assert f"rework continues from {killed.reported[:12]}" in dict(events)["cluster_taken_over"]
    assert _resumed_head(killed.repo, tmp_path / "seat") == killed.reported


@pytest.mark.parametrize("local", ["absent", "older"])
def test_rework_continues_from_the_remote_tip_when_the_clone_lacks_the_head(
        killed, monkeypatch, tmp_path, local):
    """Another host's clone cannot have the unpushed commit: it continues from the remote tip,
    which the item records, even when its own ref is older than that."""
    if local == "older":
        _g(killed.other, "branch", BRANCH, "origin/main")
    granted, server, _events = _acquire(
        killed.other, _lapse(killed.reported, [killed.first]), monkeypatch)
    assert granted is True and server.asks[-1]["takeover"] is True
    assert _resumed_head(killed.other, tmp_path / "seat") == killed.first


def test_an_unread_ancestry_holds_a_tip_the_item_does_not_record(killed, monkeypatch):
    """The other half: no reported head in the clone and no record of the tip. A person looks."""
    _assert_held(_acquire(killed.other, _lapse(killed.reported, ["c" * 40]), monkeypatch))


def test_a_tip_that_is_no_ancestor_and_not_recorded_is_held(killed, monkeypatch, tmp_path):
    """Somebody pushed onto the branch, and this clone can read both commits.

    Sabotage: answer True from `remote_behind` whatever git says and it is taken over."""
    _g(killed.other, "checkout", "-q", BRANCH)
    pushed = _commit(killed.other, "stranger.txt")
    _g(killed.other, "push", "-q", "origin", BRANCH)
    _g(killed.repo, "fetch", "-q", "origin")
    assert heartbeat.remote_behind(killed.repo)(killed.reported, pushed) is False
    _assert_held(_acquire(killed.repo, _lapse(killed.reported, [killed.first]), monkeypatch))


def test_placing_a_branch_never_drops_commits_or_moves_a_checkout(killed, tmp_path):
    place = heartbeat.continue_at(killed.repo)
    assert place(BRANCH, killed.first) == killed.reported  # ahead of it: left alone
    _g(killed.repo, "branch", "-f", BRANCH, killed.first)
    _g(killed.repo, "worktree", "add", "-q", str(tmp_path / "held"), BRANCH)
    assert place(BRANCH, killed.reported) == killed.first  # checked out: left alone


# ---- GRPH-2677: a move whose work already landed is not a hold ----------------------------------

def test_a_moved_branch_whose_pr_merged_with_an_identical_tree_is_taken_over():
    """Acceptance, host half: the lease lapsed, the branch moved, but its PR is merged and the
    head's tree is the merge commit's — nothing is held for a person; the cluster is taken.

    Sabotage: drop the `landed` consult in `acquire` and this hold fires on a landed branch."""
    server = _Server([LAPSED, {"granted": True}])
    leases = _leases(server, tip=lambda branch: (True, "b" * 40))
    leases.landed_probe = lambda branch, head: True
    assert leases.acquire("GRPH-1", ["GRPH-1"]) is True
    assert server.asks[1]["takeover"] is True
    assert not any(a.get("hold") for a in server.asks), "held a branch whose work already landed"
    assert leases.held == {"GRPH-1": ["GRPH-1"]}


def test_a_moved_branch_whose_landing_cannot_be_read_still_holds():
    """An unread landing is not a landed one: no probe, a probe that answers None, and a probe
    that raises all keep the hold — the fail-closed side of the check."""
    for probe in (None, lambda branch, head: None, lambda branch, head: 1 / 0):
        server = _Server([LAPSED, {"held": True, "blocked": ["GRPH-1"]}])
        leases = _leases(server, tip=lambda branch: (True, "b" * 40))
        leases.landed_probe = probe
        assert leases.acquire("GRPH-1", ["GRPH-1"]) is False
        assert server.asks[1]["hold"] is True
        assert leases.held == {}


def test_a_moved_branch_with_unique_work_holds_only_its_owner():
    """Acceptance, host half of the ownership rule: two lapsed branches in one cluster, only
    one moved. The hold ask names THAT branch, so the server can hold its owner alone; the
    unmoved branch's item is not named by the hold.

    Sabotage: send the hold without `branch` (or with the unmoved branch's name) and the
    server cannot tell the owner from the rest of the cluster."""
    lapsed = {"granted": False, "held_by": [], "lapsed": [
        {"item": "GRPH-1", "host": "box-b", "branch": "gb/wave-9", "head": "a" * 40,
         "lapsed_at": "2026-12-11T12:02:30+00:00"},
        {"item": "GRPH-2", "host": "box-b", "branch": "gb/wave-8", "head": "c" * 40,
         "lapsed_at": "2026-12-11T12:02:30+00:00"}]}
    server = _Server([lapsed, {"held": True, "blocked": ["GRPH-1"]}])
    tips = {"gb/wave-9": (True, "b" * 40),   # moved past the reported head
            "gb/wave-8": (True, "c" * 40)}   # unmoved
    leases = _leases(server, tip=lambda branch: tips[branch])
    assert leases.acquire("GRPH-1", ["GRPH-1", "GRPH-2"]) is False
    hold = server.asks[1]
    assert hold["hold"] is True and hold["branch"] == "gb/wave-9"
    assert "gb/wave-9 moved after its cluster lease lapsed" in hold["reason"]
    assert "gb/wave-8" not in hold["reason"]
    assert not any(a.get("takeover") for a in server.asks)
    assert leases.held == {}


def test_landed_reads_the_probe_and_nothing_else():
    leases = _leases(_Server([]))
    assert leases.landed("gb/x", "a" * 40) is None  # no probe: unread, not landed
    asked: list[tuple] = []
    leases.landed_probe = lambda branch, head: asked.append((branch, head)) or False
    assert leases.landed("gb/x", "a" * 40) is False
    assert asked == [("gb/x", "a" * 40)]
    leases.landed_probe = lambda branch, head: "yes"  # not a verdict: unread
    assert leases.landed("gb/x", None) is None


def test_until_wires_the_landed_probe(git_repo, tmp_path, scripts, state, monkeypatch):
    """The call, not only the callee: a `--drain` run hands `merged_landed(repo)` to
    DrainLeases. Sabotage: drop the `landed=` argument in `until` and this reads None."""
    seen: dict = {}
    real = heartbeat.DrainLeases

    def spy(*a, **kw):
        seen.update(kw)
        return real(*a, **kw)

    monkeypatch.setattr(heartbeat, "DrainLeases", spy)
    board = Board(Ledger([_scope(P1)]), {"GRPH-1": {"prd_id": P1}})
    _go(git_repo, tmp_path, scripts, state, board)
    assert callable(seen.get("landed")), "until seated leases without the landed probe"
    assert callable(seen.get("behind")), "until seated leases without the ancestry probe"
    assert callable(seen.get("place")), "until takes over without placing the branch"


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


def test_keep_names_the_branch_only_on_the_seated_item():
    """GRPH-3452: the child builds the seed on its branch; the rest of the cluster is only
    kept from other hosts. A row that names the branch says the item's work is on it, and a
    lapsed one is checked or held for a person on that word, so the other rows name none.

    Sabotage: stamp every row of the cluster and GRPH-2 carries gb/w-1 too."""
    server = _Server([{"granted": True}, {"granted": True}])
    leases = _leases(server)
    assert leases.acquire("GRPH-1", ["GRPH-1", "GRPH-2"])
    child = _Child("gb/w-1")
    assert leases.keep([child], {"GRPH-1": child}, capacity=2, adapters=("claude",)) is not None
    assert server.declared[-1]["keep"] == [{"item": "GRPH-1", "branch": "gb/w-1"},
                                           {"item": "GRPH-2", "branch": None}]
    # A second seat in the same cluster: each item's row names its own child's branch, once.
    assert leases.acquire("GRPH-2", ["GRPH-1", "GRPH-2"])
    other = _Child("gb/w-2")
    assert leases.keep([child, other], {"GRPH-1": child, "GRPH-2": other}, capacity=2,
                       adapters=("claude",)) is not None
    assert sorted(server.declared[-1]["keep"], key=lambda r: r["item"]) == [
        {"item": "GRPH-1", "branch": "gb/w-1"}, {"item": "GRPH-2", "branch": "gb/w-2"}]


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
