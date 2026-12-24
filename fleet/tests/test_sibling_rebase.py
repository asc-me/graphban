"""Rebase the siblings of an item that merged (GRPH-2842).

When an item merges, every open sibling branch that shares a file with it is rebased onto
the new trunk by the drain that owns it. A clean replay is pushed with `--force-with-lease`
and keeps the sibling's review state; a conflict pushes nothing and goes to a child with the
hunks and both items' acceptance; a live child, or a remote someone else moved, is left.

Sabotage: make `rebase_branch` skip the push -> the clean test fails; drop the `_live_on`
check -> the live-child test fails.
"""
from __future__ import annotations

import subprocess
from pathlib import Path
from types import SimpleNamespace

from gbfleet import until_review as ur

_CFG = ["-c", "user.email=a@b.c", "-c", "user.name=t"]


def git(cwd: Path, *args: str) -> str:
    return subprocess.run(["git", *_CFG, *args], cwd=str(cwd), check=True,
                          capture_output=True, text=True).stdout.strip()


def _write(repo: Path, name: str, text: str, msg: str) -> str:
    (repo / name).write_text(text)
    git(repo, "add", name)
    git(repo, "commit", "-q", "-m", msg)
    return git(repo, "rev-parse", "HEAD")


LINES = "".join(f"line {i}\n" for i in range(1, 21))


def _setup(tmp_path: Path) -> tuple[Path, Path]:
    """A bare remote and the drain's clone, with `shared.txt` on main."""
    remote = tmp_path / "remote.git"
    git(tmp_path, "init", "-q", "--bare", "-b", "main", str(remote))
    repo = tmp_path / "repo"
    git(tmp_path, "clone", "-q", str(remote), str(repo))
    git(repo, "checkout", "-q", "-b", "main")
    _write(repo, "shared.txt", LINES, "base")
    _write(repo, "other.txt", "x\n", "other")
    git(repo, "push", "-q", "origin", "main")
    return remote, repo


def _sibling(repo: Path, branch: str, name: str, text: str) -> str:
    git(repo, "checkout", "-q", "-b", branch, "main")
    head = _write(repo, name, text, f"{branch} work")
    git(repo, "push", "-q", "origin", branch)
    git(repo, "checkout", "-q", "main")
    git(repo, "branch", "-q", "-D", branch)
    return head


def _merge_to_main(repo: Path, name: str, text: str) -> str:
    """Another item lands on main (the merge commit the Merger reports)."""
    git(repo, "checkout", "-q", "main")
    sha = _write(repo, name, text, "merged item")
    git(repo, "push", "-q", "origin", "main")
    git(repo, "fetch", "-q", "origin")
    return sha


class _Planner:
    def __init__(self, details: dict | None = None):
        self.calls: list[tuple[str, dict]] = []
        self.details = details or {}

    def call(self, name, **kw):
        self.calls.append((name, kw))
        if name == "get_item_details":
            return self.details.get(kw["id"], {})
        return {}

    def updates(self) -> list[dict]:
        return [kw for name, kw in self.calls if name == "update_item"]


def _row(item="SIB-1", branch="gb/sib", status="review", evidence=None, desc=""):
    return {"id": item, "branch": branch, "status": status, "prd_id": "P1",
            "evidence": evidence or [], "description": desc}


def _merged(commit: str, item="MRG-1"):
    return {item: SimpleNamespace(ok=True, commit=commit)}


def _remote_tip(repo: Path, branch: str) -> str:
    return git(repo, "ls-remote", "origin", f"refs/heads/{branch}").split()[0]


def _edit(lines_at: dict[int, str]) -> str:
    rows = [f"line {i}\n" for i in range(1, 21)]
    for i, text in lines_at.items():
        rows[i - 1] = text
    return "".join(rows)


def test_a_clean_rebase_is_pushed_and_keeps_the_review_state(tmp_path):
    _, repo = _setup(tmp_path)
    old = _sibling(repo, "gb/sib", "shared.txt", _edit({18: "sibling change\n"}))
    sha = _merge_to_main(repo, "shared.txt", _edit({2: "merged change\n"}))
    planner = _Planner()

    got = ur.rebase_siblings(planner, repo, "main", _merged(sha), rows=[_row()])

    assert [g.outcome for g in got] == [ur.REBASE_CLEAN]
    assert got[0].shared == ("shared.txt",)
    tip = _remote_tip(repo, "gb/sib")
    assert tip == got[0].head and tip != old
    git(repo, "fetch", "-q", "origin")
    assert subprocess.run(["git", "merge-base", "--is-ancestor", sha, tip],
                          cwd=repo).returncode == 0
    # One note, no status change: the reviewer's claim and the evidence stay.
    (update,) = planner.updates()
    assert "status" not in update
    assert f"gbfleet: head is {tip}" in update["evidence"][0]["detail"]
    assert "MRG-1 merged" in update["evidence"][0]["detail"]


def test_a_sibling_that_shares_no_file_is_left_alone(tmp_path):
    _, repo = _setup(tmp_path)
    old = _sibling(repo, "gb/sib", "other.txt", "y\n")
    sha = _merge_to_main(repo, "shared.txt", _edit({2: "merged change\n"}))
    planner = _Planner()

    got = ur.rebase_siblings(planner, repo, "main", _merged(sha), rows=[_row()])

    assert got == [] and planner.updates() == []
    assert _remote_tip(repo, "gb/sib") == old


def test_a_conflict_pushes_nothing_and_goes_to_a_child_with_the_hunks(tmp_path):
    _, repo = _setup(tmp_path)
    old = _sibling(repo, "gb/sib", "shared.txt", _edit({5: "sibling side\n"}))
    sha = _merge_to_main(repo, "shared.txt", _edit({5: "merged side\n"}))
    planner = _Planner({"MRG-1": {"id": "MRG-1",
                                  "description": "x\n## Acceptance\n- merged keeps A\n"}})
    row = _row(desc="y\n## Acceptance\n- sibling keeps B\n\n---\ncontext")

    got = ur.rebase_siblings(planner, repo, "main", _merged(sha), rows=[row])

    assert [g.outcome for g in got] == [ur.REBASE_CONFLICT]
    assert got[0].files == ("shared.txt",)
    # The branch stays at its last good head.
    assert _remote_tip(repo, "gb/sib") == old
    (update,) = planner.updates()
    assert update["status"] == "next"
    note = update["evidence"][0]["detail"]
    assert ur.REBASE_CONFLICT_MARK in note and old[:12] in note
    assert "shared.txt" in note and "sibling side" in note and "merged side" in note
    assert "- sibling keeps B" in note and "- merged keeps A" in note
    assert "context" not in note


def test_a_conflict_already_handed_off_is_not_handed_off_again(tmp_path):
    _, repo = _setup(tmp_path)
    old = _sibling(repo, "gb/sib", "shared.txt", _edit({5: "sibling side\n"}))
    sha = _merge_to_main(repo, "shared.txt", _edit({5: "merged side\n"}))
    said = f"{ur.REBASE_CONFLICT_MARK} after MRG-1 merged: SIB-1's branch gb/sib at {old[:12]}"
    row = _row(status="next", evidence=[{"kind": "note", "detail": said}])
    planner = _Planner()

    got = ur.rebase_siblings(planner, repo, "main", _merged(sha), rows=[row])

    assert [g.outcome for g in got] == [ur.REBASE_HANDED]
    assert planner.updates() == []


def test_a_sibling_with_a_live_child_is_not_rebased(tmp_path):
    _, repo = _setup(tmp_path)
    old = _sibling(repo, "gb/sib", "shared.txt", _edit({18: "sibling change\n"}))
    sha = _merge_to_main(repo, "shared.txt", _edit({2: "merged change\n"}))
    child = SimpleNamespace(branch="gb/build-7", held_items=["SIB-1"],
                            process=SimpleNamespace(poll=lambda: None))
    planner = _Planner()

    got = ur.rebase_siblings(planner, repo, "main", _merged(sha),
                             rows=[_row(status="in_progress")], live=[child])

    assert [g.outcome for g in got] == [ur.REBASE_LIVE]
    assert _remote_tip(repo, "gb/sib") == old and planner.updates() == []


def test_a_branch_someone_else_moved_is_named_and_left(tmp_path):
    _, repo = _setup(tmp_path)
    first = _sibling(repo, "gb/sib", "shared.txt", _edit({18: "sibling change\n"}))
    # Another clone pushed on top of the head the drain recorded.
    git(repo, "checkout", "-q", "-b", "gb/sib", "origin/gb/sib")
    moved = _write(repo, "shared.txt", _edit({18: "sibling change\n", 19: "more\n"}), "else")
    git(repo, "push", "-q", "origin", "gb/sib")
    git(repo, "checkout", "-q", "main")
    sha = _merge_to_main(repo, "shared.txt", _edit({2: "merged change\n"}))
    row = _row(evidence=[{"kind": "note", "detail": f"gbfleet: head is {first}"}])
    planner = _Planner()

    got = ur.rebase_siblings(planner, repo, "main", _merged(sha), rows=[row])

    assert [g.outcome for g in got] == [ur.REBASE_MOVED]
    assert "moved by someone else" in got[0].reason
    assert _remote_tip(repo, "gb/sib") == moved and planner.updates() == []


def test_the_push_is_leased_against_the_recorded_head(tmp_path):
    """The remote moves between the read and the push: the lease refuses it."""
    _, repo = _setup(tmp_path)
    first = _sibling(repo, "gb/sib", "shared.txt", _edit({18: "sibling change\n"}))
    git(repo, "checkout", "-q", "-b", "gb/sib", "origin/gb/sib")
    moved = _write(repo, "other.txt", "elsewhere\n", "else")
    git(repo, "push", "-q", "origin", "gb/sib")
    git(repo, "checkout", "-q", "main")
    _merge_to_main(repo, "shared.txt", _edit({2: "merged change\n"}))

    outcome, _, _, _, why = ur.rebase_branch(repo, "gb/sib", "origin/main", first)

    assert outcome == ur.REBASE_MOVED and "moved by someone else" in why
    assert _remote_tip(repo, "gb/sib") == moved


def test_a_merge_is_acted_on_once(tmp_path):
    _, repo = _setup(tmp_path)
    _sibling(repo, "gb/sib", "shared.txt", _edit({18: "sibling change\n"}))
    sha = _merge_to_main(repo, "shared.txt", _edit({2: "merged change\n"}))
    planner = _Planner()
    done: set = set()

    first = ur.rebase_siblings(planner, repo, "main", _merged(sha), rows=[_row()], done=done)
    again = ur.rebase_siblings(planner, repo, "main", _merged(sha), rows=[_row()], done=done)

    assert len(first) == 1 and again == [] and len(planner.updates()) == 1


def test_a_sibling_another_drain_owns_is_not_rebased(tmp_path):
    _, repo = _setup(tmp_path)
    old = _sibling(repo, "gb/sib", "shared.txt", _edit({18: "sibling change\n"}))
    sha = _merge_to_main(repo, "shared.txt", _edit({2: "merged change\n"}))
    planner = _Planner()

    got = ur.rebase_siblings(planner, repo, "main", _merged(sha), rows=[_row()],
                             owns=lambda r: r.get("prd_id") == "OTHER")

    assert got == [] and _remote_tip(repo, "gb/sib") == old


def test_a_merge_that_did_not_land_moves_nothing(tmp_path):
    _, repo = _setup(tmp_path)
    _sibling(repo, "gb/sib", "shared.txt", _edit({18: "sibling change\n"}))
    planner = _Planner()

    got = ur.rebase_siblings(planner, repo, "main",
                             {"MRG-1": SimpleNamespace(ok=False, commit="")}, rows=[_row()])

    assert got == [] and planner.calls == []


def test_a_sibling_in_review_under_a_live_reviewer_is_rebased(tmp_path):
    _, repo = _setup(tmp_path)
    _sibling(repo, "gb/sib", "shared.txt", _edit({18: "sibling change\n"}))
    sha = _merge_to_main(repo, "shared.txt", _edit({2: "merged change\n"}))
    reviewer = SimpleNamespace(branch="gb/review-3", review_items=["SIB-1"], held_items=[],
                               process=SimpleNamespace(poll=lambda: None))
    planner = _Planner()

    got = ur.rebase_siblings(planner, repo, "main", _merged(sha), rows=[_row()],
                             live=[reviewer])

    assert [g.outcome for g in got] == [ur.REBASE_CLEAN]
    assert "status" not in planner.updates()[0]


def test_an_exited_child_does_not_hold_the_rebase(tmp_path):
    _, repo = _setup(tmp_path)
    _sibling(repo, "gb/sib", "shared.txt", _edit({18: "sibling change\n"}))
    sha = _merge_to_main(repo, "shared.txt", _edit({2: "merged change\n"}))
    gone = SimpleNamespace(branch="gb/sib", held_items=["SIB-1"],
                           process=SimpleNamespace(poll=lambda: 0))

    got = ur.rebase_siblings(_Planner(), repo, "main", _merged(sha),
                             rows=[_row(status="in_progress")], live=[gone])

    assert [g.outcome for g in got] == [ur.REBASE_CLEAN]
