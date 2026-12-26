"""GRPH-2838 (GRPH-P141, "Subagents"): a block parent hands pieces to subagents with
`gbfleet piece run`. Pieces whose touchpoints do not collide run at the same time and the
rest one after another; a subagent runs at tier cheap unless its piece is marked higher; a
subagent that edits a file outside its piece's paths is stopped and the piece goes back.

The subagents here are real processes in a real repository. "At the same time" is asserted
by a rendezvous, not a clock: each of two stand-ins finishes only once it has seen the other
start, so a runner that ran them one after another returns the first one unfinished.

Sabotage, each run against this file (every one turned at least one test red):
- `pieces.startable`: drop the `collide` test -> the shared-symbol tests fail; start a piece
  only when nothing is ahead of it -> the rendezvous tests fail.
- `pieces.run`: skip the `stray` branch -> the four out-of-bounds tests fail (the piece is
  committed as done); treat any report as `done` -> the neighbour and no-report tests fail;
  start with no record of what was already uncommitted -> the rerun test fails.
- `pieces.run.begin`: use another lane when the tier has none -> the no-lane tests fail.
- `pieces.tier_of`: answer frontier -> the tier tests fail.
- `pieces._commit`: `-a` in place of `--only -- <files>` -> the parent's-edits test fails.
- `pieces.Watch`: forget what was changed before the run -> the parent's-edits test fails.
- `pieces.outside`: drop the generated-files rule -> the generated-file test fails.
- `supervisor.start_one`: drop the `_hand_block_to` call -> the handout tests fail.
- `until._loop`, `mcp.call_tool`: drop `lanes=` from the seat -> the drain tests, the
  hand-spawn test fail. `until._loop.piece_lane`: answer None -> the matrix test fails.
- `seat.instruction_for`: do not pass `seat.lanes` -> the handout and drain tests fail.
- `cli._piece`: drop `select`'s refusals, or `--widen` -> the command test fails.
- `supervisor.start_one`: drop the `_take_block_from` call -> the plain-start test fails.
  `pieces.clear`: leave the file -> the next-item test fails.
- `pieces.run.begin`: keep a piece's logs beside the handout -> the id and brief tests fail;
  let the `OSError` out -> the brief test fails. `block._piece`: accept `..` -> the id test
  fails.
- `pieces.adapter_start`: start the subagent in its own session, or leave the adapter's own
  seat config -> the launch test fails (the session half on POSIX only).
"""
from __future__ import annotations

import json
import os
import subprocess
import sys
import types
from pathlib import Path

import pytest

from gbfleet import block as block_mod, cli, observe, pieces
from gbfleet.block import BlockUnreadable, block_of, done_pieces
from gbfleet.pieces import DONE, REFUSED, RETURNED, Handout, Lane
from gbfleet.seat import Seat, instruction_for
from gbfleet.supervisor import Limits, Wave, _start
from gbfleet.tiers import TierLane, TierTable

from tests.test_block_parent import _drain
from tests.test_supervisor import KEY, _factory, _server

ITEM = "GRPH-7"
CHECK = {"kind": "test", "path": "tests/test_x.py"}
PIECES = [
    {"id": "P1", "job": "add the model", "owner": "parent",
     "touchpoints": ["app/models.py::Thing"], "check": None},
    {"id": "P2", "job": "add `get_thing` for: a thing can be read", "owner": "subagent",
     "touchpoints": ["app/api.py::get_thing"], "check": CHECK,
     "neighbours": ["app/models.py", "app/db.py"], "neighbours_omitted": 4},
    {"id": "P3", "job": "add the client call", "owner": "subagent",
     "touchpoints": ["web/client.ts::thing"], "check": CHECK},
    {"id": "P4", "job": "cache `get_thing`", "owner": "subagent",
     "touchpoints": ["app/api.py::get_thing", "app/cache.py"], "check": CHECK},
    {"id": "P5", "job": "document it", "owner": "subagent", "tier": "frontier",
     "touchpoints": ["docs/thing.md"], "check": {"kind": "generator", "path": None}},
]
CLAUSES = ["a thing can be read", "a thing can be listed"]
LANES = (Lane("cheap", "fake", "small"), Lane("frontier", "fake", "large", "high"))


def _block(pieces=None, **extra):
    body = {"id": "B1", "clauses": CLAUSES, "pieces": PIECES if pieces is None else pieces,
            **extra}
    return block_of({"description": f"```block\n{json.dumps(body)}\n```\n"})


BLOCK = _block()
BY_ID = {p.id: p for p in BLOCK.pieces}


def _git(cwd, *args):
    return subprocess.run(["git", *args], cwd=cwd, check=True, capture_output=True,
                          text=True).stdout


def _handout(lanes=LANES, subagents=None, block=BLOCK) -> Handout:
    return Handout(item=ITEM, block=block, lanes=tuple(lanes), subagents=subagents)


# ---- stand-in subagents --------------------------------------------------------------------

#: One stand-in: `write` these files, wait for the `after` markers, say `report`, exit `code`.
#: `hang` keeps it alive after its edits, so only a stop ends it.
STANDIN = r"""
import json, pathlib, sys, time
spec = json.loads(sys.argv[1])
marks = pathlib.Path(spec["marks"])
(marks / (spec["id"] + ".started")).write_text(
    "\n".join(sorted(p.name for p in marks.iterdir())))
for rel, text in spec.get("write", {}).items():
    path = pathlib.Path(rel)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text)
until = time.monotonic() + 60
for other in spec.get("after", []):
    while not (marks / other).exists():
        if time.monotonic() > until:
            sys.exit(9)
        time.sleep(0.02)
if spec.get("hang"):
    time.sleep(300)
if spec.get("report") is not None:
    pathlib.Path(spec["result"]).write_text(spec["report"] + "\n")
(marks / (spec["id"] + ".ended")).write_text("")
sys.exit(spec.get("code", 0))
"""


class Subagents:
    """A `start` that runs a stand-in per piece and records the lane each was started on."""

    def __init__(self, tmp_path: Path, specs: dict[str, dict]):
        tmp_path.mkdir(parents=True, exist_ok=True)
        self.script = tmp_path / "standin.py"
        self.script.write_text(STANDIN, encoding="utf-8")
        self.marks = tmp_path / "marks"
        self.marks.mkdir()
        self.specs = specs
        self.lanes: dict[str, Lane] = {}
        self.briefs: dict[str, str] = {}
        self.processes: dict[str, subprocess.Popen] = {}
        self.cwd: Path | None = None

    def bind(self, worktree: Path) -> "Subagents":
        self.cwd = worktree
        return self

    def __call__(self, lane: Lane, instruction: Path, logs: Path) -> subprocess.Popen:
        pid = logs.name
        self.lanes[pid] = lane
        self.briefs[pid] = instruction.read_text(encoding="utf-8")
        spec = {"report": "done", **self.specs.get(pid, {}), "id": pid,
                "marks": str(self.marks), "result": str(logs / "result")}
        self.processes[pid] = subprocess.Popen(
            [sys.executable, str(self.script), json.dumps(spec)], cwd=str(self.cwd))
        return self.processes[pid]

    def seen_at_start(self, pid: str) -> list[str]:
        return (self.marks / f"{pid}.started").read_text().split()


def _run(repo: Path, subagents: Subagents, ids: list[str], *, handout=None, **kw):
    handout = handout or _handout()
    wanted, refused = pieces.select(handout, done_pieces(repo, ITEM, handout.block) or (), ids)
    got = pieces.run(handout, repo, wanted, start=subagents.bind(repo), poll=0.05, **kw)
    return {r.piece: r for r in [*refused, *got]}


def _files_in(repo: Path, sha: str) -> list[str]:
    return sorted(_git(repo, "show", "--name-only", "--format=", sha).split())


# ---- the record ----------------------------------------------------------------------------

def test_the_record_carries_a_pieces_tier_neighbours_and_the_blocks_clauses():
    assert [p.tier for p in BLOCK.pieces] == ["", "", "", "", "frontier"]
    assert BY_ID["P2"].neighbours == ("app/models.py", "app/db.py")
    assert BY_ID["P2"].neighbours_omitted == 4
    assert list(BLOCK.clauses) == CLAUSES
    assert block_mod.parse(block_mod.record(BLOCK)) == BLOCK


def test_a_tier_nobody_can_run_is_not_read_as_cheap():
    with pytest.raises(BlockUnreadable, match="medium"):
        _block([PIECES[0], {**PIECES[1], "tier": "medium"}])
    assert _block([PIECES[0], {**PIECES[1], "tier": "cheap"}]).pieces[1].tier == ""


# ---- the order -----------------------------------------------------------------------------

def test_disjoint_pieces_go_together_and_pieces_that_share_a_symbol_go_in_order():
    p2, p3, p4, p5 = (BY_ID[i] for i in ("P2", "P3", "P4", "P5"))
    assert not pieces.collide(p2, p3) and pieces.collide(p2, p4)
    assert [[p.id for p in w] for w in pieces.waves([p2, p3, p4, p5])] == [
        ["P2", "P3", "P5"], ["P4"]]
    assert [p.id for p in pieces.startable([p2, p3, p4, p5], [], 9)] == ["P2", "P3", "P5"]
    # P4 waits behind P2 while P2 runs, and while P2 itself is still waiting for room.
    assert [p.id for p in pieces.startable([p3, p4], [p2], 9)] == ["P3"]
    assert [p.id for p in pieces.startable([p2, p4, p3], [], 1)] == ["P2"]
    assert [p.id for p in pieces.startable([p4, p2], [], 9)] == ["P4"]


def test_two_pieces_with_disjoint_touchpoints_run_at_the_same_time(git_repo, tmp_path):
    subs = Subagents(tmp_path, {
        "P2": {"write": {"app/api.py": "a\n"}, "after": ["P3.started"]},
        "P3": {"write": {"web/client.ts": "c\n"}, "after": ["P2.started"]},
    })
    got = _run(git_repo, subs, ["P2", "P3"])
    assert {i: r.state for i, r in got.items()} == {"P2": DONE, "P3": DONE}, got
    # Each commit holds its own piece and nothing of the other's.
    assert _files_in(git_repo, got["P2"].commit) == ["app/api.py"]
    assert _files_in(git_repo, got["P3"].commit) == ["web/client.ts"]
    assert done_pieces(git_repo, ITEM, BLOCK) == ("P2", "P3")
    assert _git(git_repo, "status", "--porcelain") == ""


def test_two_pieces_that_share_a_symbol_run_one_after_another(git_repo, tmp_path):
    subs = Subagents(tmp_path, {
        "P2": {"write": {"app/api.py": "a\n"}},
        "P4": {"write": {"app/api.py": "a\nb\n", "app/cache.py": "c\n"}},
    })
    got = _run(git_repo, subs, ["P2", "P4"])
    assert {i: r.state for i, r in got.items()} == {"P2": DONE, "P4": DONE}, got
    # P4 started only after P2 had ended, and builds on P2's commit.
    assert "P2.ended" in subs.seen_at_start("P4")
    assert "P4.started" not in subs.seen_at_start("P2")
    assert _git(git_repo, "rev-parse", f"{got['P4'].commit}~1").strip() == got["P2"].commit
    assert _files_in(git_repo, got["P4"].commit) == ["app/api.py", "app/cache.py"]


def test_the_cap_holds_back_a_piece_that_collides_with_nothing(git_repo, tmp_path):
    subs = Subagents(tmp_path, {"P2": {"write": {"app/api.py": "a\n"}},
                                "P3": {"write": {"web/client.ts": "c\n"}}})
    got = _run(git_repo, subs, ["P2", "P3"], handout=_handout(subagents=1))
    assert [r.state for r in got.values()] == [DONE, DONE]
    assert "P2.ended" in subs.seen_at_start("P3")
    with pytest.raises(pieces.PiecesError, match="no subagents"):
        _run(git_repo, subs, ["P2"], handout=_handout(subagents=0))


# ---- the tier ------------------------------------------------------------------------------

def test_a_subagent_runs_at_cheap_unless_its_piece_is_marked_higher(git_repo, tmp_path):
    subs = Subagents(tmp_path, {
        "P2": {"write": {"app/api.py": "a\n"}}, "P3": {"write": {"web/client.ts": "c\n"}},
        "P5": {"write": {"docs/thing.md": "d\n"}}})
    got = _run(git_repo, subs, ["P2", "P3", "P5"], marks={"P3": "frontier"})
    assert [r.state for r in got.values()] == [DONE, DONE, DONE], got
    assert subs.lanes["P2"] == LANES[0], "unmarked: cheap"
    assert subs.lanes["P5"] == LANES[1], "marked on the record"
    assert subs.lanes["P3"] == LANES[1], "marked by the parent for this run"
    assert got["P2"].tier == "cheap" and got["P5"].tier == "frontier"
    assert "tier cheap (fake:small)" in _git(git_repo, "show", "-s", got["P2"].commit)


def test_a_piece_whose_tier_has_no_lane_is_not_run_on_another(git_repo, tmp_path):
    subs = Subagents(tmp_path, {"P2": {"write": {"app/api.py": "a\n"}}})
    got = _run(git_repo, subs, ["P2", "P5"], handout=_handout(lanes=LANES[:1]))
    assert got["P2"].state == DONE
    assert got["P5"].state == REFUSED and "no lane at tier frontier" in got["P5"].reason
    assert "P5" not in subs.lanes


# ---- the gate ------------------------------------------------------------------------------

def test_a_subagent_that_edits_outside_its_piece_is_stopped_and_the_piece_returns(
        git_repo, tmp_path):
    subs = Subagents(tmp_path, {"P2": {
        "write": {"app/api.py": "a\n", "app/models.py": "not mine\n"}, "hang": True}})
    got = _run(git_repo, subs, ["P2"])
    r = got["P2"]
    assert r.state == RETURNED and r.outside == ["app/models.py"] and r.beside == []
    assert "app/models.py" in r.reason
    # Stopped, not waited out: it would have hung for 300s and never reported.
    assert subs.processes["P2"].poll() is not None
    assert not (subs.marks / "P2.ended").exists()
    # Nothing records the piece as done, and its own edit is left for the parent.
    assert done_pieces(git_repo, ITEM, BLOCK) == ()
    assert r.files == ["app/api.py"] and (git_repo / "app/api.py").read_text() == "a\n"
    assert "RETURNED TO YOU" in pieces.result_text(r) and "--widen P2=" in pieces.result_text(r)


def test_a_piece_that_finishes_having_edited_outside_is_not_committed_as_done(
        git_repo, tmp_path):
    """The stand-in reports done and exits before the next reading of the tree."""
    subs = Subagents(tmp_path, {"P2": {
        "write": {"app/api.py": "a\n", "scratch.txt": "notes\n"}}})
    got = _run(git_repo, subs, ["P2"])
    assert got["P2"].state == RETURNED and got["P2"].outside == ["scratch.txt"]
    assert done_pieces(git_repo, ITEM, BLOCK) == ()


def test_an_edit_outside_every_running_piece_stops_all_of_them_and_says_why(
        git_repo, tmp_path):
    subs = Subagents(tmp_path, {
        "P2": {"write": {"app/api.py": "a\n"}, "after": ["P3.started"], "hang": True},
        "P3": {"write": {"web/client.ts": "c\n", "app/db.py": "x\n"},
               "after": ["P2.started"], "hang": True}})
    got = _run(git_repo, subs, ["P2", "P3"])
    assert [r.state for r in got.values()] == [RETURNED, RETURNED]
    assert got["P2"].beside == ["P3"] and got["P3"].beside == ["P2"]
    assert "cannot say which" in got["P2"].reason
    assert all(p.poll() is not None for p in subs.processes.values())
    assert done_pieces(git_repo, ITEM, BLOCK) == ()


def test_a_later_piece_is_not_blamed_for_what_an_earlier_one_left(git_repo, tmp_path):
    subs = Subagents(tmp_path, {
        "P2": {"write": {"app/api.py": "a\n", "app/models.py": "stray\n"}, "hang": True},
        "P4": {"write": {"app/cache.py": "c\n"}}})
    got = _run(git_repo, subs, ["P2", "P4"])
    assert got["P2"].state == RETURNED and got["P4"].state == DONE, got
    # The stray file is nobody's. The file the two share is P4's too, so what P2 left in
    # it goes into P4's commit.
    assert _files_in(git_repo, got["P4"].commit) == ["app/api.py", "app/cache.py"]
    assert "?? app/models.py" in _git(git_repo, "status", "--porcelain")


def test_a_subagent_that_needs_a_neighbour_changed_stops_and_the_piece_returns(
        git_repo, tmp_path):
    subs = Subagents(tmp_path, {"P2": {"report": "stopped: app/models.py must export Thing"}})
    got = _run(git_repo, subs, ["P2"])
    assert got["P2"].state == RETURNED
    assert got["P2"].reason == "stopped: app/models.py must export Thing"
    assert got["P2"].outside == [] and done_pieces(git_repo, ITEM, BLOCK) == ()


@pytest.mark.parametrize("spec, why", [
    ({"write": {"app/api.py": "a\n"}, "report": None}, "without reporting"),
    ({"write": {"app/api.py": "a\n"}, "code": 3}, "exited 3"),
    ({}, "changed none of its files"),
])
def test_a_piece_is_done_only_when_its_subagent_said_so_and_changed_it(
        git_repo, tmp_path, spec, why):
    got = _run(git_repo, Subagents(tmp_path, {"P2": spec}), ["P2"])
    assert got["P2"].state == RETURNED and why in got["P2"].reason
    assert done_pieces(git_repo, ITEM, BLOCK) == ()


def test_a_subagent_that_runs_too_long_is_stopped(git_repo, tmp_path):
    subs = Subagents(tmp_path, {"P2": {"write": {"app/api.py": "a\n"}, "hang": True}})
    ticks = iter(range(0, 10_000, 100))
    got = _run(git_repo, subs, ["P2"], wall_clock=150, clock=lambda: next(ticks))
    assert got["P2"].state == RETURNED and "ran past 150s" in got["P2"].reason
    assert subs.processes["P2"].poll() is not None


def test_what_the_parent_left_changed_is_not_the_subagents_and_is_not_committed(
        git_repo, tmp_path):
    """A tracked file edited, a new file staged and a new file not staged: the three ways
    the parent's half-built piece sits in the worktree a subagent shares."""
    (git_repo / "README.md").write_text("the parent's half-built piece\n")
    (git_repo / "app").mkdir()
    (git_repo / "app/models.py").write_text("staged by the parent\n")
    _git(git_repo, "add", "app/models.py")
    (git_repo / "app/db.py").write_text("not staged\n")
    # A cheap model writes the word its own way; `Done.` is still the report.
    subs = Subagents(tmp_path, {"P2": {"write": {"app/api.py": "a\n"}, "report": "Done."}})
    got = _run(git_repo, subs, ["P2"])
    assert got["P2"].state == DONE, got
    assert _files_in(git_repo, got["P2"].commit) == ["app/api.py"]
    assert sorted(_git(git_repo, "status", "--porcelain").splitlines()) == [
        " M README.md", "?? app/db.py", "A  app/models.py"]


def test_a_widened_piece_may_change_the_path_it_was_widened_by(git_repo, tmp_path):
    subs = Subagents(tmp_path, {"P2": {
        "write": {"app/api.py": "a\n", "app/models.py": "now mine\n"}}})
    handout = _handout()
    wide = pieces.widened(BY_ID["P2"], {"P2": ["app/models.py"]})
    got = pieces.run(handout, git_repo, [wide], start=subs.bind(git_repo), poll=0.05)
    assert got[0].state == DONE
    assert _files_in(git_repo, got[0].commit) == ["app/api.py", "app/models.py"]
    # And it now collides with the piece that owns that file.
    assert pieces.collide(wide, BY_ID["P1"]) and not pieces.collide(BY_ID["P2"], BY_ID["P1"])


def test_a_returned_pieces_edits_are_committed_when_it_is_run_again_and_finishes(
        git_repo, tmp_path):
    """First attempt stops for a neighbour and leaves its own file uncommitted. The second,
    widened, only has the neighbour left to change."""
    first = _run(git_repo, Subagents(tmp_path / "1", {"P2": {
        "write": {"app/api.py": "a\n"}, "report": "stopped: app/models.py must change"}}),
        ["P2"])
    assert first["P2"].state == RETURNED and first["P2"].files == ["app/api.py"]
    wide = pieces.widened(BY_ID["P2"], {"P2": ["app/models.py"]})
    subs = Subagents(tmp_path / "2", {"P2": {"write": {"app/models.py": "m\n"}}})
    [got] = pieces.run(_handout(), git_repo, [wide], start=subs.bind(git_repo), poll=0.05)
    assert got.state == DONE, got
    assert _files_in(git_repo, got.commit) == ["app/api.py", "app/models.py"]
    assert _git(git_repo, "status", "--porcelain") == ""


def test_a_generated_file_is_let_through_as_the_pr_gate_lets_it():
    assert pieces.outside(["AGENTS.md", ".claude/agents/x.md", "app/api.py"],
                          BY_ID["P2"]) == []
    assert pieces.outside(["app/models.py", "app/api.test.py"], BY_ID["P2"]) == [
        "app/api.test.py", "app/models.py"]


# ---- what is asked for ---------------------------------------------------------------------

def test_only_a_piece_that_may_go_to_a_subagent_and_is_not_done_is_handed_out():
    wanted, refused = pieces.select(_handout(), ("P3",), [])
    assert [p.id for p in wanted] == ["P2", "P4", "P5"] and refused == []
    wanted, refused = pieces.select(_handout(), ("P3",), ["P1", "P3", "P4", "P9"])
    assert [p.id for p in wanted] == ["P4"]
    assert {r.piece: r.reason.split(":")[0] for r in refused} == {
        "P1": "it is the parent's", "P3": "the branch already records it done",
        "P9": "GRPH-7 has no piece P9"}


def test_a_subagent_is_told_its_piece_and_nothing_else(tmp_path):
    text = pieces.brief(_handout(), BY_ID["P2"], result=tmp_path / "result",
                        notes="Thing has an integer id.")
    assert "Your piece is P2: add `get_thing` for: a thing can be read" in text
    assert "- app/api.py::get_thing" in text and "check passes: test tests/test_x.py" in text
    # The clause its job names, not every clause of the block.
    assert "- a thing can be read" in text and "a thing can be listed" not in text
    assert "Notes from the block parent:\nThing has an integer id." in text
    assert "READ ONLY (4 more not listed):\n- app/models.py\n- app/db.py" in text
    assert str(tmp_path / "result") in text and "do NOT change it" in text
    assert "register_agent" not in text and "enrolment" not in text
    # A job that names no clause gets all of them.
    assert "a thing can be listed" in pieces.brief(_handout(), BY_ID["P3"], result=tmp_path)


# ---- the handout: supervisor to parent -----------------------------------------------------

def _start_parent(git_repo, tmp_path, scripts, seat, limits=None):
    texts: list[str] = []
    children: list = []
    inner = _factory(scripts, "works_then_exits")

    def factory(s, tree, instruction_file, debug_file=None):
        texts.append(Path(instruction_file).read_text())
        return inner(s, tree, instruction_file, debug_file)

    workspace = tmp_path / "ws"
    _start(Wave(), [seat], factory, git_repo, workspace, "w", _server(workspace),
           limits or Limits(max_workers=1), items={}, into=children,
           base="main" if "main" in _git(git_repo, "branch") else "HEAD")
    return children[-1], texts[0]


def test_the_parent_is_left_its_block_and_told_how_to_hand_pieces_out(
        git_repo, tmp_path, scripts, state):
    lanes = (("cheap", "fake", "small", ""), ("frontier", "fake", "large", "high"))
    seat = Seat(code="C-1", server_url="http://gb.invalid", api_key=KEY, item=ITEM,
                block=BLOCK, lanes=lanes)
    child, text = _start_parent(git_repo, tmp_path, scripts, seat,
                                Limits(max_workers=1, subagents=2))
    child.process.wait(timeout=60)
    assert "`gbfleet piece run`" in text
    assert "Lanes on this run: cheap=fake:small; frontier=fake:large@high." in text
    assert "P5 (to do; goes to a subagent, at tier frontier)" in text
    got = pieces.read(child.worktree)
    assert got == Handout(item=ITEM, block=BLOCK, lanes=LANES, subagents=2)
    # Beside the checkout, not in it: nothing for salvage or the touchpoint gate to see.
    assert pieces.HANDOUT not in _git(child.worktree, "status", "--porcelain", "-uall")
    assert pieces.plan_text(got, ()).splitlines()[1:4] == [
        "wave 1 (at the same time):",
        "- P2 at tier cheap (fake:small) [app/api.py::get_thing]: add `get_thing` for: "
        "a thing can be read",
        "- P3 at tier cheap (fake:small) [web/client.ts::thing]: add the client call"]


def test_a_block_that_could_not_be_left_is_said_and_the_parent_keeps_its_pieces(
        git_repo, tmp_path, scripts, state, monkeypatch):
    events: list = []
    monkeypatch.setattr(observe, "emit", lambda kind, **f: events.append((kind, f)))

    def refuse(*a, **k):
        raise pieces.PiecesError("disk full")

    monkeypatch.setattr(pieces, "write", refuse)
    seat = Seat(code="C-1", server_url="http://gb.invalid", api_key=KEY, item=ITEM,
                block=BLOCK, lanes=(("cheap", "fake", "small", ""),))
    child, text = _start_parent(git_repo, tmp_path, scripts, seat)
    child.process.wait(timeout=60)
    assert "mapped no lane for a subagent" in text and "Lanes on this run" not in text
    assert [f["detail"] for k, f in events if k == "block_pieces_unwritten"] == [
        "GRPH-7: its pieces cannot be handed to subagents: disk full"]


def test_a_parent_with_no_lane_or_no_subagents_is_not_told_to_hand_out():
    seat = Seat(code="C", server_url="u", api_key="k", item=ITEM, block=BLOCK)
    text = instruction_for(seat, Path("/w"), "gb/x")
    assert "mapped no lane for a subagent" in text
    assert "goes to a subagent" not in text and block_mod.KEPT_TRAILER not in text
    lanes = (("cheap", "fake", "small", ""),)
    none = instruction_for(Seat(code="C", server_url="u", api_key="k", item=ITEM,
                                block=BLOCK, lanes=lanes), Path("/w"), "gb/x", subagents=0)
    assert "gbfleet piece" not in none and "goes to a subagent" not in none


CHEAP = (("cheap", "fake", "small", ""),)


def test_the_parent_is_told_to_hand_out_before_it_builds_a_marked_piece():
    """GRPH-3091. "May be handed to a subagent" was read as leave to build everything."""
    text = block_mod.clause(BLOCK, ITEM, (), None, CHEAP)
    assert "P2 (to do; goes to a subagent)" in text
    assert "run `gbfleet piece run` for them" in text
    assert "before you build any of them yourself" in text
    assert "only when its subagent ran and the piece came back, or when you have a reason" in text
    assert f"`Block-Piece-Kept: {ITEM}/<piece id> <reason>`" in text
    # P5 is marked for frontier, and this run has no lane there: `piece run` would refuse it.
    assert "P5 (to do; yours)" in text


@pytest.mark.parametrize("block, done", [
    (_block(PIECES[:1] + [{**PIECES[1], "owner": "parent"}]), ()),
    (_block(PIECES[:2]), ("P2",)),
    (_block(PIECES[:1] + PIECES[4:]), ()),
])
def test_a_block_with_no_marked_piece_to_do_is_not_told_to_hand_out(block, done):
    text = block_mod.clause(block, ITEM, done, None, CHEAP)
    assert "gbfleet piece" not in text and block_mod.KEPT_TRAILER not in text


def test_a_bounced_piece_goes_out_again_only_where_the_run_can_start_it():
    block = block_mod.replace(BLOCK, bounced=("P2",), bounce_key="k")
    assert "`--note`)" in block_mod.clause(block, ITEM, ("P1",), None, CHEAP)
    assert "`--note`" not in block_mod.clause(block, ITEM, ("P1",), 0, CHEAP)


def test_a_handout_that_is_missing_or_unreadable_is_not_an_empty_block(git_repo):
    with pytest.raises(pieces.PiecesError, match="no block was handed"):
        pieces.read(git_repo)
    path = pieces.write(git_repo, ITEM, BLOCK, [("cheap", "fake", "small", "")])
    path.write_text("{", encoding="utf-8")
    with pytest.raises(pieces.PiecesError, match="cannot be read"):
        pieces.read(git_repo)
    with pytest.raises(pieces.PiecesError, match="not a git checkout"):
        pieces.read(git_repo.parent)


def test_the_next_item_in_the_slot_does_not_read_the_last_items_block(
        git_repo, tmp_path, scripts, state, monkeypatch):
    """A slot's worktree is used again. The handout is beside it, so the start removes it."""
    from gbfleet import supervisor
    from gbfleet.worktree import Worktree

    seat = Seat(code="C-1", server_url="http://gb.invalid", api_key=KEY, item=ITEM,
                block=BLOCK, lanes=(("cheap", "fake", "small", ""),))
    parent, _text = _start_parent(git_repo, tmp_path, scripts, seat)
    parent.process.wait(timeout=60)
    assert pieces.read(parent.worktree).item == ITEM
    # The same checkout, as the next child in the slot finds it: started on a plain item.
    tree = Worktree(path=parent.worktree, branch=parent.branch, repo=git_repo)
    plain = Seat(code="C-2", server_url="http://gb.invalid", api_key=KEY, item="GRPH-8")
    events: list = []
    monkeypatch.setattr(observe, "emit", lambda kind, **f: events.append((kind, f)))
    real = pieces.clear

    def stuck(_worktree):
        raise pieces.PiecesError("could not remove it: in use")

    # One that cannot be removed is said, by name: the next child would read it.
    monkeypatch.setattr(pieces, "clear", stuck)
    supervisor._take_block_from(tree, plain)
    assert [f["detail"] for k, f in events if k == "block_pieces_left"] == [
        "GRPH-8: an earlier block is still beside this checkout, and `gbfleet piece` would "
        "read it: could not remove it: in use"]
    assert pieces.read(parent.worktree).item == ITEM
    monkeypatch.setattr(pieces, "clear", real)
    supervisor._take_block_from(tree, plain)
    with pytest.raises(pieces.PiecesError, match="no block was handed"):
        pieces.read(parent.worktree)
    assert len([k for k, _f in events if k == "block_pieces_left"]) == 1
    assert pieces.clear(parent.worktree) is False
    assert pieces.clear(tmp_path) is False, "no checkout, so no handout to read either"


def test_a_plain_start_takes_an_earlier_block_away(git_repo, tmp_path, scripts, state,
                                                   monkeypatch):
    """The call in `start_one`, not only the helper."""
    cleared: list = []
    real = pieces.clear
    monkeypatch.setattr(pieces, "clear", lambda w: cleared.append(Path(w)) or real(w))
    plain = Seat(code="C-2", server_url="http://gb.invalid", api_key=KEY, item="GRPH-8")
    child, _text = _start_parent(git_repo, tmp_path, scripts, plain)
    child.process.wait(timeout=60)
    assert cleared == [Path(child.worktree)]
    seat = Seat(code="C-1", server_url="http://gb.invalid", api_key=KEY, item=ITEM,
                block=BLOCK, lanes=(("cheap", "fake", "small", ""),))
    parent, _text = _start_parent(git_repo, tmp_path / "block", scripts, seat)
    parent.process.wait(timeout=60)
    assert cleared == [Path(child.worktree)], "a block parent's handout is written, not removed"


def test_a_piece_id_cannot_name_another_directory_or_the_handout(git_repo, tmp_path):
    for bad in ("..", ".", "-x", ".hidden"):
        with pytest.raises(BlockUnreadable, match="no usable id"):
            _block([PIECES[0], {**PIECES[1], "id": bad}])
    # An id that is the handout's own file name is an id like any other.
    block = _block([PIECES[0], {**PIECES[1], "id": pieces.HANDOUT}])
    pieces.write(git_repo, ITEM, block, [("cheap", "fake", "small", "")])
    handout = pieces.read(git_repo)
    subs = Subagents(tmp_path, {pieces.HANDOUT: {"write": {"app/api.py": "a\n"}}})
    got = _run(git_repo, subs, [pieces.HANDOUT], handout=handout)
    assert got[pieces.HANDOUT].state == DONE, got
    assert pieces.read(git_repo) == handout
    assert done_pieces(git_repo, ITEM, block) == (pieces.HANDOUT,)


def test_a_piece_whose_brief_cannot_be_written_is_not_started_and_the_rest_run(
        git_repo, tmp_path):
    logs = pieces.state_dir(git_repo) / pieces.LOGS
    logs.mkdir(parents=True)
    (logs / "P2").write_text("a file where the piece's directory goes", encoding="utf-8")
    subs = Subagents(tmp_path, {"P3": {"write": {"web/client.ts": "c\n"}}})
    got = _run(git_repo, subs, ["P2", "P3"])
    assert (got["P2"].state, got["P3"].state) == (REFUSED, DONE), got
    assert "its brief could not be written" in got["P2"].reason
    assert "P2" not in subs.processes


def test_the_lanes_come_from_the_tier_flags_then_from_what_resolves():
    tiers = TierTable(lanes={"cheap": TierLane("qwen-code", "q3"),
                             "frontier": TierLane("claude", "opus", "high"),
                             "odd": TierLane("x")})
    assert pieces.lanes_for(tiers) == (("cheap", "qwen-code", "q3", ""),
                                       ("frontier", "claude", "opus", "high"))
    asked: list[str] = []

    def resolve(tier):
        asked.append(tier)
        return ("grok", "g5", "") if tier == "s" else None

    assert pieces.lanes_for(TierTable(lanes={"cheap": TierLane("qwen-code")}), resolve) == (
        ("cheap", "qwen-code", "", ""), ("s", "grok", "g5", ""))
    assert asked == ["frontier", "s"], "a flag is the answer; only the rest are resolved"
    assert pieces.lanes_for(None) == ()


def test_the_drain_puts_the_runs_lanes_on_the_block_parents_seat(
        git_repo, tmp_path, scripts, state, monkeypatch):
    tiers = TierTable(lanes={"cheap": TierLane("fake", "small"),
                             "frontier": TierLane("fake", "large")})
    result, launches, _delegations, _events = _drain(
        git_repo, tmp_path, scripts, state, monkeypatch, tiers=tiers, bound_seats=True)
    assert result.spawned == 1, result.detail
    [(_model, seat, text)] = launches
    assert seat.lanes == (("cheap", "fake", "small", ""), ("frontier", "fake", "large", ""))
    assert "Lanes on this run: cheap=fake:small; frontier=fake:large." in text


def test_a_tier_with_no_flag_gets_its_lane_from_the_matrix(
        git_repo, tmp_path, scripts, state, monkeypatch):
    from gbfleet.matrix import Matrix

    asked: list[str] = []

    class Resolves(Matrix):
        def resolve(self, *, tier, **kw):
            asked.append(tier)
            win = (types.SimpleNamespace(harness="fake", model="tiny", effort="low")
                   if tier == "cheap" else None)
            return types.SimpleNamespace(winner=win, refused="no row")

    result, launches, _delegations, events = _drain(
        git_repo, tmp_path, scripts, state, monkeypatch,
        tiers=TierTable(lanes={"frontier": TierLane("fake", "large")}),
        matrix=Resolves(rows=[], path=None), bound_seats=True)
    assert result.spawned == 1, result.detail
    [(_model, seat, text)] = launches
    assert seat.lanes == (("cheap", "fake", "tiny", "low"), ("frontier", "fake", "large", ""))
    assert asked == ["cheap", "s"], "the flagged tier is not asked, and s resolves to nothing"
    assert "Lanes on this run: cheap=fake:tiny@low; frontier=fake:large." in text
    # Looking a lane up is not a spawn: nothing is logged as resolved for it.
    assert not [k for k, _f in events if k in ("resolved", "resolve_refused")]


def test_a_block_parent_spawned_by_hand_gets_the_tier_flags_as_its_lanes(
        git_repo, tmp_path, scripts, state, monkeypatch):
    from gbfleet import mcp
    from tests.test_tiers_and_bound_spawn import _call

    workspace = tmp_path / "ws"
    fleet = mcp.Fleet(
        repo=git_repo, workspace=workspace, client=_server(workspace),
        launch_for=lambda name, model="", tuning=None: _factory(
            scripts, "works_then_exits", adapter=name),
        tiers=TierTable.parse(["cheap=fake:small", "frontier=fake:large"]))
    monkeypatch.setattr(mcp, "_block_for", lambda _fleet, _item: BLOCK)
    out = _call(fleet, "spawn", tier="frontier", enrolment_code="WORKER-1", item=ITEM)
    assert not out.get("isError"), out
    [child] = fleet.children
    child.process.wait(timeout=60)
    assert pieces.read(child.worktree).lanes == (
        Lane("cheap", "fake", "small"), Lane("frontier", "fake", "large"))


# ---- the command ---------------------------------------------------------------------------

def _args(act, repo, *ids, **kw):
    return types.SimpleNamespace(command="piece", act=act, pieces=list(ids), path=str(repo),
                                 tier=kw.get("tier", []), note=kw.get("note", []),
                                 widen=kw.get("widen", []), wall_clock=None)


def test_the_command_hands_out_what_it_is_asked_and_says_what_came_back(
        git_repo, tmp_path, capsys, monkeypatch):
    monkeypatch.setattr(pieces, "POLL", 0.05)
    pieces.write(git_repo, ITEM, BLOCK, [("cheap", "fake", "small", "")])
    subs = Subagents(tmp_path, {
        "P2": {"write": {"app/api.py": "a\n", "app/models.py": "widened\n"}},
        "P3": {"write": {"web/client.ts": "c\n"}}}).bind(git_repo)
    code = cli._piece(_args("run", git_repo, "P1", "P2", "P3", "P5",
                            note=["P2=use the integer id"], widen=["P2=app/models.py"]),
                      start=subs)
    out = capsys.readouterr().out
    assert code == 1, "a piece that was not started is not a clean run"
    assert "P1: NOT STARTED. it is the parent's" in out
    assert "P5: NOT STARTED. no lane at tier frontier" in out
    assert "P2: DONE at tier cheap (fake:small)" in out and "P3: DONE" in out
    assert "use the integer id" in subs.briefs["P2"] and "- app/models.py" in subs.briefs["P2"]
    assert done_pieces(git_repo, ITEM, BLOCK) == ("P2", "P3")
    # Run again: what is done is not handed out twice.
    assert cli._piece(_args("run", git_repo, tier=["P5=cheap"]), start=Subagents(
        tmp_path / "again", {"P4": {"write": {"app/cache.py": "c\n"}},
                             "P5": {"write": {"docs/thing.md": "d\n"}}}).bind(git_repo)) == 0
    assert done_pieces(git_repo, ITEM, BLOCK) == ("P2", "P3", "P4", "P5")
    assert cli._piece(_args("run", git_repo), start=subs) == 0
    assert "no piece is waiting for a subagent" in capsys.readouterr().out


def test_the_command_refuses_what_it_cannot_read(git_repo, tmp_path, capsys, monkeypatch):
    assert cli._piece(_args("run", git_repo)) == 2
    assert "no block was handed" in capsys.readouterr().err
    pieces.write(git_repo, ITEM, BLOCK, [("cheap", "fake", "small", "")])
    assert cli._piece(_args("run", git_repo, tier=["P2=medium"])) == 2
    assert cli._piece(_args("run", git_repo, note=["P9=x"])) == 2
    assert "has no piece P9" in capsys.readouterr().err
    assert cli._piece(_args("plan", git_repo)) == 0
    assert "wave 1 (at the same time):" in capsys.readouterr().out
    # A branch that cannot be read is not a branch with nothing done.
    monkeypatch.setattr(block_mod, "done_pieces", lambda *a, **k: None)
    assert cli._piece(_args("run", git_repo), start=Subagents(tmp_path, {})) == 2
    assert "could not be read for finished pieces" in capsys.readouterr().err
    assert cli._piece(_args("plan", git_repo)) == 0
    assert "none is counted done" in capsys.readouterr().out


def test_the_command_is_on_the_parser():
    args = cli.build_parser().parse_args(
        ["piece", "run", "P2", "--tier", "P2=frontier", "--note", "P2=x", "--widen", "P2=a.py"])
    assert (args.command, args.act, args.pieces) == ("piece", "run", ["P2"])
    assert args.tier == ["P2=frontier"] and args.widen == ["P2=a.py"]


# ---- a real vendor launch ------------------------------------------------------------------

#: A vendor CLI stand-in: it writes down how it was started. No `getpgid` on Windows.
FAKE_VENDOR = r"""
import json, os, sys
argv = sys.argv[1:]
with open(argv[argv.index("--mcp-config") + 1], encoding="utf-8") as seat:
    said = {"argv": argv, "stdin": sys.stdin.read(), "seat": json.load(seat),
            "cwd": os.getcwd(), "pgid": os.getpgid(0) if hasattr(os, "getpgid") else None}
with open(os.environ["FAKE_VENDOR_SEEN"], "w", encoding="utf-8") as out:
    json.dump(said, out)
"""


def _fake_vendor(path: Path) -> Path:
    """A vendor binary the launch executes BY PATH, with its arguments. Returns the path to
    invoke, which on Windows is not `path`.

    A `#!` file is not a program on Windows (WinError 193), so there it is a `.cmd` that
    runs this interpreter, as `conftest.make_stub_binary` and `test_qwen_model_check` do.
    Unlike those it forwards its arguments: the launch's are flags, paths and one fixed
    sentence, with nothing `cmd` reads as its own. On POSIX it is a shell line and not
    `#!<python>`, so the interpreter's path may be any length and hold a space.
    """
    script = path.with_suffix(".py")
    script.write_text(FAKE_VENDOR, encoding="utf-8")
    if os.name == "nt":
        target = path.with_suffix(".cmd")
        target.write_text(f'@echo off\r\n"{sys.executable}" "{script}" %*\r\n',
                          encoding="utf-8")
        return target
    path.write_text(f'#!/bin/sh\nexec "{sys.executable}" "{script}" "$@"\n', encoding="utf-8")
    path.chmod(0o755)
    return path


def test_a_subagent_starts_with_no_seat_and_in_the_parents_process_group(
        git_repo, tmp_path, monkeypatch):
    from gbfleet import adapters

    seen = tmp_path / "seen.json"
    monkeypatch.setenv("FAKE_VENDOR_SEEN", str(seen))
    binary = _fake_vendor(tmp_path / "claude")
    monkeypatch.setattr(adapters, "resolve", lambda name, **kw: adapters.Resolved(
        adapter=adapters.ADAPTERS[name], binary=binary, version="9.9"))
    start = pieces.adapter_start(git_repo, "gb/x")
    logs = tmp_path / "P2"
    logs.mkdir()
    (logs / "instruction.md").write_text("build P2\n", encoding="utf-8")
    process = start(Lane("cheap", "claude", "haiku"), logs / "instruction.md", logs)
    assert process.wait(timeout=60) == 0, (logs / "stderr.log").read_text()
    said = json.loads(seen.read_text(encoding="utf-8"))
    assert said["stdin"] == "build P2\n"
    assert said["argv"][said["argv"].index("--model") + 1] == "haiku"
    assert said["seat"] == {"mcpServers": {}}, "no ledger, so nothing to register on"
    assert os.path.samefile(said["cwd"], git_repo)
    if hasattr(os, "getpgid"):
        assert said["pgid"] == os.getpgid(0), "whatever stops the parent's group stops it"
    with pytest.raises(pieces.PiecesError, match="cannot run on 'gbagent'"):
        start(Lane("cheap", "gbagent", "q"), logs / "instruction.md", logs)
