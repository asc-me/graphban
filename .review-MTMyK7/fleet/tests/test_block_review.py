"""GRPH-2839 (GRPH-P141, "Review and merge"): a block opens one PR when every piece is done,
its reviewer is told which commits delivered each piece, and a bounce reopens only the pieces
it names.

Sabotage, each run against this file:
- `supervisor._propose_on_push`: drop the `block_unfinished` skip -> the push test fails.
- `supervisor.propose_branch`: drop the `unfinished` refusal -> the reap test fails.
- `supervisor._publish_in_review`: drop the `_held_for_block` call -> the review test fails.
- `supervisor.start_one`: drop the `reopen` call -> the rework test fails.
- `supervisor._exit_to_review`: drop the `block_unfinished` skip -> the exit test fails.
- `until._loop`: drop `_return_unfinished_blocks` -> the drain test fails.
- `until_delegate._block_ready`: return the block without `with_bounce` -> its test fails.
"""
from __future__ import annotations

import json
import subprocess
from dataclasses import replace
from pathlib import Path

import pytest

from gbfleet import block as block_mod, mcp, observe, piece_report
from gbfleet import pieces as pieces_mod, propose as propose_mod, supervisor as sup
from gbfleet.block import block_of, bounced_pieces, done_pieces, reopen, with_bounce
from gbfleet.client import ToolFailed
from gbfleet.seat import (BATCH_INSTRUCTION, BLOCK_REVIEW, BOUND_INSTRUCTION,
                          BOUND_ONLY_INSTRUCTION, INSTRUCTION, REVIEW_ONLY_INSTRUCTION, Seat)
from gbfleet.supervisor import Limits, Wave, _start
from gbfleet.until import run
from gbfleet.until_delegate import _block_ready
from gbfleet.until_review import _return_unfinished_blocks

from tests.test_propose_on_push import ITEM, PLANNER, PR_URL, _propose_ok, pushed  # noqa: F401
from tests.test_supervisor import KEY, _factory
from tests.test_supervisor import _server as _roster_server
from tests.test_until import _clients


def _pieces(*ids):
    return [{"id": i, "job": f"build {i}", "owner": "parent", "touchpoints": [f"{i}.py"]}
            for i in ids]


def _text(*ids) -> str:
    return f"Build.\n\n```block\n{json.dumps({'pieces': _pieces(*ids)})}\n```\n"


HANDED = [{**p, "owner": "subagent", "check": {"kind": "test", "path": "t.py"}}
          for p in _pieces("P1", "P2")]
DESCRIBED = {"description": _text("P1", "P2", "P3")}
BLOCK = block_of(DESCRIBED)


def _git(cwd, *args) -> str:
    return subprocess.run(
        ["git", "-c", "user.name=t", "-c", "user.email=t@t", *args], cwd=cwd, check=True,
        capture_output=True, text=True).stdout.strip()


def _finish(cwd, *ids, item=ITEM) -> str:
    for pid in ids:
        _git(cwd, "commit", "--allow-empty", "-qm",
             f"{item}: {pid}\n\nBlock-Piece: {item}/{pid}")
    return _git(cwd, "rev-parse", "HEAD")


def _bounced(reason: str, attempts=("bounced",)) -> dict:
    return {**DESCRIBED, "bounce_reason": reason,
            "brief": {"attempts": [{"outcome": o} for o in attempts]}}


# ---- what a bounce names -----------------------------------------------------------------

@pytest.mark.parametrize("reason, want", [
    ("Pieces: P2\nthe test cannot fail", ("P2",)),
    ("It breaks.\npieces: P3, P1.\nmore", ("P1", "P3")),
    ("needs_tier=frontier: Pieces: P2", ("P2",)),
    ("P2 is wrong", ()),
    ("gbfleet CI red: suite_green failed", ()),
    ("Pieces: P22", ()),
])
def test_a_bounce_names_its_pieces_on_a_line_of_its_own(reason, want):
    assert bounced_pieces(reason, BLOCK) == want


def test_the_delegated_block_and_the_hand_spawned_one_carry_the_bounce():
    details = {**_bounced("Pieces: P2"), "touchpoints": ["P1.py", "P2.py", "P3.py"]}

    class _Client:
        def call(self, tool, **kw):
            assert tool == "get_item_details"
            return details

    class _Fleet:
        client = _Client()

    assert _block_ready(None, ITEM, details).bounced == ("P2",)
    assert mcp._block_for(_Fleet(), ITEM).bounced == ("P2",)
    assert with_bounce(BLOCK, DESCRIBED) == BLOCK


# ---- the reopen record -------------------------------------------------------------------

def test_only_the_named_piece_is_reopened_and_only_once_per_bounce(git_repo):
    _finish(git_repo, "P1", "P2", "P3")
    first = with_bounce(BLOCK, _bounced("Pieces: P2"))
    assert reopen(git_repo, ITEM, first) == ""
    assert done_pieces(git_repo, ITEM, BLOCK) == ("P1", "P3")
    reworked = _finish(git_repo, "P2")
    assert done_pieces(git_repo, ITEM, BLOCK) == ("P1", "P2", "P3")
    # The next parent on the SAME bounce does not send the reworked piece back again.
    assert reopen(git_repo, ITEM, first) == ""
    assert _git(git_repo, "rev-parse", "HEAD") == reworked
    # The same words in a second bounce are a second bounce.
    assert reopen(git_repo, ITEM, with_bounce(
        BLOCK, _bounced("Pieces: P2", ("bounced", "bounced")))) == ""
    assert done_pieces(git_repo, ITEM, BLOCK) == ("P1", "P3")


def test_a_reopened_piece_may_go_to_a_subagent_again_and_a_finished_one_may_not(git_repo):
    """`gbfleet piece run` reads the same record, so it needs no word from the bounce."""
    text = f"```block\n{json.dumps({'pieces': HANDED})}\n```\n"
    block = block_of({"description": text})
    _finish(git_repo, "P1", "P2")
    reopen(git_repo, ITEM, with_bounce(block, _bounced("Pieces: P2")))
    handout = pieces_mod.Handout(item=ITEM, block=block, lanes=())
    done = done_pieces(git_repo, ITEM, block)
    assert [p.id for p in pieces_mod.select(handout, done, [])[0]] == ["P2"]
    wanted, [refused] = pieces_mod.select(handout, done, ["P1"])
    assert wanted == [] and refused.piece == "P1"


def test_a_bounce_on_a_fresh_branch_does_not_say_to_rework_only_its_pieces():
    """A "start over" bounce is cut from the trunk, where no piece is finished."""
    block = with_bounce(BLOCK, _bounced("Pieces: P2\nstart over"))
    assert "Rework only those" not in block_mod.clause(block, ITEM, ())
    assert "every piece below is yours to finish" in block_mod.clause(block, ITEM, ())
    assert "Rework only those" in block_mod.clause(block, ITEM, ("P1", "P3"))


def test_a_reopen_takes_nothing_the_index_holds_and_a_bounce_naming_none_reopens_none(git_repo):
    _finish(git_repo, "P1", "P2", "P3")
    (git_repo / "staged.py").write_text("x\n")
    _git(git_repo, "add", "staged.py")
    head = _git(git_repo, "rev-parse", "HEAD")
    assert reopen(git_repo, ITEM, with_bounce(BLOCK, _bounced("gbfleet CI red: x"))) == ""
    assert _git(git_repo, "rev-parse", "HEAD") == head
    assert reopen(git_repo, ITEM, with_bounce(BLOCK, _bounced("Pieces: P1"))) == ""
    assert _git(git_repo, "show", "--format=", "--name-only", "HEAD") == ""
    assert "staged.py" in _git(git_repo, "diff", "--cached", "--name-only")


def test_a_branch_with_a_reopen_can_still_be_replayed(git_repo):
    """The reopen commit is empty, and `cherry-pick` stops on an empty commit by default."""
    base = _git(git_repo, "rev-parse", "HEAD")
    _finish(git_repo, "P1", "P2", "P3")
    reopen(git_repo, ITEM, with_bounce(BLOCK, _bounced("Pieces: P2")))
    shas = _git(git_repo, "rev-list", "--reverse", f"{base}..HEAD").split()
    other = _git(git_repo, "commit-tree", f"{base}^{{tree}}", "-p", base, "-m", "trunk moved")
    sha, why = propose_mod.replay_onto(git_repo, other, shas, item=ITEM)
    assert why == "" and done_pieces(git_repo, ITEM, BLOCK, sha) == ("P1", "P3")


@pytest.mark.parametrize("writable", [True, False])
def test_the_next_parent_is_told_to_rework_only_the_named_piece(
        git_repo, tmp_path, scripts, state, monkeypatch, writable):
    events: list = []
    monkeypatch.setattr(observe, "emit", lambda kind, **f: events.append(kind))
    if not writable:
        monkeypatch.setattr(block_mod, "reopen", lambda *a: "disk full")
    _git(git_repo, "switch", "-qc", "gb/w-1")
    _finish(git_repo, "P1", "P2", "P3")
    _git(git_repo, "switch", "-q", "main")
    texts: list[str] = []
    inner = _factory(scripts, "works_then_exits")

    def factory(seat, tree, instruction_file, debug_file=None):
        texts.append(Path(instruction_file).read_text())
        return inner(seat, tree, instruction_file, debug_file)

    children: list = []
    workspace = tmp_path / "ws"
    _start(Wave(), [Seat(code="C-1", server_url="http://gb.invalid", api_key=KEY, item=ITEM,
                         block=with_bounce(BLOCK, _bounced("Pieces: P2\nwrong")))],
           factory, git_repo, workspace, "w", _roster_server(workspace), Limits(max_workers=1),
           items={ITEM: {"status": "next", "claimed_by": "", "branch": "gb/w-1",
                         "bounce_reason": "Pieces: P2\nwrong"}},
           into=children, base="main")
    children[-1].process.wait(timeout=60)
    assert children[-1].branch == "gb/w-1"
    [text] = texts
    assert "P1 (DONE" in text and "P2 (to do" in text and "P3 (DONE" in text
    assert "sent back P2. Rework only those" in text
    assert ("block_reopen_failed" in events) is not writable
    if writable:
        assert done_pieces(git_repo, ITEM, BLOCK, "gb/w-1") == ("P1", "P3")


# ---- one PR, when every piece is done ----------------------------------------------------

@pytest.fixture
def ledger(monkeypatch):
    """A planner client that reads ITEM as a block, and the observations posted for it."""
    posted: list[dict] = []
    bounced: list[dict] = []

    class _Client:
        allowed = PLANNER
        status = "in_progress"
        details = DESCRIBED

        def call(self, tool, **kw):
            if tool == "search_items":
                rows = [{"id": ITEM, "status": self.status}]
                return {"results": rows if kw.get("status") in (None, self.status) else []}
            if tool == "get_item_details":
                return {"id": ITEM, "status": self.status, "touchpoints": ["feature.py"],
                        **self.details}
            if tool == "bounce":
                bounced.append(kw)
            return {}

        def post_observation(self, **kw):
            posted.append(kw)
            return {}

        def post_attempt(self, **kw):
            return {}

    client = _Client()
    client.posted, client.bounced = posted, bounced
    return client


def _bodies(monkeypatch) -> list[str]:
    bodies: list[str] = []

    def fake(repo, branch, base, *, title, body, head="", items=(), tasks=()):
        bodies.append(body)
        return propose_mod.Proposed(branch=branch, url=PR_URL, ok=True)

    monkeypatch.setattr(propose_mod, "propose", fake)
    monkeypatch.setattr(propose_mod, "find", lambda: "/usr/bin/gh")
    return bodies


def test_a_push_opens_the_blocks_pr_only_when_every_piece_is_done(pushed, monkeypatch, ledger):  # noqa: F811
    child, _bare, _head, tree = pushed
    bodies = _bodies(monkeypatch)
    monkeypatch.setattr(sup, "PUSH_PROPOSE_RECHECK_SECONDS", 0)
    wave = Wave()
    _finish(tree.path, "P1", "P2")
    _git(tree.path, "push", "-q", "origin", tree.branch)
    sup._propose_on_push(wave, [child], ledger)
    assert bodies == [] and not wave.failures
    last = _finish(tree.path, "P3")
    _git(tree.path, "push", "-q", "origin", tree.branch)
    sup._propose_on_push(wave, [child], ledger)
    sup._propose_on_push(wave, [child], ledger)
    assert len(bodies) == 1, wave.failures
    assert f"P3 (build P3): {last[:12]}" in bodies[0]
    [note] = [p for p in ledger.posted if p["kind"] == "block_pieces"]
    assert f"P3 (build P3): {last[:12]}" in note["reason"]


def test_a_plain_item_is_proposed_at_its_first_push(pushed, monkeypatch, ledger):  # noqa: F811
    child, *_ = pushed
    bodies = _bodies(monkeypatch)
    ledger.details = {}
    sup._propose_on_push(Wave(), [child], ledger)
    assert len(bodies) == 1 and "Block pieces" not in bodies[0]
    assert not [p for p in ledger.posted if p["kind"].startswith("block")]


@pytest.mark.parametrize("status, held", [("in_progress", 0), ("review", 1)])
def test_a_reaped_unfinished_block_is_not_proposed(pushed, monkeypatch, ledger, status, held):  # noqa: F811
    child, _bare, _head, tree = pushed
    opened = _propose_ok(monkeypatch)
    ledger.status = status
    _finish(tree.path, "P1")
    wave = Wave()
    sup.propose_branch(wave, tree.repo, tree.branch, [ITEM], client=ledger)
    assert opened == []
    assert "P2, P3 are not finished" in wave.unproposed[tree.branch]
    assert len([p for p in ledger.posted if p["kind"] == "block_held"]) == held
    assert [p for p in ledger.posted if p["kind"] == "withheld"]


def test_a_block_whose_record_cannot_be_read_is_not_proposed(pushed, monkeypatch, ledger):  # noqa: F811
    _child, _bare, _head, tree = pushed
    opened = _propose_ok(monkeypatch)
    ledger.details = {"description": "```block\nnot json\n```\n"}
    wave = Wave()
    sup.propose_branch(wave, tree.repo, tree.branch, [ITEM], client=ledger)
    assert opened == [] and "cannot be read" in wave.unproposed[tree.branch]


def test_a_block_moved_to_review_too_early_is_sent_back_and_not_published(
        pushed, ledger):  # noqa: F811
    child, _bare, _head, tree = pushed
    ledger.status = "review"
    _finish(tree.path, "P1", "P2")
    wave = Wave()
    sup._publish_in_review(wave, [child], ledger)
    sup._publish_in_review(wave, [child], ledger)
    [hold] = [p for p in ledger.posted if p["kind"] == "block_held"]
    assert "P3 is not finished" in hold["reason"]
    assert tree.branch not in wave.published_in_review
    _finish(tree.path, "P3")
    sup._publish_in_review(wave, [child], ledger)
    assert tree.branch in wave.published_in_review
    assert [p["kind"] for p in ledger.posted if p["kind"].startswith("block")] == [
        "block_held", "block_pieces"]


@pytest.mark.parametrize("last, moved", [((), set()), (("P2",), {ITEM})])
def test_a_half_reworked_block_with_green_ci_is_not_moved_to_review_at_exit(
        pushed, monkeypatch, ledger, last, moved):  # noqa: F811
    child, _bare, _head, tree = pushed
    child.agent_id = "GRPH-A1"
    ledger.details = {**DESCRIBED, "claimed_by": "GRPH-A1"}
    monkeypatch.setattr(propose_mod, "ci_rollup",
                        lambda repo, branch: ("green", sup._branch_head(repo, branch), ""))
    _finish(tree.path, "P1", "P2", "P3")
    reopen(tree.path, ITEM, with_bounce(BLOCK, _bounced("Pieces: P2")))
    _finish(tree.path, *last)
    assert sup._exit_to_review(Wave(), child, tree, ledger) == moved


def test_a_block_whose_parent_kept_a_piece_still_moves_to_review(
        pushed, monkeypatch, ledger):  # noqa: F811
    """GRPH-3091: the event is a report, not a gate."""
    child, _bare, _head, tree = pushed
    child.agent_id = "GRPH-A1"
    ledger.details = {**DESCRIBED, "claimed_by": "GRPH-A1"}
    monkeypatch.setattr(propose_mod, "ci_rollup",
                        lambda repo, branch: ("green", sup._branch_head(repo, branch), ""))
    meant = replace(BLOCK, pieces=tuple(replace(p, owner="subagent", check="test t.py")
                                        for p in BLOCK.pieces))
    pieces_mod.write(tree.path, ITEM, meant, (("cheap", "fake", "small", ""),))
    _finish(tree.path, "P1", "P2", "P3")
    kept: list = []
    wave = Wave()
    with observe.listening(lambda event, f: kept.append(f.get("piece"))
                           if event == "block_piece_kept" else None):
        piece_report.final(wave, child, None)
    assert kept == ["P1", "P2", "P3"] and wave.failures == []
    assert sup._exit_to_review(wave, child, tree, ledger) == {ITEM}


# ---- the drain's own look at a review row ------------------------------------------------

def test_the_drain_sends_back_an_unfinished_block_and_staffs_the_rest(git_repo, ledger):
    _git(git_repo, "switch", "-qc", "gb/half")
    _finish(git_repo, "P1")
    _git(git_repo, "switch", "-qc", "gb/whole")
    _finish(git_repo, "P2", "P3")
    rows = [{"id": ITEM, "branch": "gb/half", **DESCRIBED},
            {"id": ITEM, "branch": "gb/whole", **DESCRIBED},
            {"id": "GRPH-1", "branch": "gb/half", "description": "plain"},
            {"id": ITEM, "branch": "", **DESCRIBED},
            {"id": ITEM, "branch": "gb/nowhere", **DESCRIBED}]
    waits: list[str] = []
    assert _return_unfinished_blocks(ledger, rows, git_repo, waits) == rows[1:]
    [back] = ledger.bounced
    assert (back["id"], back["failure_class"]) == (ITEM, "delivery") and waits == []
    assert "P2, P3 are not finished" in back["reason"]


def test_a_refused_send_back_is_a_named_wait_and_never_a_reviewer(git_repo, ledger, monkeypatch):
    def refuse(tool, **kw):
        raise ToolFailed(tool, "conflict", "no")

    monkeypatch.setattr(ledger, "call", refuse)
    waits: list[str] = []
    rows = [{"id": ITEM, "branch": "main", **DESCRIBED}]
    assert _return_unfinished_blocks(ledger, rows, git_repo, waits) == []
    assert _return_unfinished_blocks(ledger, rows, git_repo, waits) == []
    assert len(waits) == 1 and ITEM in waits[0]


def test_the_drain_staffs_no_reviewer_for_an_unfinished_block(
        git_repo, tmp_path, scripts, state, monkeypatch):
    _git(git_repo, "switch", "-qc", "gb/half")
    _finish(git_repo, "P1", item="GRPH-9")
    _git(git_repo, "switch", "-q", "main")
    workspace = tmp_path / "ws"
    planner, supervisor = _clients(workspace, review=[
        {"id": "GRPH-9", "status": "review", "branch": "gb/half", **DESCRIBED}])
    said: list = []
    real = planner.call
    monkeypatch.setattr(planner, "call", lambda tool, **kw: (
        said.append(kw) or {} if tool == "bounce" else real(tool, **kw)))
    result = run(git_repo, _factory(scripts, "works_then_exits"), planner, supervisor,
                 api_key=KEY, server="http://gb.invalid", adapter="fake", state=state,
                 workspace=workspace, poll=0, sleep=lambda _: None, empty_ticks=1)
    assert result.spawned == 0, result.detail
    assert said and said[0]["id"] == "GRPH-9" and "P2, P3 are not" in said[0]["reason"]


def test_every_seat_that_reviews_is_told_how_to_review_a_block():
    for text in (INSTRUCTION, BOUND_INSTRUCTION, REVIEW_ONLY_INSTRUCTION, BATCH_INSTRUCTION):
        assert BLOCK_REVIEW in text
    assert BLOCK_REVIEW not in BOUND_ONLY_INSTRUCTION
