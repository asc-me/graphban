"""GRPH-3612 — the group trial reads a real search_items row, not a hand-made one.

`item_dict` / `search_items` fields=full serve neither `pr` nor `head_commit`. A trial
that looks for those fields never forms a group on a live drain.
"""
from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

from tests.test_delegation import (  # noqa: F401 — fixtures
    _mcp, _ok, _stored, db, key, proj)


def _git(repo: Path, *args: str) -> str:
    return subprocess.run(["git", *args], cwd=str(repo), capture_output=True, text=True,
                          check=True).stdout.strip()


def _repo(root: Path) -> Path:
    root.mkdir(parents=True, exist_ok=True)
    _git(root, "init", "-q", "-b", "main")
    _git(root, "config", "user.email", "test@example.invalid")
    _git(root, "config", "user.name", "Test")
    (root / "README.md").write_text("x\n", encoding="utf-8")
    _git(root, "add", "README.md")
    _git(root, "commit", "-qm", "first")
    return root


def _pr(repo: Path, name: str, files: dict, base: str) -> str:
    here = _git(repo, "rev-parse", "--abbrev-ref", "HEAD")
    _git(repo, "checkout", "-q", "-b", name, base)
    for path, text in files.items():
        (repo / path).write_text(text, encoding="utf-8")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-qm", name)
    sha = _git(repo, "rev-parse", "HEAD")
    _git(repo, "update-ref", f"refs/remotes/origin/{name}", sha)
    _git(repo, "checkout", "-q", here)
    return sha


def _signed_off(db, item_id: str, *, branch: str, head: str, pr: str) -> None:
    row = _stored(db, item_id)
    row.status = "done"
    row.reviewed_by = "reviewer-1"
    row.branch = branch
    row.head_commit = head
    row.github_url = pr
    row.evidence = [
        {"kind": "url", "detail": "draft PR opened by gbfleet", "url": pr},
        {"kind": "attestation", "adapter": "fleet.sign_off", "commit": head,
         "predicates": [{"name": "independent_review", "passed": True, "detail": "ok"}]},
        {"kind": "attestation", "adapter": "github-actions", "commit": "c" * 40,
         "predicates": [{"name": "suite_green", "passed": True, "detail": "ok"}]},
    ]
    db.commit()


class _Planner:
    def __init__(self, rows):
        self.rows = rows

    def call(self, name, **kw):
        return {"results": self.rows}


def test_a_real_search_items_row_dispatches_a_group(
        client, key, proj, db, tmp_path, monkeypatch):
    src = Path(__file__).resolve().parents[2] / "fleet" / "src"
    if str(src) not in sys.path:
        sys.path.insert(0, str(src))
    from gbfleet import until_merge as um

    repo = _repo(tmp_path / "repo")
    base = _git(repo, "rev-parse", "HEAD")
    h1 = _pr(repo, "pr/one", {"one.txt": "1\n"}, base)
    h2 = _pr(repo, "pr/two", {"two.txt": "2\n"}, base)

    a = _ok(_mcp(client, key, "create_item", {
        "title": "trial-a", "status": "next", "touchpoints": ["one.txt"],
        "kind": "feature"}))["id"]
    b = _ok(_mcp(client, key, "create_item", {
        "title": "trial-b", "status": "next", "touchpoints": ["two.txt"],
        "kind": "feature"}))["id"]
    _signed_off(db, a, branch="pr/one", head=h1,
                pr="https://github.com/asc-me/graphban/pull/11")
    _signed_off(db, b, branch="pr/two", head=h2,
                pr="https://github.com/asc-me/graphban/pull/12")

    page = _ok(_mcp(client, key, "search_items", {
        "query": "", "status": "done", "fields": "full", "limit": 50}))
    rows = [r for r in page["results"] if r["id"] in {a, b}]
    assert len(rows) == 2
    for row in rows:
        assert "pr" not in row
        assert "head_commit" not in row
        assert "head" not in row
        assert "commit" not in row
        assert row.get("evidence")
        assert row.get("depends_on") == []

    monkeypatch.setenv("GB_GROUP_TRIAL", "1")
    ran = []
    state = tmp_path / "state"
    state.mkdir()
    got = um.trial_cycle(
        _Planner(rows), repo, base, prd=None, line=None,
        drain=type("D", (), {"owns": staticmethod(lambda r: r.get("id") in {a, b}),
                             "scopes": []})(),
        rows=rows, state=state, required_waiting=False, free_runners=12,
        background=False, verify=lambda c: ran.append(c) or True)
    stored = json.loads((state / "group-trial.json").read_text(encoding="utf-8"))
    assert got["started"] == 1, (got, stored.get("dropped"))
    assert ran
    assert stored["results"] and set(stored["results"][0]["group"]) == {a, b}

    # A push after sign-off: origin head differs, so that task is left out.
    here = _git(repo, "rev-parse", "--abbrev-ref", "HEAD")
    _git(repo, "checkout", "-q", "pr/one")
    (repo / "one.txt").write_text("after\n", encoding="utf-8")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-qm", "after sign-off")
    moved = _git(repo, "rev-parse", "HEAD")
    _git(repo, "checkout", "-q", here)
    _git(repo, "update-ref", "refs/remotes/origin/pr/one", moved)
    ran.clear()
    got = um.trial_cycle(
        _Planner(rows), repo, base, prd=None, line=None,
        drain=type("D", (), {"owns": staticmethod(lambda r: r.get("id") in {a, b}),
                             "scopes": []})(),
        rows=rows, state=state, required_waiting=False, free_runners=12,
        background=False, verify=lambda c: ran.append(c) or True)
    stored = json.loads((state / "group-trial.json").read_text(encoding="utf-8"))
    assert got["started"] == 0 and ran == []
    assert stored["dropped"][a] == "origin head differs"
