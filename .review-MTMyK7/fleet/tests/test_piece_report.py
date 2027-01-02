"""GRPH-2840 (GRPH-P141, "Ledger and telemetry"): the drain logs which pieces of a block are
done, running or waiting, and posts each attempt with its tier, model, tokens and ending.

GRPH-3091: a piece meant for a subagent that the parent built with no run is one event.

Sabotage of that part, each run against this file:
- `piece_report.final`: drop the `_tell_kept` call -> the kept tests fail.
- `piece_report._tell_kept`: drop `pid in ran` -> the subagent-ran test fails; drop the
  `handout.done` test -> the resume test fails; drop `pid not in done` -> the first fails.
- `block.offered`: drop the lane test, or the `subagents` test -> the not-offered test fails.

The attempts are made by the real `pieces.run`, with stand-in subagents in a real repository.
"""
from __future__ import annotations

import json
import types
from dataclasses import replace

import pytest

from gbfleet import adapters, block, observe, piece_report, pieces, supervisor
from gbfleet.client import ObservationRefused
from gbfleet.pieces import Lane

from tests.test_block_subagents import BLOCK, ITEM, Subagents, _git, _handout, _run

LANES = (Lane("cheap", "claude", "haiku"), Lane("frontier", "claude", "opus"))
P2 = {"P2": {"write": {"app/api.py": "a\n"}}}


class Ledger:
    def __init__(self, fails=None):
        self.posts, self.fails = [], fails

    def post_observation(self, **payload):
        self.posts.append(json.loads(json.dumps(payload)))
        if self.fails:
            raise self.fails
        return {"recorded": True}


def _child(repo, running=True):
    pieces.write(repo, ITEM, BLOCK)
    return types.SimpleNamespace(worktree=repo, branch="gb/x", running=running)


def _wave():
    return types.SimpleNamespace(failures=[], partition=None)


def _commit(repo, piece, name="own.txt", text="x"):
    (repo / name).write_text(text)
    _git(repo, "add", "-A")
    _git(repo, "commit", "-qm", f"build it\n\nBlock-Piece: {ITEM}/{piece}")
    return _git(repo, "rev-parse", "HEAD").strip()


@pytest.fixture()
def logged():
    events = []
    with observe.listening(lambda event, fields: events.append((event, fields))):
        yield lambda: [f["detail"] for e, f in events if e == "block_pieces"]


def test_a_finished_and_a_returned_attempt_carry_what_the_ledger_records(
        git_repo, tmp_path, monkeypatch):
    monkeypatch.setattr(adapters, "result_facts",
                        lambda adapter, said: {"tokens_in": 70, "tokens_out": 7})
    got = _run(git_repo, Subagents(tmp_path / "s", {
        **P2, "P5": {"report": "stopped: app/x.py", "write": {"docs/thing.md": "d\n"}}}),
        ["P2", "P5"], handout=_handout(LANES))
    found = {a["piece"]: a for a in piece_report.attempts(git_repo, ITEM)}
    assert {k: found["P2"][k] for k in ("by", "state", "tier", "adapter", "vendor", "model",
                                        "tokens_in", "tokens_out", "commit", "attributed")} == {
        "by": "subagent", "state": "done", "tier": "cheap", "adapter": "claude",
        "vendor": "anthropic", "model": "haiku", "tokens_in": 70, "tokens_out": 7,
        "commit": got["P2"].commit, "attributed": True}
    assert (found["P5"]["state"], found["P5"]["tier"], found["P5"]["reason"]) == (
        "returned", "frontier", "stopped: app/x.py")
    assert len(piece_report.attempts(git_repo, ITEM)) == 2, "its commit is not a second attempt"
    assert piece_report.attempts(git_repo, "GRPH-8") == [], "a reused slot's other item"


def test_an_attempt_that_printed_no_usage_reports_no_tokens(git_repo, tmp_path):
    _run(git_repo, Subagents(tmp_path / "s", P2), ["P2"], handout=_handout(LANES))
    [one] = piece_report.attempts(git_repo, ITEM)
    assert "tokens_in" not in one and "tokens_out" not in one


@pytest.mark.parametrize("ids, attributed", [(["P2"], True), (["P2", "P3"], False)])
def test_a_stray_file_is_held_against_a_model_only_when_it_ran_alone(
        git_repo, tmp_path, ids, attributed):
    specs = {i: {"hang": True} for i in ids}
    specs["P2"]["write"] = {"stray.txt": "s\n"}
    if len(ids) > 1:
        # P3 has to be running when the stray file appears.
        specs["P2"] = {"write": {}, "after": ["P3.started"], "hang": True}
        specs["P3"] = {"write": {"stray.txt": "s\n"}, "after": [], "hang": True}
    _run(git_repo, Subagents(tmp_path / "s", specs), ids, handout=_handout(LANES))
    assert {a["attributed"] for a in piece_report.attempts(git_repo, ITEM)} == {attributed}


def test_the_parents_own_commit_and_one_from_another_checkout_are_told_apart(git_repo, tmp_path):
    mine = _commit(git_repo, "P1")
    got = _run(git_repo, Subagents(tmp_path / "s", P2), ["P2"], handout=_handout(LANES))
    (pieces.state_dir(git_repo) / pieces.JOURNAL).unlink()
    found = {a["piece"]: a for a in piece_report.attempts(git_repo, ITEM)}
    assert found["P1"] == {"id": mine, "piece": "P1", "by": "parent", "state": "done",
                           "commit": mine}
    assert (found["P2"]["by"], found["P2"]["tier"], found["P2"]["adapter"], found["P2"]["model"],
            found["P2"]["commit"]) == ("subagent", "cheap", "claude", "haiku", got["P2"].commit)


def test_the_drain_logs_and_posts_a_change_once(git_repo, logged):
    ledger, wave, child = Ledger(), _wave(), _child(git_repo)
    piece_report.keep(wave, [child], ledger, now=0.0)
    assert logged() == [f"{ITEM}: pieces 0 done, 0 running, 5 waiting (P1, P2, P3, P4, P5)"]
    assert ledger.posts == [], "nothing was attempted"
    pieces._started(pieces.state_dir(git_repo), ITEM, BLOCK.pieces[2], "cheap", LANES[0])
    _commit(git_repo, "P1")
    piece_report.keep(wave, [child], ledger, now=1.0)
    assert len(logged()) == 1, "not due yet"
    for at in (100.0, 200.0):
        piece_report.keep(wave, [child], ledger, now=at)
    assert logged()[1:] == [f"{ITEM}: pieces 1 done (P1), 1 running (P3), 3 waiting (P2, P4, P5)"]
    [post] = ledger.posts
    assert (post["kind"], post["item_id"]) == ("pieces", ITEM)
    assert {(a["piece"], a["state"]) for a in post["pieces"]} == {("P1", "done"), ("P3", "running")}


def test_a_subagent_still_running_when_its_parent_is_gone_ended_with_it(git_repo, logged):
    ledger, wave, child = Ledger(), _wave(), _child(git_repo, running=False)
    pieces._started(pieces.state_dir(git_repo), ITEM, BLOCK.pieces[1], "cheap", LANES[0])
    piece_report.keep(wave, [child], ledger, now=0.0)
    assert ledger.posts == [], "an exited child is the last look's"
    piece_report.final(wave, child, ledger)
    [one] = ledger.posts[0]["pieces"]
    assert (one["state"], one["attributed"], one["reason"]) == (
        "returned", False, "its block parent stopped")
    assert logged()[-1].startswith(f"{ITEM}: pieces 0 done, 0 running")


@pytest.mark.parametrize("status, posts", [(422, 1), (503, 2), (None, 2)])
def test_a_refusal_is_said_and_only_one_that_can_clear_is_tried_again(git_repo, status, posts):
    ledger = Ledger(ObservationRefused("no", status=status))
    wave, child = _wave(), _child(git_repo)
    _commit(git_repo, "P1")
    for at in (0.0, 100.0):
        piece_report.keep(wave, [child], ledger, now=at)
    assert len(ledger.posts) == len(wave.failures) == posts


def test_a_child_with_no_block_is_not_logged_or_posted(git_repo, logged):
    ledger, wave = Ledger(), _wave()
    child = types.SimpleNamespace(worktree=git_repo, branch="gb/x", running=True)
    piece_report.keep(wave, [child], ledger, now=0.0)
    piece_report.final(wave, child, ledger)
    assert logged() == [] and ledger.posts == [] and wave.failures == []


def test_the_watch_loop_and_both_reaps_look_at_the_pieces(monkeypatch):
    """The calls. `final` must come before the reap: the reap removes the worktree."""
    order = []
    monkeypatch.setattr(piece_report, "keep", lambda *a: order.append("keep"))
    monkeypatch.setattr(piece_report, "final", lambda *a: order.append("final"))

    class Stop(Exception):
        pass

    def reap(*_a, **_k):
        order.append("reap")
        raise RuntimeError("reap interrupted")

    monkeypatch.setattr(supervisor.wt_mod, "reap_held", reap)
    monkeypatch.setattr(supervisor, "_repo_of", lambda child: child.worktree)
    monkeypatch.setattr(supervisor, "_salvage_items", lambda child: ["GRPH-7"])
    monkeypatch.setattr(supervisor, "keep_leases", lambda *a: None)

    def roster(*_a):
        raise Stop

    monkeypatch.setattr(supervisor, "_roster", roster)

    def child():
        return types.SimpleNamespace(worktree="w", branch="b", base="", adapter="claude",
                                     running=False, reaped=False, marker="")

    wave = types.SimpleNamespace(failures=[], partition=None)
    with pytest.raises(Stop):
        supervisor.watch_tick(wave, [], None, None)
    supervisor._reap_exited(wave, [child()])
    supervisor._reap_all(wave, [child()])
    assert wave.failures == ["b: reap failed (reap interrupted)"] * 2
    assert order == ["keep", "final", "reap", "final", "reap"]


def test_a_journal_line_cut_short_loses_that_line_only(git_repo):
    state = pieces.state_dir(git_repo)
    pieces.write(git_repo, ITEM, BLOCK)
    pieces._started(state, ITEM, BLOCK.pieces[1], "cheap", LANES[0])
    with open(state / pieces.JOURNAL, "a", encoding="utf-8") as out:
        out.write('[1]\n{"item": "GRPH-7", "id"')
    assert [a["piece"] for a in pieces.journalled(git_repo, ITEM)] == ["P2"]


def test_a_piece_a_bounce_reopened_waits_until_it_is_built_again(git_repo, logged):
    """GRPH-2839 reopens a piece with a commit; its first build is still in the log."""
    child = _child(git_repo)
    _commit(git_repo, "P1")
    _commit(git_repo, "P2", text="y")
    piece_report.final(_wave(), child, None)
    assert block.reopen(git_repo, ITEM, replace(BLOCK, bounced=("P2",), bounce_key="k1")) == ""
    piece_report.final(_wave(), child, None)
    _commit(git_repo, "P2", text="z")
    piece_report.final(_wave(), child, None)
    first, reopened, again = logged()
    assert "2 done (P1, P2)" in first and "1 done (P1)" in reopened and again == first


# ---- a piece meant for a subagent that the parent built (GRPH-3091) ------------------------

@pytest.fixture()
def kept():
    events = []
    with observe.listening(lambda event, fields: events.append((event, fields))):
        yield lambda: [(f["piece"], f["reason"]) for e, f in events if e == "block_piece_kept"]


def _parent(repo, lanes=LANES, subagents=None):
    pieces.write(repo, ITEM, BLOCK, [(x.tier, x.adapter, x.model, x.effort) for x in lanes],
                 subagents)
    return types.SimpleNamespace(worktree=repo, branch="gb/x", running=False)


def test_a_piece_the_parent_built_with_no_run_is_one_event_with_its_reason(git_repo, kept):
    wave, child = _wave(), _parent(git_repo)
    _commit(git_repo, "P1")
    _commit(git_repo, f"P2\nBlock-Piece-Kept: {ITEM}/P2 needs P1's helper", text="y")
    _commit(git_repo, "P3", text="z")
    child.running = True
    piece_report.keep(wave, [child], None, now=0.0)
    assert kept() == [], "only the last look says it"
    piece_report.final(wave, child, None)
    # P1 is the parent's own, and P4 and P5 were never finished.
    assert kept() == [("P2", "needs P1's helper"), ("P3", None)] and wave.failures == []


def test_the_event_says_so_in_words(git_repo):
    said = []
    child = _parent(git_repo)
    _commit(git_repo, f"P2\nBlock-Piece-Kept: {ITEM}/P2: small")
    _commit(git_repo, "P3", text="y")
    with observe.listening(lambda e, f: said.append(f["detail"])
                           if e == "block_piece_kept" else None):
        piece_report.final(_wave(), child, None)
    assert said == [
        "GRPH-7: its parent built P2 with no subagent run; its reason: small",
        "GRPH-7: its parent built P3 with no subagent run; no reason was given"]


def test_a_piece_a_subagent_ran_is_no_event_even_when_the_parent_then_built_it(
        git_repo, tmp_path, kept):
    child = _parent(git_repo)
    got = _run(git_repo, Subagents(tmp_path / "s", {
        **P2, "P3": {"report": "stopped: app/x.py", "write": {"web/client.ts": "c\n"}}}),
        ["P2", "P3"], handout=_handout(LANES))
    assert (got["P2"].state, got["P3"].state) == ("done", "returned")
    _commit(git_repo, "P3")
    piece_report.final(_wave(), child, None)
    assert kept() == []


@pytest.mark.parametrize("lanes, subagents, want", [
    ((), None, []), (LANES, 0, []), (LANES[:1], None, ["P2"]), (LANES, 2, ["P2", "P5"])])
def test_a_piece_the_run_could_not_hand_out_is_no_event(git_repo, kept, lanes, subagents, want):
    child = _parent(git_repo, lanes, subagents)
    _commit(git_repo, "P2")
    _commit(git_repo, "P5", text="y")
    piece_report.final(_wave(), child, None)
    assert [p for p, _why in kept()] == want


def test_a_resumed_block_does_not_repeat_what_its_last_parent_kept(git_repo, kept):
    first = _parent(git_repo)
    _commit(git_repo, "P2")
    piece_report.final(_wave(), first, None)
    second = _parent(git_repo)
    _commit(git_repo, "P3", text="y")
    piece_report.final(_wave(), second, None)
    assert [p for p, _why in kept()] == ["P2", "P3"]


def test_a_branch_that_cannot_be_read_is_said_and_is_not_nothing_kept(
        git_repo, kept, monkeypatch):
    wave, child = _wave(), _parent(git_repo)
    _commit(git_repo, "P2")
    monkeypatch.setattr(block, "kept_reasons", lambda *a: None)
    piece_report.final(wave, child, None)
    assert kept() == [] and "could not be read" in wave.failures[0]
