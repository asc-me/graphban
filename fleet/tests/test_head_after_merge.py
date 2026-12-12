"""GRPH-2429 — the supervisor names the head a merge from main leaves a branch at.

A branch resumed after a conflict send-back gets main merged in before the next child
starts (GRPH-1440). That merge commit is the branch's head until the child commits, and
the server can only call it a known head if the observation names it. The server half —
`known_heads` reading the note — is `backend/tests/test_sign_off_heads_after_merge.py`.

Sabotage: drop `commit=head or None` from `_record_resume_merge`; the first test fails.
"""
from __future__ import annotations

import subprocess
from pathlib import Path

from gbfleet import worktree as wt
from gbfleet.supervisor import Wave, _record_resume_merge

_CFG = ["-c", "user.email=a@b.c", "-c", "user.name=t"]


def _git(repo: Path, *args: str) -> str:
    done = subprocess.run(["git", *args], cwd=repo, capture_output=True, text=True)
    assert done.returncode == 0, done.stderr
    return done.stdout.strip()


def _commit(repo: Path, name: str, text: str, msg: str) -> None:
    (repo / name).write_bytes(text.encode())
    _git(repo, "add", "-A")
    _git(repo, *_CFG, "commit", "-qm", msg)


def _repo(tmp_path: Path) -> Path:
    repo = tmp_path / "r"
    repo.mkdir()
    _git(repo, "init", "-q", "-b", "main")
    _git(repo, "config", "core.autocrlf", "false")
    _git(repo, "config", "user.email", "test@example.invalid")
    _git(repo, "config", "user.name", "Test")
    _commit(repo, "AGENTS.md", "old\n", "base")
    _git(repo, "checkout", "-q", "-b", "gb/w-1")
    _commit(repo, "built", "work\n", "prior attempt")
    _git(repo, "checkout", "-q", "main")
    return repo


class _Client:
    def __init__(self):
        self.posts = []

    def post_observation(self, **payload):
        self.posts.append(payload)
        return {"ok": True}


def test_a_resume_merge_names_the_merge_commit_as_the_head(tmp_path):
    repo = _repo(tmp_path)
    before = _git(repo, "rev-parse", "gb/w-1")
    _commit(repo, "AGENTS.md", "new\n", "main moved")
    tree = wt.resume_bounced(repo, tmp_path / "wt", "gb/w-1", base="main")
    head = _git(repo, "rev-parse", "gb/w-1")
    assert head != before, "precondition: the resume made a merge commit"

    client = _Client()
    _record_resume_merge(Wave(), client, "GRPH-1", tree)

    [post] = client.posts
    assert post["kind"] == "merged_trunk"
    assert post["commit"] == head


def test_a_conflicting_resume_names_no_head(tmp_path):
    """Not merged, so the branch did not move: nothing new to call a head."""
    repo = _repo(tmp_path)
    _git(repo, "checkout", "-q", "gb/w-1")
    _commit(repo, "AGENTS.md", "branch\n", "branch edit")
    _git(repo, "checkout", "-q", "main")
    _commit(repo, "AGENTS.md", "main\n", "main edit")
    tree = wt.resume_bounced(repo, tmp_path / "wt", "gb/w-1", base="main")
    assert tree.behind_conflicts == ["AGENTS.md"]

    client = _Client()
    _record_resume_merge(Wave(), client, "GRPH-1", tree)

    [post] = client.posts
    assert post.get("commit") is None
