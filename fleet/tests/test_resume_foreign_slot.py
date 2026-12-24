"""GRPH-2832 — a resume does not start on a slot branch that holds only another item's work.

Seen on GRPH-2823: its recorded branch was the line slot name `gb/line-…-1`, which every item
built in that slot shares. On the remote that name held GRPH-2824's two unmerged commits,
GRPH-2824 was in review under a PR from it, and the resume took it as GRPH-2823's own prior
attempt. The cut-from note said the branch carried none of the item's work, and
`check-touchpoints` told the builder to declare GRPH-2824's files on GRPH-2823.
"""
from __future__ import annotations

import subprocess
from pathlib import Path

from gbfleet import supervisor as sup
from gbfleet import worktree as wt
from gbfleet.cli import gate_report
from gbfleet.supervisor import Limits
from gbfleet.touchpoints import foreign_in_checkout
from gbfleet.until import run
from tests.test_until import KEY, _capture_emit, _clients, _factory

_CFG = ["-c", "user.email=a@b.c", "-c", "user.name=t"]
SLOT = "gb/line-104"
A, B = "GRPH-2824", "GRPH-2823"


def _git(cwd: Path, *args: str) -> str:
    done = subprocess.run(["git", *args], cwd=cwd, capture_output=True, text=True, check=False)
    assert done.returncode == 0, done.stderr
    return done.stdout.strip()


def _commit(cwd: Path, name: str, body: str, subject: str) -> str:
    (cwd / name).parent.mkdir(parents=True, exist_ok=True)
    (cwd / name).write_text(body)
    _git(cwd, "add", "-A")
    _git(cwd, *_CFG, "commit", "-qm", subject)
    return _git(cwd, "rev-parse", "HEAD")


def _clone_with_a_on_the_slot(tmp_path: Path) -> tuple[Path, Path, str]:
    """A remote whose `gb/line-104` holds two commits for A, in review. `(repo, bare, A head)`.

    The clone has no local `gb/line-104`: the resume fetches it, as the drain does.
    """
    bare = tmp_path / "remote.git"
    _git(tmp_path, "init", "--bare", "-q", "-b", "main", str(bare))
    seed = tmp_path / "seed"
    seed.mkdir()
    _git(seed, "init", "-q", "-b", "main")
    _git(seed, "remote", "add", "origin", str(bare))
    _commit(seed, "README.md", "x\n", "first")
    _git(seed, "push", "-q", "origin", "main")
    _git(seed, "checkout", "-q", "-b", SLOT)
    _commit(seed, "fleet/a_one.py", "1\n", f"{A}: classify the workflow-scope refusal")
    head = _commit(seed, "fleet/a_two.py", "2\n", f"{A}: its test")
    _git(seed, "push", "-q", "origin", SLOT)
    repo = tmp_path / "repo"
    _git(tmp_path, "clone", "-q", str(bare), str(repo))
    _git(repo, "config", "user.email", "t@t.t")
    _git(repo, "config", "user.name", "t")
    return repo, bare, head


def _a_commits(repo: Path, ref: str, a_head: str) -> bool:
    done = subprocess.run(["git", "merge-base", "--is-ancestor", a_head, ref],
                          cwd=repo, capture_output=True, text=True, check=False)
    return done.returncode == 0


def test_carried_for_others_names_only_another_items_commits(tmp_path):
    repo, _bare, _head = _clone_with_a_on_the_slot(tmp_path)
    found = wt.carried_for_others(repo, SLOT, "origin/main", B)
    assert [ids for _sha, ids in found] == [[A], [A]]
    # The same branch is A's own prior attempt.
    assert wt.carried_for_others(repo, SLOT, "origin/main", A) == []
    # One commit naming B makes the branch B's too: it is resumed, mixed or not.
    _git(repo, "checkout", "-q", SLOT)
    _commit(repo, "fleet/b.py", "b\n", f"{B}: the fix")
    _git(repo, "checkout", "-q", "main")
    assert wt.carried_for_others(repo, SLOT, "origin/main", B) == []
    assert wt.carried_for_others(repo, "gb/missing-9", "origin/main", B) == []


def test_a_resume_for_b_on_a_slot_holding_as_commits_cuts_a_free_name(
    tmp_path: Path, scripts, state: Path, monkeypatch,
):
    """The acceptance case, end to end through the drain's spawn and reap.

    Sabotage: make `carried_for_others` return [] and B's child starts on `gb/line-104`
    with A's commits; its push fast-forwards A's remote head.
    """
    repo, bare, a_head = _clone_with_a_on_the_slot(tmp_path)
    workspace = tmp_path / "ws"
    events = _capture_emit(monkeypatch)
    posts: list[dict] = []
    row = {"id": B, "status": "next", "claimed_by": "", "branch": SLOT,
           "bounce_reason": "tests failed", "touchpoints": ["feature.py"]}
    planner, supervisor = _clients(
        workspace, clusters=1, workers=0, bound_seats=True,
        cluster_items=[[B]], item_rows=[row], observation_posts=posts,
    )
    result = run(
        repo, _factory(scripts, "works_then_exits"),
        planner, supervisor, api_key=KEY, server="http://gb.invalid", adapter="fake",
        state=state, workspace=workspace, poll=0, sleep=lambda _: None, empty_ticks=1,
        limits=Limits(max_workers=1, max_children=1), base_branch="main",
    )
    assert result.spawned == 1, result.as_json()
    child = result.wave.spawned[0]
    assert child.branch != SLOT, child.branch
    assert not _a_commits(repo, child.branch, a_head)
    said = [f for name, f in events if name == "resume_foreign"]
    assert said and said[0]["item"] == B and A in said[0]["detail"], events
    assert any(A in line and SLOT in line for line in result.wave.resume_misses)
    # A's remote head is where its reviewers and CI left it.
    assert _git(bare, "rev-parse", f"refs/heads/{SLOT}") == a_head
    pushed = _git(bare, "for-each-ref", "--format=%(refname:short)", "refs/heads/gb/")
    for name in pushed.split():
        if name != SLOT:
            assert not _a_commits(bare, name, a_head), name
    # The fresh cut's note is the plain one: nothing beyond the base, no reason sent.
    cut = [p for p in posts if p.get("kind") == "cut_from" and p.get("item_id") == B]
    assert cut and not cut[0].get("reason"), posts


def test_the_cut_from_note_names_commits_beyond_the_base(tmp_path, monkeypatch):
    """A resumed branch is not "the base, which carries none of this item's work".

    Sabotage: drop the `reason` from `_record_cut_from` and the post carries no commits.
    """
    repo, _bare, _head = _clone_with_a_on_the_slot(tmp_path)
    _git(repo, "branch", SLOT, f"origin/{SLOT}")
    base = _git(repo, "rev-parse", "origin/main")
    sent: list[dict] = []
    monkeypatch.setattr(sup, "_observe",
                        lambda wave, client, item_id, failure, **kw: sent.append(kw))
    sup._record_cut_from(sup.Wave(), object(), A, SLOT, base, repo=repo)
    assert sent[0]["base"] == base
    assert sent[0]["reason"].count(A) == 2, sent
    sent.clear()
    sup._record_cut_from(sup.Wave(), object(), A, "main", base, repo=repo)
    assert "reason" not in sent[0], sent


def test_check_touchpoints_does_not_declare_another_items_files(tmp_path):
    """Sabotage: return `([], set())` from `foreign_in_checkout` and the printed call
    declares A's two files on B."""
    repo, _bare, _head = _clone_with_a_on_the_slot(tmp_path)
    tree = tmp_path / "b-tree"
    _git(repo, "worktree", "add", "-q", "-b", "gb/line-105", str(tree), f"origin/{SLOT}")
    _commit(tree, "fleet/b.py", "b\n", f"{B}: the fix")
    foreign, theirs = foreign_in_checkout(str(tree), B)
    assert [ids for _sha, ids in foreign] == [[A], [A]]
    assert theirs == {"fleet/a_one.py", "fleet/a_two.py"}
    missing = ["fleet/a_one.py", "fleet/a_two.py", "fleet/b.py"]
    said = gate_report(missing, item_id=B, foreign=foreign, theirs=theirs)
    assert f"attributed to {A}" in said
    declare = said.split("Declare them:", 1)[1]
    assert "fleet/b.py" in declare and "a_one" not in declare and "a_two" not in declare
    # Without foreign commits the remedy is unchanged.
    assert "a_one" in gate_report(missing, item_id=B).split("Declare them:", 1)[1]
    # Only A's files outside: no update_item call at all.
    only = gate_report(missing[:2], item_id=B, foreign=foreign, theirs=theirs)
    assert "Declare them" not in only and "Do NOT declare" in only
