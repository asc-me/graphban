"""GRPH-2837 (GRPH-P141, "The block parent"): a drain gives a block to one child at tier
frontier or above, with a wall clock set from the block's size, and a parent that is stopped
is salvaged so the next one starts from the branch with the finished pieces left done.

Sabotage, each run against this file:
- `until_delegate._delegate_next`: drop the `parent_tier` raise -> the drain test fails
  (delegated at cheap).
- `until._loop`: drop `block=block` from the bound seat -> the drain test fails (no block
  instruction, no longer wall clock).
- `supervisor.start_one`: drop the `wall_clock_cap` line, or the `done_pieces` read -> the
  resume test fails.
- `until_delegate.block_lane`: call `_live_lane` with every lane -> the dead-adapter test
  fails (a cheap lane takes the block).
"""
from __future__ import annotations

import json
import subprocess
import time
from pathlib import Path

import pytest

from gbfleet import adopt, block as block_mod, mcp, observe
from gbfleet.block import BlockUnreadable, block_of, done_pieces, parent_tier
from gbfleet.seat import Seat, instruction_for
from gbfleet.spawn import Reason
from gbfleet.supervisor import Limits, Wave, _start, watch_tick
from gbfleet.tiers import TierLane, TierTable
from gbfleet.until import run
from gbfleet.until_delegate import _delegate_next, batch_mates, block_lane

from tests.test_batched_hotspots import _Planner, _item
from tests.test_supervisor import KEY, _factory, _server
from tests.test_until import _clients

PIECES = [
    {"id": "P1", "job": "add the model and its migration", "owner": "parent",
     "touchpoints": ["backend/app/models/__init__.py::Thing"], "check": None},
    {"id": "P2", "job": "add the field to the client", "owner": "subagent",
     "touchpoints": ["web/src/lib/api.ts::thing"],
     "check": {"kind": "test", "path": "web/src/lib/api.test.ts"}},
    {"id": "P3", "job": "place `mystery`", "owner": "parent", "touchpoints": []},
]


def _described(pieces=None, **extra) -> str:
    body = {"id": "B1", "pieces": PIECES if pieces is None else pieces, **extra}
    return f"Build it.\n\n```block\n{json.dumps(body, indent=1)}\n```\n\n## Acceptance\n- x\n"


BLOCK = block_of({"description": _described()})
ALL_PATHS = ["backend/app/models/__init__.py::Thing", "web/src/lib/api.ts::thing"]


# ---- the record --------------------------------------------------------------------------

def test_the_record_is_read_from_the_description():
    assert [p.id for p in BLOCK.pieces] == ["P1", "P2", "P3"]
    assert [p.owner for p in BLOCK.pieces] == ["parent", "subagent", "parent"]
    assert list(BLOCK.touchpoints) == ALL_PATHS


def test_a_plain_item_and_a_block_of_one_piece_are_not_blocks():
    assert block_of({"description": "no fence"}) is None
    assert block_of(None) is None
    assert block_of({"description": _described(PIECES[:1])}) is None


@pytest.mark.parametrize("text", [
    "```block\nnot json\n```\n",
    "```block\n{\"pieces\": []}\n```\n",
    "```block\n{\"pieces\": [",
    _described([PIECES[0], PIECES[0]]),
    _described([PIECES[0], {"id": "P2"}]),
    _described() + _described(),
])
def test_a_block_that_cannot_be_read_is_never_a_plain_item(text):
    with pytest.raises(BlockUnreadable):
        block_of({"description": text})
    assert block_mod.is_block({"description": text})


def test_a_piece_with_no_check_or_no_path_stays_with_the_parent():
    rows = [{**PIECES[1], "check": None}, {**PIECES[1], "id": "P9", "touchpoints": []}]
    assert [p.owner for p in block_of({"description": _described(rows)}).pieces] == [
        "parent", "parent"]


def test_the_tier_floor_is_frontier():
    assert [parent_tier(t) for t in ("cheap", "", "frontier", "s")] == [
        "frontier", "frontier", "frontier", "s"]


def test_the_wall_clock_is_longer_than_an_items_and_grows_with_the_block():
    two = block_of({"description": _described(PIECES[:2])})
    many = block_of({"description": _described(
        [{**PIECES[0], "id": f"P{i}"} for i in range(50)])})
    assert 3600 < two.wall_clock(3600) < BLOCK.wall_clock(3600) < many.wall_clock(3600)
    assert many.wall_clock(3600) == 3600 * block_mod.WALL_CLOCK_MAX


# ---- the delegation ----------------------------------------------------------------------

class _Ledger(_Planner):
    def __init__(self, clusters, details, **kw):
        super().__init__(clusters, details, **kw)
        self.updates: list[dict] = []

    def call(self, tool, **kw):
        if tool == "update_item":
            assert not self.delegations, "the paths are declared before the seat is taken"
            self.updates.append(kw)
            return {}
        return super().call(tool, **kw)


def _block_item(item_id="B", **kw):
    return {**_item(item_id, **kw), "description": _described()}


def _delegate(ledger, tmp_path, request=None, **kw):
    flags: dict = {}
    got = _delegate_next(ledger, "GRPH-A1", "w", set(), request, repo=tmp_path, base="",
                         bound_out=flags, **kw)
    return got, flags


@pytest.mark.parametrize("request_, brief, want", [
    (None, "cheap", "frontier"), ("cheap", "s", "frontier"), (None, "s", "s")])
def test_a_block_is_delegated_at_frontier_or_above(tmp_path, request_, brief, want):
    ledger = _Ledger([{"items": ["B"]}], {"B": _block_item(tier=brief, tps=ALL_PATHS)})
    (seed, _code, tier), flags = _delegate(ledger, tmp_path, request_)
    assert (seed, tier, ledger.delegations[0]["tier"]) == ("B", want, want)
    assert flags["block"] == BLOCK
    assert ledger.updates == []


def test_a_plain_item_keeps_its_tier(tmp_path):
    ledger = _Ledger([{"items": ["A"]}], {"A": _item("A", tier="cheap")})
    (_seed, _code, tier), flags = _delegate(ledger, tmp_path)
    assert tier == "cheap" and flags["block"] is None


def test_the_reservation_covers_every_piece(tmp_path):
    ledger = _Ledger([{"items": ["B"]}], {"B": _block_item(tps=ALL_PATHS[:1])})
    (seed, *_), _flags = _delegate(ledger, tmp_path)
    assert seed == "B"
    assert ledger.updates == [{"id": "B", "touchpoints": ALL_PATHS[1:]}]


def test_an_unreadable_block_is_refused_and_the_next_item_is_seated(tmp_path):
    broken = {**_item("B"), "description": "```block\n{\n```\n"}
    ledger = _Ledger([{"items": ["B"]}, {"items": ["Z"]}], {"B": broken, "Z": _item("Z")})
    (seed, *_), flags = _delegate(ledger, tmp_path)
    assert seed == "Z"
    [(item, why)] = flags["refused"]
    assert item == "B" and "unreadable" in why


def test_a_block_is_never_batched_as_seed_or_as_mate():
    tps = ("fleet/src/gbfleet/until.py",)
    details = {"A": _item("A", tps=tps), "B": _block_item(tps=tps), "C": _item("C", tps=tps)}
    assert batch_mates("A", ["A", "B", "C"], details, None, cap=3) == ["C"]
    assert batch_mates("B", ["A", "B", "C"], details, None, cap=3) == []


def test_a_block_does_not_fall_back_to_a_cheap_lane():
    wave = Wave()
    wave.adapters.dead["gone"] = "no binary"
    launched = lambda adapter, model, **kw: (adapter, model)  # noqa: E731
    lanes = {"cheap": TierLane("small", "m"), "frontier": TierLane("gone", "m")}
    pick = lambda lanes, chosen=("gone", "m"): block_lane(  # noqa: E731
        chosen, "own", wave=wave, tiers=TierTable(lanes=lanes), launch_for=launched)
    assert pick(lanes) is None
    assert pick({**lanes, "s": TierLane("big", "x")})[1][:2] == ("big", "x")
    assert pick(lanes, ("alive", "m")) == ("own", ("alive", "m"))


# ---- the drain, end to end ---------------------------------------------------------------

def _drain(git_repo, tmp_path, scripts, state, monkeypatch, *, tiers, dead=None, matrix=None,
           **kw):
    events: list = []
    monkeypatch.setattr(observe, "emit", lambda kind, **f: events.append((kind, f)))
    if dead:
        from gbfleet.drain_outcome import AdapterHealth
        real = AdapterHealth.is_dead
        monkeypatch.setattr(AdapterHealth, "is_dead", lambda s, a: a == dead or real(s, a))
    launches: list = []
    inner = _factory(scripts, "works_then_exits")

    def launch_for(adapter, model="", *a, **k):
        def factory(seat, tree, instruction_file, debug_file=None):
            launches.append((model, seat, Path(instruction_file).read_text()))
            return inner(seat, tree, instruction_file, debug_file)
        return factory

    delegations: list = []
    workspace = tmp_path / "ws"
    planner, supervisor = _clients(
        workspace, clusters=1, cluster_items=[["GRPH-7"]], delegations=delegations,
        updates=[], item_details={"GRPH-7": {"description": _described(),
                                             "touchpoints": ALL_PATHS}}, **kw)
    result = run(
        git_repo, inner, planner, supervisor, api_key=KEY, server="http://gb.invalid",
        adapter="fake", launch_for=launch_for, tiers=tiers, matrix=matrix, state=state,
        workspace=workspace, poll=0, sleep=lambda _: None, empty_ticks=1)
    return result, launches, delegations, events


def test_the_drain_gives_a_block_to_one_frontier_child(
        git_repo, tmp_path, scripts, state, monkeypatch):
    tiers = TierTable(lanes={"cheap": TierLane("fake", "small"),
                             "frontier": TierLane("fake", "large")})
    result, launches, delegations, events = _drain(
        git_repo, tmp_path, scripts, state, monkeypatch, tiers=tiers, bound_seats=True)
    assert result.spawned == 1, result.detail
    assert [(d["id"], d["tier"]) for d in delegations] == [("GRPH-7", "frontier")]
    [(model, seat, text)] = launches
    assert model == "large" and seat.item == "GRPH-7" and seat.declare["tier"] == "frontier"
    assert "GRPH-7 is a BLOCK of 3 pieces" in text and "Block-Piece: GRPH-7/" in text
    [said] = [f for k, f in events if k == "block_parent"]
    assert said["wall_clock"] == BLOCK.wall_clock(Limits().child_wall_clock)


@pytest.mark.parametrize("dead, bound", [("gone", True), (None, False)])
def test_a_block_nobody_can_parent_is_not_spawned(
        git_repo, tmp_path, scripts, state, monkeypatch, dead, bound):
    """A dead frontier lane beside a live cheap one, and a server that gave no bound seat."""
    tiers = TierTable(lanes={"cheap": TierLane("fake", "small"),
                             "frontier": TierLane("gone", "large")})
    result, launches, delegations, _events = _drain(
        git_repo, tmp_path, scripts, state, monkeypatch, tiers=tiers, dead=dead,
        bound_seats=bound)
    assert result.spawned == 0 and launches == []
    assert any(d.get("withdraw") for d in delegations)


def test_a_block_with_no_model_at_frontier_is_not_run_on_the_drains_own_adapter(
        git_repo, tmp_path, scripts, state, monkeypatch):
    from gbfleet.matrix import Matrix
    result, launches, _delegations, events = _drain(
        git_repo, tmp_path, scripts, state, monkeypatch, tiers=TierTable(),
        matrix=Matrix(rows=[], path=None), bound_seats=True)
    assert result.spawned == 0 and launches == []
    assert any(k == "delegate_refused" and "block parent" in f["detail"] for k, f in events)


# ---- stopped, salvaged, resumed ----------------------------------------------------------

def _git(cwd, *args):
    return subprocess.run(["git", *args], cwd=cwd, check=True, capture_output=True,
                          text=True).stdout


def test_a_stopped_parent_is_salvaged_and_the_next_keeps_its_finished_pieces(
        git_repo, tmp_path, scripts, state):
    body = tmp_path / "parent.py"
    body.write_text(
        "import pathlib, subprocess, time\n"
        "pathlib.Path('one.py').write_text('1\\n')\n"
        "subprocess.run(['git', 'add', 'one.py'], check=True)\n"
        "subprocess.run(['git', '-c', 'user.name=t', '-c', 'user.email=t@t', 'commit',"
        " '-qm', 'GRPH-7: model\\n\\nBlock-Piece: GRPH-7/P1'], check=True)\n"
        "pathlib.Path('half.tmp').write_text('half\\n')\n"
        "pathlib.Path('half.tmp').rename('half.py')\n"
        "time.sleep(300)\n")
    scripts["parent"] = body
    workspace = tmp_path / "ws"
    server = _server(workspace)
    limits = Limits(max_workers=1)
    texts: list[str] = []
    lanes = (("cheap", "fake", "small", ""),)
    saved: list[float | None] = []
    children: list = []
    wave = Wave()

    def start(which, code, items):
        inner = _factory(scripts, which)

        def factory(seat, tree, instruction_file, debug_file=None):
            texts.append(Path(instruction_file).read_text())
            return inner(seat, tree, instruction_file, debug_file)

        _start(wave, [Seat(code=code, server_url="http://gb.invalid", api_key=KEY,
                           item="GRPH-7", block=BLOCK, lanes=lanes)],
               factory, git_repo, workspace, "w", server, limits, items=items,
               into=children, base="main" if "main" in _git(git_repo, "branch") else "HEAD",
               persist=lambda: saved.append(adopt.snapshot_of(children[-1]).wall_clock_cap))
        return children[-1]

    first = start("parent", "C-1", {})
    try:
        assert "P1 (to do; yours)" in texts[0] and "P2 (to do; goes to a subagent)" in texts[0]
        until = time.monotonic() + 60
        while not (first.worktree / "half.py").exists():
            assert first.running and time.monotonic() < until, first.stdout_text()
            time.sleep(0.05)
        cap = BLOCK.wall_clock(limits.child_wall_clock)
        assert saved == [cap], "a takeover reads the cap from the first record"
        # Past an item child's cap, inside the block's: still running.
        first.started_at = time.monotonic() - limits.child_wall_clock - 60
        watch_tick(wave, children, limits, server)
        assert first.running
        first.started_at = time.monotonic() - cap - 1
        watch_tick(wave, children, limits, server)
        assert first.stopped_because is Reason.WALL_CLOCK
    finally:
        if first.running:
            first.process.kill()
    assert not first.worktree.exists()
    assert _git(git_repo, "log", "-1", "--format=%s", first.branch).startswith("WIP: salvaged")

    second = start("works_then_exits", "C-2", {
        "GRPH-7": {"status": "next", "claimed_by": "", "branch": first.branch}})
    second.process.wait(timeout=60)
    assert second.branch == first.branch
    assert (second.worktree / "one.py").exists() and (second.worktree / "half.py").exists()
    assert "P1 (DONE; yours)" in texts[1] and "P2 (to do;" in texts[1]
    assert "An earlier parent finished P1" in texts[1]


def test_only_this_blocks_own_trailer_lines_count(git_repo):
    for message in ("a\n\nBlock-Piece: GRPH-70/P2", "b: see Block-Piece: GRPH-7/P2 later",
                    "c\n\nBlock-Piece: GRPH-7/P3\nCo-Authored-By: x <x@x>",
                    "d\n\nBlock-Piece: GRPH-7/P99"):
        _git(git_repo, "-c", "user.name=t", "-c", "user.email=t@t", "commit",
             "--allow-empty", "-qm", message)
    assert done_pieces(git_repo, "GRPH-7", BLOCK) == ("P3",)


def test_an_unread_branch_is_not_a_branch_with_nothing_done(tmp_path):
    assert done_pieces(tmp_path / "missing", "GRPH-7", BLOCK) is None
    said = block_mod.clause(BLOCK, "GRPH-7", None)
    assert "could not be read for finished pieces" in said


# ---- the instruction, and a spawn by hand ------------------------------------------------

def test_a_run_with_no_subagents_leaves_every_piece_with_the_parent():
    seat = Seat(code="C", server_url="u", api_key="k", item="GRPH-7", block=BLOCK)
    text = instruction_for(seat, Path("/w"), "gb/x", subagents=0)
    assert "goes to a subagent" not in text and "Do not spawn vendor subagents" in text


def test_a_spawn_by_hand_refuses_a_cheap_block_parent(monkeypatch):
    class Client:
        def call(self, tool, **kw):
            return {"id": kw["id"], "description": _described()}

    class Fleet:
        client, attached, children = Client(), False, []
        limits = Limits()
        tiers = TierTable(lanes={"cheap": TierLane("fake", "small")})

    with pytest.raises(ValueError, match="block of 3 pieces"):
        mcp.call_tool(Fleet(), "spawn", {"enrolment_code": "C", "tier": "cheap",
                                         "item": "GRPH-7"})
