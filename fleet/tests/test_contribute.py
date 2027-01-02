"""Preparing a contribution: a branch from the target holding only picked tickets (GRPH-3566, P170).

Sabotage:
(a) skip the never-sent/Graphban file filter -> the prepared branch carries vendor/ and
    .gbfleet-instruction and the absent-files test fails.
(b) leave ticket ids/box links in the preview -> the plain-language test fails.
(c) report no file_versions -> the exact-version read-back test fails.
(d) drop the contribution preparation call from the watcher cycle -> the wiring test fails.
"""
from __future__ import annotations

import subprocess
from pathlib import Path

import pytest

from gbfleet import contribute, upstream_sync, watcher

REPO = "github.com/acme/app"
TARGET = "github.com/upstream/project"


def _run(path: Path, *args: str) -> str:
    done = subprocess.run(
        ["git", "-C", str(path), *args], capture_output=True, text=True, check=True)
    return (done.stdout or "").strip()


def _commit(path: Path, files: dict[str, str], message: str) -> str:
    for name, text in files.items():
        target = path / name
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(text, encoding="utf-8")
        _run(path, "add", "--", name)
    _run(path, "-c", "commit.gpgsign=false", "commit", "-q", "-m", message)
    return _run(path, "rev-parse", "HEAD")


def _repo_with_ticket_commits(tmp_path: Path):
    origin = tmp_path / "origin.git"
    target_bare = tmp_path / "target.git"
    for bare, branch in ((origin, "main"), (target_bare, "trunk")):
        subprocess.run(["git", "init", "--bare", "-q", "-b", branch, str(bare)], check=True)

    target_work = tmp_path / "target-work"
    subprocess.run(["git", "init", "-q", "-b", "trunk", str(target_work)], check=True)
    _run(target_work, "config", "user.email", "test@example.com")
    _run(target_work, "config", "user.name", "Test")
    _run(target_work, "remote", "add", "origin", str(target_bare))
    target_base = _commit(target_work, {"README.md": "upstream\n"}, "Upstream base")
    _run(target_work, "push", "-q", "origin", "HEAD:refs/heads/trunk")

    repo = tmp_path / "repo"
    subprocess.run(["git", "init", "-q", "-b", "main", str(repo)], check=True)
    _run(repo, "config", "user.email", "test@example.com")
    _run(repo, "config", "user.name", "Test")
    _commit(repo, {"README.md": "ours\n"}, "Initial")
    _commit(repo, {"a.py": "a = 1\n"}, "GRPH-1: add alpha")
    _commit(repo, {
        "vendor/lib.txt": "vendored\n",
        ".gbfleet-instruction": "code\n",
        ".cursor/mcp.json": "{}\n",
        "notes.lock": "lock\n",
    }, "GRPH-2: add config")
    _commit(repo, {"b.py": "b = 2\n"}, "GRPH-3: add beta")
    _run(repo, "remote", "add", "origin", str(origin))
    _run(repo, "push", "-q", "origin", "main:refs/heads/main")
    return repo, target_bare, target_work, target_base


def _local_fetch(repo_path, source, target_branch, *, timeout=120.0):
    ref = f"refs/gbfleet/target/test/{target_branch}"
    ok, detail = upstream_sync._fetch_into_repo(
        repo_path, str(source), target_branch, ref, timeout, "target")
    return ok, ref, detail


def _request(**overrides):
    base = {
        "id": "req123",
        "repo": REPO,
        "items": [
            {
                "id": "GRPH-1",
                "title": "GRPH-1: Add alpha",
                "description": "Adds alpha. See [the ticket](http://box.local/tracker?select=GRPH-1).",
            },
            {
                "id": "GRPH-2",
                "title": "GRPH-2: Add config",
                "description": "Adds configuration files, including GRPH-9.",
            },
        ],
        "dependencies": [{"id": "GRPH-9", "title": "Unpicked prerequisite"}],
    }
    base.update(overrides)
    return base


def _setting(**overrides):
    base = {
        "repo": REPO,
        "target_repo": TARGET,
        "target_branch": "trunk",
        "never_sent_paths": ["vendor/", "*.lock"],
    }
    base.update(overrides)
    return base


@pytest.mark.parametrize("path", [
    "vendor/lib.txt", "notes.lock", ".gbfleet-instruction", ".cursor/mcp.json",
    ".graphban/adopt/x/manifest.json", ".mcp.json", ".agents/mcp_config.json",
])
def test_never_sent_and_graphban_files_are_excluded(path):
    assert contribute.is_excluded(path, ["vendor/", "*.lock"])


@pytest.mark.parametrize("path", ["src/a.py", "docs/readme.md", "vendorish/file.txt"])
def test_ordinary_files_are_sent(path):
    assert not contribute.is_excluded(path, ["vendor/", "*.lock"])


def test_prepared_branch_starts_at_target_and_holds_only_picked_tickets(tmp_path, monkeypatch):
    repo, target_bare, target_work, target_base = _repo_with_ticket_commits(tmp_path)
    monkeypatch.setattr(
        upstream_sync, "fetch_target",
        lambda repo_path, target_repo, target_branch, **kw: _local_fetch(
            repo_path, target_bare, target_branch),
    )
    # The upstream branch moves after the base commit; the prepared branch starts there.
    _run(target_work, "checkout", "-q", "trunk")
    _commit(target_work, {"upstream-new.txt": "new\n"}, "Upstream moved")
    _run(target_work, "push", "-q", "origin", "HEAD:refs/heads/trunk")
    moved_base = _run(target_work, "rev-parse", "HEAD")
    assert moved_base != target_base

    preview = contribute.build_preview(
        repo, _request(), _setting(), integration_branch="main",
        box_url="http://box.local")

    branch = preview["branch"]
    # The prepared branch starts at the target branch's current commit.
    first = _run(repo, "rev-list", "--reverse", f"{moved_base}..{branch}").splitlines()[0]
    assert _run(repo, "rev-parse", f"{first}^") == moved_base
    assert preview["target_commit"] == moved_base
    changed = _run(repo, "diff", "--name-only", f"{moved_base}..{branch}").splitlines()
    assert changed == ["a.py"]
    assert _run(repo, "rev-parse", f"{branch}:a.py") == preview["file_versions"]["a.py"]
    assert preview["files"] == [{"path": "a.py", "additions": 1, "deletions": 0}]
    assert preview["size"] == 1
    # Never-sent paths and Graphban's own files are absent, and unpicked work is absent.
    for absent in ("vendor/lib.txt", ".gbfleet-instruction", ".cursor/mcp.json",
                   "notes.lock", "b.py"):
        done = subprocess.run(
            ["git", "-C", str(repo), "cat-file", "-e", f"{branch}:{absent}"],
            capture_output=True, text=True)
        assert done.returncode != 0, absent


def test_preview_is_plain_and_names_unpicked_dependencies(tmp_path, monkeypatch):
    repo, target_bare, _target_work, _target_base = _repo_with_ticket_commits(tmp_path)
    monkeypatch.setattr(
        upstream_sync, "fetch_target",
        lambda repo_path, target_repo, target_branch, **kw: _local_fetch(
            repo_path, target_bare, target_branch),
    )
    preview = contribute.build_preview(
        repo, _request(), _setting(), integration_branch="main",
        box_url="http://box.local")
    assert "GRPH-1" not in preview["title"]
    assert "GRPH-2" not in preview["title"]
    assert "Add alpha" in preview["title"]
    assert "GRPH-1" not in preview["description"]
    assert "GRPH-9" not in preview["description"]
    assert "http://box.local" not in preview["description"]
    assert "[the ticket]" not in preview["description"]
    assert "Adds alpha." in preview["description"]
    assert preview["dependencies"] == [{"id": "GRPH-9", "title": "Unpicked prerequisite"}]


def test_prepare_pending_reports_the_preview_and_file_versions(tmp_path, monkeypatch):
    repo, target_bare, _target_work, _target_base = _repo_with_ticket_commits(tmp_path)
    monkeypatch.setattr(upstream_sync, "local_origin", lambda _repo: REPO)
    monkeypatch.setattr(upstream_sync, "integration_branch_for", lambda _client, _repo: "main")
    monkeypatch.setattr(
        upstream_sync, "fetch_target",
        lambda repo_path, target_repo, target_branch, **kw: _local_fetch(
            repo_path, target_bare, target_branch),
    )
    posted: list[dict] = []

    class Client:
        project_id = "core"
        base_url = "http://box.local"

        def get_contribution_requests(self, project, *, repo=None, status=None):
            assert (project, repo, status) == ("core", REPO, "requested")
            return {"requests": [_request()]}

        def get_contributions(self, project, *, repo=None):
            assert project == "core"
            return {"contributions": [_setting()]}

        def post_contribution_preview(self, **payload):
            posted.append(payload)
            return {"id": payload["request_id"], "status": "prepared"}

    prepared = contribute.prepare_pending(
        Client(), repo=repo, project_id="", log=lambda _line: None)
    assert prepared == ["req123"]
    assert len(posted) == 1
    payload = posted[0]
    assert payload["request_id"] == "req123"
    assert payload["repo"] == REPO
    assert payload["files"] == [{"path": "a.py", "additions": 1, "deletions": 0}]
    assert payload["size"] == 1
    assert "GRPH-1" not in payload["title"]
    assert payload["dependencies"] == [{"id": "GRPH-9", "title": "Unpicked prerequisite"}]
    blob = _run(repo, "rev-parse", f"refs/heads/{payload['branch']}:a.py")
    assert payload["file_versions"] == {"a.py": blob}


def test_the_watcher_cycle_prepares_contributions(monkeypatch, tmp_path):
    calls: list[dict] = []

    def prepare_pending(client, **kwargs):
        calls.append(kwargs)
        return ["req123"]

    monkeypatch.setattr(watcher.contribute, "prepare_pending", prepare_pending)
    monkeypatch.setattr(upstream_sync, "notice_targets", lambda *a, **kw: [])
    saved = watcher.target_report_cycle(
        object(), repo=tmp_path, event=watcher.TARGET_MOVED, log=lambda _line: None)
    assert saved is None
    assert calls and calls[0]["repo"] == tmp_path
