"""A signed-off branch the merging repo cannot read is not "no commits beyond" (GRPH-2561).

GRPH-2551 was reopened with `done without a PR; gb/line-366 has no commits beyond
origin/main to propose` while `origin/gb/line-366` was 3 commits ahead and draft PR 3234
was on its evidence. `commits_beyond_base` reads a failed `rev-list` as 0.
"""
from __future__ import annotations

import subprocess
from pathlib import Path

import pytest

from gbfleet import observe
from gbfleet import propose as propose_mod
from gbfleet import supervisor as sup
from gbfleet import worktree as wt_mod
from gbfleet.supervisor import Merger, Wave

from tests.test_done_without_pr import _Client
from tests.test_merge_after_sign_off import _done_item
from tests.test_propose import REVIEWED


def _git(cwd: Path, *args: str) -> str:
    return subprocess.run(["git", *args], cwd=str(cwd), check=True,
                          capture_output=True, text=True).stdout.strip()


def _commit(repo: Path, name: str) -> None:
    (repo / name).write_text(name)
    _git(repo, "add", name)
    _git(repo, "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-q", "-m", name)


@pytest.fixture
def merging_repo(tmp_path: Path) -> Path:
    """A drain's repository as GRPH-2551 was reopened from it: `origin` carries
    `gb/line-366`, 3 commits ahead of main, and this clone holds neither `gb/line-366`
    nor `origin/gb/line-366` — it fetches only the default branch and the builder's
    worktree is gone."""
    origin = tmp_path / "origin"
    origin.mkdir()
    _git(origin, "init", "-q", "-b", "main")
    _commit(origin, "base.txt")
    clone = tmp_path / "merger"
    _git(tmp_path, "clone", "-q", str(origin), str(clone))
    _git(clone, "config", "remote.origin.fetch", "+refs/heads/main:refs/remotes/origin/main")
    # Pushed by another clone after this one last fetched: the commits are not here either.
    _git(origin, "checkout", "-q", "-b", "gb/line-366")
    for n in ("a.txt", "b.txt", "c.txt"):
        _commit(origin, n)
    _git(origin, "checkout", "-q", "main")
    return clone


def _wire(monkeypatch, *, url="https://github.com/o/r/pull/9"):
    events, proposals = [], []
    monkeypatch.setattr(propose_mod, "find", lambda: "/usr/bin/gh")
    monkeypatch.setattr(propose_mod, "view",
                        lambda repo, sel: (None, f"no PR for {sel}: could not resolve"))
    monkeypatch.setattr(propose_mod, "title_subject", lambda *a, **k: "subject")

    def fake_propose(repo, branch, base, **kw):
        proposals.append(branch)
        return propose_mod.Proposed(branch=branch, url=url, ok=True, reason="")
    monkeypatch.setattr(propose_mod, "propose", fake_propose)
    monkeypatch.setattr(sup, "_branch_head", lambda *a: REVIEWED)
    monkeypatch.setattr(observe, "emit", lambda event, **kw: events.append((event, kw)))
    return events, proposals


def _left(events):
    return [kw["detail"] for kind, kw in events if kind == "merge_left_done"]


def _resolves(repo: Path, ref: str) -> bool:
    return subprocess.run(["git", "rev-parse", "--verify", "--quiet", f"{ref}^{{commit}}"],
                          cwd=str(repo), capture_output=True).returncode == 0


def test_a_branch_only_the_remote_holds_is_counted_there(merging_repo):
    assert not _resolves(merging_repo, "gb/line-366")
    assert not _resolves(merging_repo, "origin/gb/line-366")
    # The lenient count is the defect's shape: no name for the branch resolves, so 0.
    assert wt_mod.commits_beyond_base(merging_repo, "gb/line-366", "origin/main") == 0
    assert wt_mod.count_beyond_base(merging_repo, "gb/line-366", "origin/main") == 3
    # Read by sha: asking moved no ref in the merging repository.
    assert not _resolves(merging_repo, "gb/line-366")
    assert not _resolves(merging_repo, "origin/gb/line-366")


def test_a_branch_in_neither_place_raises_and_says_so(merging_repo):
    with pytest.raises(wt_mod.GitError) as got:
        wt_mod.count_beyond_base(merging_repo, "gb/nowhere", "origin/main")
    assert not isinstance(got.value, wt_mod.RemoteNotAsked)
    assert "gb/nowhere" in str(got.value) and "origin has no such head" in str(got.value)


def test_a_failed_rev_list_raises_with_gits_reason(merging_repo):
    with pytest.raises(wt_mod.GitError) as got:
        wt_mod.count_beyond_base(merging_repo, "origin/main", "no/such-base")
    assert "no/such-base" in str(got.value)


def test_output_that_is_not_a_number_raises(monkeypatch, merging_repo):
    real = wt_mod._bounded_git

    def odd(args, cwd):
        if "rev-list" in args:
            return subprocess.CompletedProcess(args, 0, "warning: odd\n", "")
        return real(args, cwd)
    monkeypatch.setattr(wt_mod, "_bounded_git", odd)
    with pytest.raises(wt_mod.GitError) as got:
        wt_mod.count_beyond_base(merging_repo, "origin/main", "origin/main")
    assert "not a number" in str(got.value)


def test_a_remote_that_cannot_be_asked_is_not_a_verdict_on_the_branch(merging_repo):
    _git(merging_repo, "remote", "set-url", "origin", str(merging_repo / "gone"))
    with pytest.raises(wt_mod.RemoteNotAsked) as got:
        wt_mod.count_beyond_base(merging_repo, "gb/line-366", "origin/main")
    assert "could not be asked" in str(got.value)


def test_a_branch_ahead_on_the_remote_is_proposed_not_reopened(monkeypatch, merging_repo):
    events, proposals = _wire(monkeypatch)
    heads = []
    monkeypatch.setattr(sup, "_branch_head", lambda repo, ref: heads.append(ref) or ref)
    client = _Client({"GRPH-2551": _done_item("GRPH-2551", branch="gb/line-366")})
    merger = Merger(merging_repo, client, enabled=True, base="origin/main")

    merger.tick(Wave())

    assert proposals == ["gb/line-366"]
    tip = _git(merging_repo, "ls-remote", "origin", "refs/heads/gb/line-366").split()[0]
    assert heads == [tip], "the PR's head is the remote tip, not a name that resolves nowhere"
    assert not _left(events), events
    assert not client.wrote("bounce")
    assert "GRPH-2551" in merger.watching


def test_a_branch_in_neither_place_names_that_not_no_commits(monkeypatch, merging_repo):
    events, proposals = _wire(monkeypatch)
    client = _Client({"GRPH-2551": _done_item("GRPH-2551", branch="gb/nowhere")})
    merger = Merger(merging_repo, client, enabled=True, base="origin/main")

    merger.tick(Wave())

    assert proposals == []
    left = _left(events)
    assert left and "could not compare gb/nowhere with origin/main: " in left[0], events
    assert "origin has no such head" in left[0]
    assert not any("no commits beyond" in d for d in left)


def test_a_failed_rev_list_names_gits_reason_not_no_commits(monkeypatch, merging_repo):
    events, proposals = _wire(monkeypatch)
    client = _Client({"GRPH-2551": _done_item("GRPH-2551", branch="gb/line-366")})
    merger = Merger(merging_repo, client, enabled=True, base="no/such-base")

    merger.tick(Wave())

    assert proposals == []
    left = _left(events)
    assert left and "could not compare gb/line-366 with no/such-base: " in left[0], events
    assert "no/such-base" in left[0].split("could not compare", 1)[1].split(": ", 1)[1]
    assert not any("no commits beyond" in d for d in left)


def test_a_remote_that_cannot_be_asked_leaves_the_item_done_and_watched(monkeypatch,
                                                                        merging_repo):
    events, proposals = _wire(monkeypatch)
    _git(merging_repo, "remote", "set-url", "origin", str(merging_repo / "gone"))
    client = _Client({"GRPH-2551": _done_item("GRPH-2551", branch="gb/line-366")})
    merger = Merger(merging_repo, client, enabled=True, base="origin/main")
    wave = Wave()

    merger.tick(wave)

    assert proposals == [] and not _left(events), events
    assert not client.wrote("bounce") and not client.wrote("update_item")
    assert "GRPH-2551" in merger.watching, "asked again next tick"
    waits = [kw for kind, kw in events if kind == "wait" and kw.get("item") == "GRPH-2551"]
    assert waits and "could not compare gb/line-366 with origin/main" in waits[0]["detail"]
    assert "no commits beyond" not in wave.merged["GRPH-2551"].reason


def test_a_pr_on_record_that_cannot_be_viewed_is_not_done_without_a_pr(monkeypatch,
                                                                       merging_repo):
    events, proposals = _wire(monkeypatch)
    row = _done_item("GRPH-2551", branch="gb/line-366")
    row["evidence"].insert(0, {"kind": "url", "url": "https://github.com/o/r/pull/3234",
                               "detail": "draft PR opened by gbfleet for gb/line-366"})
    client = _Client({"GRPH-2551": row})
    merger = Merger(merging_repo, client, enabled=True, base="origin/main")

    merger.tick(Wave())

    assert proposals == [], "a PR is on record; a second one is not opened"
    left = _left(events)
    assert left and "could not be viewed" in left[0] and "/pull/3234" in left[0], events
    assert not any("done without a PR" in d for d in left)
    reasons = [c["reason"] for c in client.wrote("bounce")]
    assert reasons and "could not be viewed" in reasons[0]
