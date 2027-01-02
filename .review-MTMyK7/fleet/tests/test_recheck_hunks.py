"""Re-review of the hunks a conflicted rebase changed (GRPH-2843, P143).

A sibling whose rebase conflicted is resolved by a child and comes back to review on a new
head. The drain records a `recheck` entry for that head: the hunks the resolution changed
(`{path, start_line, end_line}`) and the resolution diff, and posts the same list on the
branch's open PR. A signed-off item whose head is the signed-off commit replayed clean
merges on `suite_green` at the new head with no new review.

Acceptance:
- After a conflicted rebase of a signed-off item, the item returns to review with only the
  changed hunks marked for recheck.
- A clean rebase of a signed-off item merges after `suite_green` on the new head, without a
  new review.

Sabotage: make `_changed_ranges` ignore the conflict blocks -> the one-range test fails;
drop the `conflicted_from` reset on a sign-off -> the answered-conflict test fails; make
`resolution_hunks` return no hunks for an unread commit -> the unread test fails; remove
the `record_rechecks` call from `until._loop` -> the loop test fails; remove the
`replays_clean` branch from `propose._merge` -> the clean-rebase merge test fails; make
`replays_clean` return True -> the resolved-conflict and edited-head tests fail.
"""
from __future__ import annotations

from pathlib import Path

import pytest

from gbfleet import propose as propose_mod
from gbfleet import until_review as ur

from tests.test_sibling_rebase import (
    BASE, _Planner, _edit, _loop_box, _merge_to_main, _merged, _row, _setup, _sibling, git,
)

PR = "https://github.com/o/r/pull/41"
SIGN_OFF = "fleet.sign_off"


@pytest.fixture()
def gh(monkeypatch):
    """`gh` answered by a recorded forge; `git` stays the real one (`_only_gh`)."""
    def _wire(fake):
        monkeypatch.setattr(propose_mod, "find", lambda: "/usr/bin/gh")
        monkeypatch.setattr(propose_mod.subprocess, "run", fake)
        return fake
    return _wire


def _resolve(repo: Path, branch: str, name: str, text: str) -> str:
    """The child's resolution: the branch's own change replayed onto the new trunk, with
    `name` written as the child resolved it. Pushed over the old head."""
    git(repo, "fetch", "-q", "origin")
    old = git(repo, "rev-parse", f"origin/{branch}")
    git(repo, "checkout", "-q", "-B", "resolve", "origin/main")
    (repo / name).write_text(text)
    git(repo, "add", name)
    git(repo, "commit", "-q", "-m", f"{branch} work, rebased")
    head = git(repo, "rev-parse", "HEAD")
    git(repo, "push", "-q", "--force", "origin", f"{head}:refs/heads/{branch}")
    git(repo, "checkout", "-q", "main")
    git(repo, "branch", "-q", "-D", "resolve")
    git(repo, "fetch", "-q", "origin")
    assert old != head
    return head


def _conflicted(tmp_path, *, sibling=None, merged=None, resolved=None):
    """A sibling whose rebase conflicted on line 5 and that a child resolved.

    Returns `(repo, old, head, handoff note)`: the pre-rebase head, the resolved head, and
    the note the drain wrote when it handed the conflict to a child.
    """
    _, repo = _setup(tmp_path)
    old = _sibling(repo, "gb/sib", "shared.txt",
                   _edit(sibling or {5: "sibling side\n", 18: "sibling far\n"}))
    sha = _merge_to_main(repo, "shared.txt", _edit(merged or {5: "merged side\n"}))
    planner = _Planner()
    (got,) = ur.rebase_siblings(planner, repo, BASE, _merged(sha), rows=[_row()])
    assert got.outcome == ur.REBASE_CONFLICT
    note = planner.updates()[0]["evidence"][0]
    head = _resolve(repo, "gb/sib", "shared.txt",
                    _edit(resolved or {5: "both sides\n", 18: "sibling far\n"}))
    return repo, old, head, note


def _head_note(head: str) -> dict:
    return {"kind": "note", "detail": f"gbfleet: build outcome: committed; gbfleet: head is {head}"}


def _signed(commit: str) -> dict:
    return {"kind": "attestation", "adapter": SIGN_OFF, "commit": commit,
            "predicates": [{"name": "independent_review", "passed": True}]}


class _Comments:
    def __init__(self, ok=True):
        self.ok, self.posted = ok, []

    def __call__(self, repo, selector, body):
        self.posted.append((selector, body))
        return (True, "") if self.ok else (False, "HTTP 502")


def _rechecks(planner) -> list[dict]:
    return [e for u in planner.updates() for e in u["evidence"]
            if e.get("kind") == ur.RECHECK_KIND]


# ---- which hunks the resolution changed -------------------------------------------------------

def test_the_resolved_conflict_is_one_hunk_and_a_clean_replay_is_none(tmp_path):
    """Line 5 conflicted and the child wrote it. Line 18 is the sibling's own change and
    replays on its own: it is not in the list, and neither is the merged item's line."""
    repo, old, head, _ = _conflicted(tmp_path)

    hunks, diff, why = ur.resolution_hunks(repo, old, head, BASE)

    assert why == ""
    assert hunks == [{"path": "shared.txt", "start_line": 5, "end_line": 5}]
    # The resolution diff is from the pre-rebase head to the resolved one, and only this hunk.
    assert "-sibling side" in diff and "+both sides" in diff
    assert "sibling far" not in diff.replace(" sibling far", "")


def test_a_resolution_that_keeps_lines_of_both_sides_is_still_one_range(tmp_path):
    """Kept lines split the diff into several small hunks. The reviewer reads the block
    whole, so the block is one range on the new head."""
    repo, old, head, _ = _conflicted(
        tmp_path,
        sibling={5: "sibling a\nsibling b\nsibling c\n"},
        merged={5: "merged a\nmerged b\nmerged c\n"},
        resolved={5: "sibling a\nmerged a\nsibling b\nmerged b\nsibling c\nmerged c\n"})

    hunks, _, why = ur.resolution_hunks(repo, old, head, BASE)

    assert why == ""
    assert hunks == [{"path": "shared.txt", "start_line": 5, "end_line": 10}]


def test_two_appends_at_one_place_list_the_branch_lines_and_not_the_trunk_lines(tmp_path):
    """The usual conflict: both items add at the same spot. The resolution keeps the
    trunk's lines whole and puts the branch's after them. The trunk's lines merged under
    their own review, so the hunk is the run that was added.

    Sabotage: drop `_inserted_run` (always None) and the range is the whole block, 5-12."""
    trunk = "".join(f"merged {i}\n" for i in range(1, 7))
    repo, old, head, _ = _conflicted(
        tmp_path,
        sibling={5: "line 5\nsibling x\nsibling y\n"},
        merged={5: "line 5\n" + trunk},
        resolved={5: "line 5\n" + trunk + "sibling x\nsibling y\n"})

    hunks, diff, why = ur.resolution_hunks(repo, old, head, BASE)

    assert why == ""
    assert hunks == [{"path": "shared.txt", "start_line": 12, "end_line": 13}]
    # The diff is cut to the lines around the hunk: the trunk's lines next to it are there
    # so the placement reads, the rest of what the trunk brought in is not.
    assert "+merged 6" in diff and " sibling x" in diff
    assert "+merged 2" not in diff
    assert "@@ -6,3 +9,6 @@" in diff


def test_a_resolution_that_dropped_a_trunk_line_is_read_whole(tmp_path):
    """Not the trunk's side with a run added: one of its lines is gone. The whole block
    is the hunk, so the missing line is inside what the reviewer reads."""
    trunk = "".join(f"merged {i}\n" for i in range(1, 7))
    dropped = trunk.replace("merged 3\n", "")
    repo, old, head, _ = _conflicted(
        tmp_path,
        sibling={5: "line 5\nsibling x\nsibling y\n"},
        merged={5: "line 5\n" + trunk},
        resolved={5: "line 5\n" + dropped + "sibling x\nsibling y\n"})

    hunks, _, _ = ur.resolution_hunks(repo, old, head, BASE)

    assert hunks == [{"path": "shared.txt", "start_line": 6, "end_line": 12}]


def test_a_resolution_that_took_the_trunk_side_and_dropped_the_branch_is_read_whole(tmp_path):
    """Nothing was added beside the trunk's lines: the branch's work is gone from the block.
    That is not "no hunk": the block is listed."""
    trunk = "".join(f"merged {i}\n" for i in range(1, 4))
    repo, old, head, _ = _conflicted(
        tmp_path,
        sibling={5: "line 5\nsibling x\n", 18: "sibling far\n"},
        merged={5: "line 5\n" + trunk},
        resolved={5: "line 5\n" + trunk, 18: "sibling far\n"})

    hunks, _, _ = ur.resolution_hunks(repo, old, head, BASE)

    assert hunks == [{"path": "shared.txt", "start_line": 6, "end_line": 8}]


def test_what_the_child_wrote_outside_the_conflict_is_listed_too(tmp_path):
    """A line the child changed while resolving is not what git replays, so it is unreviewed."""
    repo, old, head, _ = _conflicted(
        tmp_path, resolved={5: "both sides\n", 12: "slipped in\n", 18: "sibling far\n"})

    hunks, diff, _ = ur.resolution_hunks(repo, old, head, BASE)

    assert hunks == [{"path": "shared.txt", "start_line": 5, "end_line": 5},
                     {"path": "shared.txt", "start_line": 12, "end_line": 12}]
    assert "+slipped in" in diff


def test_hunks_that_cannot_be_computed_are_unread_not_empty(tmp_path):
    repo, old, head, _ = _conflicted(tmp_path)

    hunks, diff, why = ur.resolution_hunks(repo, "0" * 40, head, BASE)
    assert hunks == [] and diff == "" and "not in this clone" in why

    # A head that was never rebased is not a resolution either.
    hunks, _, why = ur.resolution_hunks(repo, old, old, BASE)
    assert hunks == [] and "not a rebase" in why


def test_a_resolution_that_kept_the_branch_side_says_so_in_the_diff(tmp_path):
    """The hunk is still listed: git could not replay it. `old..head` shows no change
    there, and the diff says that in words, not by showing nothing."""
    repo, old, head, _ = _conflicted(
        tmp_path, resolved={5: "sibling side\n", 18: "sibling far\n"})

    hunks, diff, _ = ur.resolution_hunks(repo, old, head, BASE)

    assert hunks == [{"path": "shared.txt", "start_line": 5, "end_line": 5}]
    assert "kept the branch's own side" in diff


# ---- the recheck entry ------------------------------------------------------------------------

def test_a_resolved_conflict_gets_one_recheck_entry_and_one_pr_comment(tmp_path):
    repo, old, head, note = _conflicted(tmp_path)
    row = dict(_row(evidence=[note, _head_note(head)]), pr=PR)
    planner, comments, state = _Planner(), _Comments(), ur.RecheckState()

    got = ur.record_rechecks(planner, repo, BASE, [row], state=state, comment=comments)

    assert [g.outcome for g in got] == ["recorded", "commented"]
    (entry,) = _rechecks(planner)
    # The contract: the new head commit and {path, start_line, end_line}.
    assert entry["commit"] == head and entry["from_commit"] == old
    assert entry["hunks"] == [{"path": "shared.txt", "start_line": 5, "end_line": 5}]
    assert "shared.txt:5-5" in entry["detail"] and "+both sides" in entry["detail"]
    assert f"read against {head[:12]}" in entry["detail"]
    # Nothing moves the item: it stays in review for its reviewer.
    assert all("status" not in u for u in planner.updates())
    # The comment is on the sibling's own PR and lists the same hunks and the diff.
    ((selector, body),) = comments.posted
    assert selector == PR
    assert "`shared.txt:5-5`" in body and "+both sides" in body and "```diff" in body

    # The next pass reads the entry and the comment note on the row and writes nothing.
    row["evidence"] += [e for u in planner.updates() for e in u["evidence"]]
    again = _Planner()
    assert ur.record_rechecks(again, repo, BASE, [row], comment=comments) == []
    assert again.updates() == [] and len(comments.posted) == 1


def test_a_signed_off_item_the_merger_bounced_is_rechecked_from_the_signed_commit(tmp_path):
    """The Merger's bounce names no head. The head the rebase started from is the commit
    the sign-off before it attests, and the entry says so in `from_commit`."""
    repo, old, head, _ = _conflicted(tmp_path)
    bounce = {"kind": "note", "detail": f"{ur.MERGER_REOPEN_MARK} — conflicts with the base "
                                        "in shared.txt"}
    row = _row(evidence=[_signed(old), bounce, _head_note(head)])
    planner = _Planner()

    ur.record_rechecks(planner, repo, BASE, [row], comment=_Comments())

    (entry,) = _rechecks(planner)
    assert entry["from_commit"] == old and entry["commit"] == head
    assert entry["hunks"] == [{"path": "shared.txt", "start_line": 5, "end_line": 5}]


def test_a_conflict_a_later_sign_off_answered_is_not_rechecked(tmp_path):
    repo, _, head, note = _conflicted(tmp_path)
    row = _row(evidence=[note, _head_note(head), _signed(head)])
    planner = _Planner()

    assert ur.record_rechecks(planner, repo, BASE, [row], comment=_Comments()) == []
    assert planner.updates() == []


def test_a_row_with_no_conflict_is_left_alone(tmp_path):
    repo, _, head, _ = _conflicted(tmp_path)
    planner = _Planner()

    assert ur.record_rechecks(planner, repo, BASE, [_row(evidence=[_head_note(head)])],
                              comment=_Comments()) == []
    assert planner.updates() == []


def test_hunks_that_could_not_be_computed_are_said_on_the_item_once(tmp_path):
    """Unread is not "nothing to recheck": the item says the review of this head is full."""
    repo, old, head, note = _conflicted(tmp_path)
    gone = dict(note, detail=note["detail"].replace(old, "0" * 40))
    row = _row(evidence=[gone, _head_note(head)])
    planner, state = _Planner(), ur.RecheckState()

    (got,) = ur.record_rechecks(planner, repo, BASE, [row], state=state, comment=_Comments())
    ur.record_rechecks(planner, repo, BASE, [row], state=state, comment=_Comments())

    assert got.outcome == "unread"
    assert _rechecks(planner) == []
    (update,) = planner.updates()
    said = update["evidence"][0]["detail"]
    assert ur.RECHECK_UNREAD_MARK in said and "full review" in said


def test_a_branch_that_moves_again_gets_an_entry_for_its_own_head(tmp_path):
    """Line ranges are read against the commit an entry records. A later head has its own."""
    repo, old, head, note = _conflicted(tmp_path)
    planner, state = _Planner(), ur.RecheckState()
    row = _row(evidence=[note, _head_note(head)])
    ur.record_rechecks(planner, repo, BASE, [row], state=state, comment=_Comments())
    row["evidence"] += [e for u in planner.updates() for e in u["evidence"]]

    # Another item lands above the hunk, and the branch is rebased onto it.
    _merge_to_main(repo, "shared.txt", _edit({1: "top a\ntop b\n", 5: "merged side\n"}))
    later = _resolve(repo, "gb/sib", "shared.txt",
                     _edit({1: "top a\ntop b\n", 5: "both sides\n", 18: "sibling far\n"}))
    row["evidence"].append(_head_note(later))
    ur.record_rechecks(planner, repo, BASE, [row], state=state, comment=_Comments())

    first, second = _rechecks(planner)
    assert first["commit"] == head and second["commit"] == later
    assert second["from_commit"] == old
    assert second["hunks"] == [{"path": "shared.txt", "start_line": 6, "end_line": 6}]


def test_the_comment_waits_for_a_pr_and_a_failed_one_is_tried_three_times(tmp_path):
    repo, _, head, note = _conflicted(tmp_path)
    row = _row(evidence=[note, _head_note(head)])
    planner, state = _Planner(), ur.RecheckState()

    # No PR on the row yet: the entry is written, and nothing is posted anywhere.
    quiet = _Comments()
    ur.record_rechecks(planner, repo, BASE, [row], state=state, comment=quiet)
    assert len(_rechecks(planner)) == 1 and quiet.posted == []

    row["evidence"] += [e for u in planner.updates() for e in u["evidence"]]
    row["pr"] = PR
    failing = _Comments(ok=False)
    for _ in range(5):
        ur.record_rechecks(planner, repo, BASE, [row], state=state, comment=failing)
    assert len(failing.posted) == ur.RECHECK_COMMENT_TRIES
    assert not any(ur.RECHECK_COMMENT_MARK in e.get("detail", "")
                   for u in planner.updates() for e in u["evidence"])


def test_the_handoff_names_the_full_head_the_recheck_is_computed_against(tmp_path):
    _, old, _, note = _conflicted(tmp_path)

    assert f"{ur.PRE_REBASE_MARK}{old}." in note["detail"]
    assert ur.conflicted_from({"evidence": [note]}) == (old, 0)


# ---- a clean rebase of a signed-off item ------------------------------------------------------

def _clean_rebase(tmp_path, *, extra: str = ""):
    """A signed-off branch and its rebase onto a trunk that changed the same file elsewhere."""
    _, repo = _setup(tmp_path)
    reviewed = _sibling(repo, "gb/w-1", "shared.txt", _edit({18: "signed off\n"}))
    _merge_to_main(repo, "shared.txt", _edit({2: "merged change\n"}))
    lines = {2: "merged change\n", 18: "signed off\n"}
    if extra:
        lines[10] = extra
    head = _resolve(repo, "gb/w-1", "shared.txt", _edit(lines))
    return repo, reviewed, head


def test_a_head_that_is_the_signed_commit_replayed_clean_replays_clean(tmp_path):
    repo, reviewed, head = _clean_rebase(tmp_path)

    assert propose_mod.replays_clean(repo, reviewed, head, BASE)
    # The item's own file is NOT byte-identical: the trunk changed line 2 of it.
    from gbfleet.worktree import paths_unchanged
    assert not paths_unchanged(repo, reviewed, head, ["shared.txt"])


def test_an_edit_made_with_the_rebase_is_not_a_clean_replay(tmp_path):
    repo, reviewed, head = _clean_rebase(tmp_path, extra="slipped in\n")

    assert not propose_mod.replays_clean(repo, reviewed, head, BASE)


def test_a_resolved_conflict_is_not_a_clean_replay(tmp_path):
    repo, old, head, _ = _conflicted(tmp_path)

    assert not propose_mod.replays_clean(repo, old, head, BASE)


def test_a_commit_this_clone_cannot_read_is_not_a_clean_replay(tmp_path):
    repo, reviewed, _ = _clean_rebase(tmp_path)

    assert not propose_mod.replays_clean(repo, reviewed, "f" * 40, BASE)
    assert not propose_mod.replays_clean(repo, reviewed, "", BASE)


def test_a_clean_rebase_of_a_signed_off_item_merges_on_green_at_the_new_head(tmp_path, gh):
    """A clean rebase of a signed-off item merges after `suite_green` on the new head,
    without a new review."""
    from tests.test_propose import MERGE_OID, _Forge, _only_gh

    repo, reviewed, head = _clean_rebase(tmp_path)
    forge = _Forge(draft=False, head=head)
    gh(_only_gh(forge))

    # `suite_green` on the signed-off commit does not cover the rebased head.
    stale = propose_mod.merge(repo, "SA-417", "gb/w-1", reviewed=reviewed,
                              green={reviewed}, paths=["shared.txt"])
    assert not stale.ok and not stale.rereview and head[:12] in stale.reason
    assert "pr merge" not in forge.verbs()

    got = propose_mod.merge(repo, "SA-417", "gb/w-1", reviewed=reviewed,
                            green={head}, paths=["shared.txt"])
    assert got.ok and got.commit == MERGE_OID and not got.rereview
    assert propose_mod.CLEAN_REBASE in got.checked and "ci=suite_green" in got.checked
    assert "pr merge" in forge.verbs()


def test_a_trunk_merge_of_a_signed_off_head_needs_green_and_no_new_review(tmp_path, gh):
    """GRPH-3216: the drain merged the trunk into the branch, because a replay drops the
    resolution its merge commit holds. The head needs `suite_green`, and the sign-off covers
    it when it attests the head before it, not one from before the child's resolution."""
    from tests.test_propose import MERGE_OID, _Forge, _only_gh
    from tests.test_sibling_rebase import _resolved_by_merge

    _, repo, reviewed = _resolved_by_merge(tmp_path)
    _merge_to_main(repo, "shared.txt", _edit({5: "merged side\n", 15: "later\n"}))
    outcome, head, *_ = ur.rebase_branch(repo, "gb/sib", BASE, reviewed)
    assert outcome == ur.REBASE_CLEAN and head != reviewed
    forge = _Forge(draft=False, head=head)
    gh(_only_gh(forge))

    def merge(signed, green):
        return propose_mod.merge(repo, "SA-417", "gb/sib", reviewed=signed, green=green,
                                 paths=["shared.txt"])

    assert not merge(reviewed, {reviewed}).ok
    earlier = merge(git(repo, "rev-parse", f"{reviewed}^1"), {head})
    assert not earlier.ok and earlier.rereview
    assert "pr merge" not in forge.verbs()

    got = merge(reviewed, {head})
    assert got.ok and got.commit == MERGE_OID and not got.rereview
    assert propose_mod.CLEAN_REBASE in got.checked and "ci=suite_green" in got.checked


def test_a_rebase_that_was_resolved_by_hand_still_needs_review(tmp_path, gh):
    """The control: the sign-off does not attest a head a child wrote part of."""
    from tests.test_propose import _Forge, _only_gh

    repo, old, head, _ = _conflicted(tmp_path)
    forge = _Forge(draft=False, head=head)
    gh(_only_gh(forge))

    got = propose_mod.merge(repo, "SA-417", "gb/sib", reviewed=old,
                            green={head}, paths=["shared.txt"])

    assert not got.ok and got.rereview
    assert propose_mod.CLEAN_REBASE not in got.checked
    assert "pr merge" not in forge.verbs()


# ---- the wiring: `until._loop` writes the entry ------------------------------------------------

def test_the_drain_loop_records_the_recheck_of_a_row_in_review(
        tmp_path, scripts, state, monkeypatch):
    """After a conflicted rebase of a signed-off item, the item returns to review with only
    the changed hunks marked for recheck."""
    from gbfleet import supervisor as sup
    from gbfleet import until as until_mod
    from tests.test_supervisor import KEY, _factory

    repo, old, head, _ = _conflicted(tmp_path)
    bounce = {"kind": "note", "detail": f"{ur.MERGER_REOPEN_MARK} — conflicts with the base "
                                        "in shared.txt"}
    items = {"SIB-1": dict(_row(evidence=[_signed(old), bounce, _head_note(head)]),
                           line_id="L1", touchpoints=["shared.txt"], pr=None)}
    calls: list = []
    planner, supervisor = _loop_box(items, calls)
    monkeypatch.setattr(sup.Merger, "tick", lambda self, wave, **kw: False)
    monkeypatch.setattr(until_mod, "record_repo", lambda *a, **k: "")
    monkeypatch.setattr(until_mod, "foreign_record", lambda *a, **k: None)
    monkeypatch.setattr("gbfleet.worktree.gh_can_read_prs", lambda *a, **k: True)
    polls = {"n": 0}

    def sent() -> list[dict]:
        return [e for tool, args in calls
                if tool == "update_item" and args.get("id") == "SIB-1"
                for e in args.get("evidence") or [] if e.get("kind") == ur.RECHECK_KIND]

    class _Seen(Exception):
        """The row waits on a PR this box cannot open, so the loop does not end by itself."""

    def sleep(_):
        polls["n"] += 1
        if sent() or polls["n"] > 10:
            raise _Seen

    with pytest.raises(_Seen):
        until_mod.run(
            repo, _factory(scripts, "works_then_exits"), planner, supervisor, api_key=KEY,
            server="http://gb.invalid", adapter="fake", state=state,
            workspace=tmp_path / "ws", poll=0, sleep=sleep, empty_ticks=3,
            limits=sup.Limits(max_workers=1, max_children=3), merge=True, line="L1",
            base_branch="main",
        )

    sent = sent()
    assert sent, "the loop wrote no recheck entry for the row in review"
    assert sent[0]["commit"] == head and sent[0]["from_commit"] == old
    assert sent[0]["hunks"] == [{"path": "shared.txt", "start_line": 5, "end_line": 5}]
    assert items["SIB-1"]["status"] == "review"
