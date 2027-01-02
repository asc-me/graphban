"""The supervisor attaches the pushed diff to a committed build outcome (GRPH-2611).

The server shrinks from that payload. A diff git could not read is omitted, never sent
as an empty list: empty means the branch changed nothing and every reservation releases.
"""
from __future__ import annotations

import subprocess
from pathlib import Path
from unittest.mock import MagicMock

from gbfleet.supervisor import Wave, _record_build_outcome
from gbfleet.touchpoints import pushed_diff
from gbfleet.worktree import Disposition, Reaped, Worktree, create


def _git(repo: Path, *args: str) -> str:
    proc = subprocess.run(["git", "-C", str(repo), *args], check=True,
                          capture_output=True, text=True)
    return proc.stdout.strip()


def _client():
    client = MagicMock()
    client.post_observation = MagicMock(return_value={"recorded": True})
    return client


def _outcomes(client) -> list[dict]:
    return [c.kwargs for c in client.post_observation.call_args_list
            if c.kwargs.get("kind") == "build_outcome"]


def _commit(repo: Path, path: Path, name: str, body: str) -> None:
    path.write_text(body, encoding="utf-8")
    subprocess.run(["git", "add", name], cwd=repo, check=True)
    subprocess.run(["git", "-c", "user.email=t@t", "-c", "user.name=t",
                    "commit", "-qm", name], cwd=repo, check=True)


def test_only_a_committed_push_carries_the_diff(git_repo: Path, tmp_path: Path):
    tree = create(git_repo, tmp_path / "wt", "shrink", "1")
    _commit(tree.path, tree.path / "feature.py", "feature.py", "print('work')\n")
    client = _client()
    _record_build_outcome(
        Wave(), client, tree, ["GRPH-1"],
        Reaped(disposition=Disposition.CLEAN, branch=tree.branch))
    posted = _outcomes(client)
    assert posted[0]["outcome"] == "committed"
    assert "feature.py" in posted[0]["diff"]["files"]
    assert "feature.py" in posted[0]["diff"]["hunks"]

    quiet = create(git_repo, tmp_path / "quiet", "shrink", "2")
    nothing = _client()
    _record_build_outcome(
        Wave(), nothing, quiet, ["GRPH-2"],
        Reaped(disposition=Disposition.CLEAN, branch=quiet.branch))
    assert _outcomes(nothing)[0]["outcome"] == "nothing"
    assert "diff" not in _outcomes(nothing)[0]

    stranded = _client()
    _record_build_outcome(
        Wave(), stranded, tree, ["GRPH-1"],
        Reaped(disposition=Disposition.SALVAGED, branch=tree.branch))
    assert _outcomes(stranded)[0]["outcome"] == "stranded"
    assert "diff" not in _outcomes(stranded)[0]


def test_a_batch_sibling_is_measured_on_its_own_branch(git_repo: Path, tmp_path: Path):
    tree = create(git_repo, tmp_path / "wt", "shrink", "3")
    _commit(tree.path, tree.path / "feature.py", "feature.py", "print('work')\n")
    _git(git_repo, "checkout", "-b", "gb/sib", tree.base)
    _commit(git_repo, git_repo / "other.py", "other.py", "x\n")
    _git(git_repo, "checkout", "main")

    client = _client()
    _record_build_outcome(
        Wave(), client, tree, ["GRPH-1", "GRPH-2"],
        Reaped(disposition=Disposition.CLEAN, branch=tree.branch),
        batch={"GRPH-2": "gb/sib"})
    posted = {p["item_id"]: p for p in _outcomes(client)}
    assert "feature.py" in posted["GRPH-1"]["diff"]["files"]
    assert "other.py" not in posted["GRPH-1"]["diff"]["files"]
    assert posted["GRPH-2"]["diff"]["files"] == ["other.py"]


def test_an_unreadable_diff_is_omitted(git_repo: Path, tmp_path: Path, monkeypatch):
    """A raise while reading the diff must not become `files: []`, which would release."""
    tree = create(git_repo, tmp_path / "wt", "shrink", "4")
    _commit(tree.path, tree.path / "feature.py", "feature.py", "print('work')\n")

    def boom(*_a, **_k):
        raise RuntimeError("git failed")

    monkeypatch.setattr("gbfleet.touchpoints.pushed_diff", boom)
    client = _client()
    _record_build_outcome(
        Wave(), client, tree, ["GRPH-1"],
        Reaped(disposition=Disposition.CLEAN, branch=tree.branch))
    posted = _outcomes(client)
    assert posted[0]["outcome"] == "committed"
    assert "diff" not in posted[0]


def test_pushed_diff_ignores_trunk_commits_the_branch_merged(tmp_path: Path):
    origin = tmp_path / "origin.git"
    repo = tmp_path / "repo"
    subprocess.run(["git", "init", "--bare", "-q", "-b", "main", str(origin)], check=True)
    subprocess.run(["git", "init", "-q", "-b", "main", str(repo)], check=True)
    _git(repo, "config", "user.email", "t@t")
    _git(repo, "config", "user.name", "t")
    (repo / "README.md").write_text("x\n", encoding="utf-8")
    _git(repo, "add", "README.md")
    _git(repo, "commit", "-qm", "first")
    _git(repo, "remote", "add", "origin", str(origin))
    _git(repo, "push", "-q", "-u", "origin", "main")
    _git(repo, "symbolic-ref", "refs/remotes/origin/HEAD", "refs/remotes/origin/main")
    cut = _git(repo, "rev-parse", "HEAD")
    _git(repo, "switch", "-c", "gb/item")
    _git(repo, "switch", "main")
    (repo / "trunk.py").write_text("trunk\n", encoding="utf-8")
    _git(repo, "add", "trunk.py")
    _git(repo, "commit", "-qm", "trunk")
    _git(repo, "push", "-q", "origin", "main")
    _git(repo, "switch", "gb/item")
    _git(repo, "merge", "--no-edit", "origin/main")
    (repo / "feature.py").write_text("print('work')\n", encoding="utf-8")
    _git(repo, "add", "feature.py")
    _git(repo, "commit", "-qm", "feature")

    diff = pushed_diff(Worktree(path=repo, branch="gb/item", repo=repo, base=cut))
    assert diff is not None
    assert diff["files"] == ["feature.py"]
    assert diff["hunks"]["feature.py"] == [[1, 1]]
    assert pushed_diff(Worktree(path=repo, branch="gb/item", repo=repo, base="")) is None
    assert pushed_diff(Worktree(path=repo, branch="gb/missing", repo=repo, base=cut)) is None
