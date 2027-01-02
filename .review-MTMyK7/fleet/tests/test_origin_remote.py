"""GRPH-2871: a `cursor.com` remote is Cursor Origin — GitHub's rollup never attests its head.

The `gh` guard itself is GRPH-2872's (`test_origin_no_gh.py`); this pins the CI half.
"""
from __future__ import annotations

import subprocess

from gbfleet import until_review


def _repo(tmp_path, url: str):
    repo = tmp_path / "r"
    repo.mkdir()
    subprocess.run(["git", "init", "-q", str(repo)], check=True)
    subprocess.run(["git", "-C", str(repo), "remote", "add", "origin", url], check=True)
    return repo


def test_github_rollup_does_not_decide_ci_for_a_cursor_head(tmp_path):
    repo = _repo(tmp_path, "https://cursor.com/codebase/acme/app")
    state, detail = until_review.ledger_ci({"id": "X-1", "evidence": []}, "a" * 40, repo=repo)
    assert state == "waiting"
    assert "Cursor Origin" in detail


def test_a_github_remote_still_reads_its_rollup(tmp_path):
    plain = _repo(tmp_path, "https://github.com/acme/app")
    assert until_review.ledger_ci({"id": "X-1", "evidence": []}, "a" * 40, repo=plain) == ("", "")
