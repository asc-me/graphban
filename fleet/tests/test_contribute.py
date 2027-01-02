"""Preparing a contribution: a branch from the target holding only picked tickets (GRPH-3566, P170).

Sabotage:
(a) skip the never-sent/Graphban file filter -> the prepared branch carries vendor/ and
    .gbfleet-instruction and the absent-files test fails.
(b) leave ticket ids/box links in the preview -> the plain-language test fails.
(c) report no file_versions -> the exact-version read-back test fails.
(d) drop the contribution preparation call from the watcher cycle -> the wiring test fails.
"""
from __future__ import annotations

import importlib.util
import json
import os
import subprocess
from pathlib import Path

import httpx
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
        "method": "fork",
        "target_repo": TARGET,
        "target_branch": "trunk",
        "never_sent_paths": ["vendor/", "*.lock"],
    }
    base.update(overrides)
    return base


@pytest.mark.parametrize("path", [
    "vendor/lib.txt", "notes.lock", ".gbfleet-instruction", ".cursor/mcp.json",
    ".graphban/adopt/x/manifest.json", ".mcp.json", ".agents/mcp_config.json",
    ".gbagent.toml", ".claude/settings.local.json",
    ".claude/skills/graphban-work/SKILL.md", ".agents/skills/watch-wave/SKILL.md",
    ".codex/skills/graphban-review/SKILL.md", ".cursor/skills/graphban-orient/SKILL.md",
    ".grok/skills/graphban-prd/SKILL.md",
    ".claude/agents/gb-implementer.md", ".cursor/agents/gb-planner.md",
    ".codex/agents/gb-scout.toml", ".cursor/agents/README.md",
    ".cursor/rules/graphban.mdc", ".cursor/hooks.json",
    ".grok/hooks/graphban-claim-manifest.json",
    ".cursor/plugins/graphban/skills/why-graphban/SKILL.md",
])
def test_never_sent_and_graphban_files_are_excluded(path):
    assert contribute.is_excluded(path, ["vendor/", "*.lock"])


@pytest.mark.parametrize("path", [
    "src/a.py", "docs/readme.md", "vendorish/file.txt",
    ".claude/skills/my-project-skill/SKILL.md",
    ".claude/agents/my-agent.md", ".cursor/rules/project.mdc",
])
def test_ordinary_files_are_sent(path):
    assert not contribute.is_excluded(path, ["vendor/", "*.lock"])


def test_every_path_graphban_installers_write_is_excluded():
    """A new path an installer starts writing fails here until the exclusion list knows it."""
    root = Path(__file__).resolve().parents[2]
    manifest = json.loads(
        (root / "backend" / "scripts" / "gban_playbooks.json").read_text(encoding="utf-8"))
    paths: list[str] = []
    for entry in manifest["files"]:
        rel = entry["path"]
        paths.append(rel)
        if entry.get("kind") == "skill" and rel.startswith(".claude/skills/"):
            tail = rel[len(".claude/skills/"):]
            for base in (".claude/skills", ".agents/skills", ".codex/skills",
                         ".cursor/skills", ".grok/skills"):
                paths.append(f"{base}/{tail}")
    for skill in (root / "cli" / "src" / "gban" / "skills").glob("*/SKILL.md"):
        for base in (".claude/skills", ".agents/skills"):
            paths.append(f"{base}/{skill.parent.name}/SKILL.md")
    spec = importlib.util.spec_from_file_location(
        "gen_subagents_for_contribute_test", root / "scripts" / "gen_subagents.py")
    generator = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(generator)
    paths.extend(generator.render_files().keys())
    paths.append(".claude/settings.local.json")
    assert paths
    missed = sorted(path for path in set(paths)
                    if not contribute.is_excluded(path, []))
    assert not missed, f"Graphban installer paths not excluded from a contribution: {missed}"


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


def test_ignored_submodules_are_filtered_and_the_tree_matches_the_preview(tmp_path, monkeypatch):
    repo, target_bare, _, target_base = _repo_with_ticket_commits(tmp_path)
    _use_target(monkeypatch, target_bare)
    _run(repo, "config", "diff.ignoreSubmodules", "all")
    gitlink = _run(repo, "rev-parse", "HEAD")
    for path in ("vendor/lib", "public/lib"):
        _run(repo, "update-index", "--add", "--cacheinfo", f"160000,{gitlink},{path}")
    _commit(repo, {"ok.txt": "ok\n"}, "GRPH-4: add libraries")
    _push_main(repo)

    preview = contribute.build_preview(
        repo, _request(items=[{"id": "GRPH-4", "title": "Add libraries"}]),
        _setting(), integration_branch="main")

    branch = preview["branch"]
    assert _run(repo, "ls-tree", "-r", "--name-only", branch).splitlines() == [
        "README.md", "ok.txt", "public/lib"]
    assert _run(repo, "ls-tree", "-r", branch, "public/lib") == (
        f"160000 commit {gitlink}\tpublic/lib")
    changed = _run(repo, "diff", "--ignore-submodules=none", "--name-only",
                   target_base, branch).splitlines()
    assert [entry["path"] for entry in preview["files"]] == changed
    assert preview["file_versions"] == {
        path: _run(repo, "rev-parse", f"{branch}:{path}") for path in changed
    }


def test_preview_json_preserves_raw_bytes_and_literal_escapes(tmp_path):
    repo, target_bare, _, target = _repo_with_ticket_commits(tmp_path)
    _local_fetch(repo, target_bare, "trunk")
    paths = [b"bad\xff", rb"bad\xff"]
    blobs = [_run(repo, "rev-parse", f"HEAD:{name}") for name in ("a.py", "b.py")]
    entries = b"".join(
        b"100644 blob " + blob.encode() + b"\t" + path + b"\0"
        for path, blob in zip(paths, blobs, strict=True)
    )
    tree = subprocess.run(
        ["git", "mktree", "-z"], cwd=repo, input=entries, capture_output=True, check=True
    ).stdout.decode().strip()
    request = httpx.Request("POST", "http://box.local/preview", json={
        "files": contribute._numstat(repo, target, tree),
        "file_versions": contribute._tree_versions(repo, target, tree, []),
    })
    payload = json.loads(request.content)
    assert payload["file_versions"] == {
        "README.md": "deleted", r"bad\xff": blobs[0], r"bad\\xff": blobs[1],
    }
    assert {entry["path"] for entry in payload["files"]} == set(payload["file_versions"])


def test_an_unfiltered_tree_is_rejected_before_naming_the_branch(tmp_path, monkeypatch):
    repo, target_bare, _, _ = _repo_with_ticket_commits(tmp_path)
    _use_target(monkeypatch, target_bare)
    monkeypatch.setattr(contribute, "_restore_excluded", lambda *args: None)
    with pytest.raises(contribute.ContributeError, match="could not leave .* out"):
        contribute.build_preview(repo, _request(), _setting(), integration_branch="main")
    assert not _run(repo, "branch", "--list", contribute.branch_name(_request()["id"]))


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
    assert payload["commit"] == _run(repo, "rev-parse", f"refs/heads/{payload['branch']}")
    assert payload["target_repo"] == TARGET
    assert payload["target_branch"] == "trunk"
    blob = _run(repo, "rev-parse", f"refs/heads/{payload['branch']}:a.py")
    assert payload["file_versions"] == {"a.py": blob}


def test_the_watcher_cycle_prepares_and_opens_contributions(monkeypatch, tmp_path):
    calls: list[dict] = []
    opened: list[dict] = []

    def prepare_pending(client, **kwargs):
        calls.append(kwargs)
        return ["req123"]

    def open_approved(client, **kwargs):
        opened.append(kwargs)
        return ["req456"]

    monkeypatch.setattr(watcher.contribute, "prepare_pending", prepare_pending)
    monkeypatch.setattr(watcher.contribute, "open_approved", open_approved)
    monkeypatch.setattr(upstream_sync, "notice_targets", lambda *a, **kw: [])
    saved = watcher.target_report_cycle(
        object(), repo=tmp_path, event=watcher.TARGET_MOVED, log=lambda _line: None)
    assert saved is None
    assert calls and calls[0]["repo"] == tmp_path
    assert opened and opened[0]["repo"] == tmp_path


def _simple_repos(tmp_path: Path, target_files: dict[str, str] | None = None):
    origin = tmp_path / "simple-origin.git"
    target_bare = tmp_path / "simple-target.git"
    for bare, branch in ((origin, "main"), (target_bare, "trunk")):
        subprocess.run(["git", "init", "--bare", "-q", "-b", branch, str(bare)], check=True)
    target_work = tmp_path / "simple-target-work"
    subprocess.run(["git", "init", "-q", "-b", "trunk", str(target_work)], check=True)
    _run(target_work, "config", "user.email", "test@example.com")
    _run(target_work, "config", "user.name", "Test")
    _run(target_work, "remote", "add", "origin", str(target_bare))
    target_base = _commit(target_work, target_files or {"README.md": "upstream\n"},
                          "Upstream base")
    _run(target_work, "push", "-q", "origin", "HEAD:refs/heads/trunk")
    repo = tmp_path / "simple-repo"
    subprocess.run(["git", "init", "-q", "-b", "main", str(repo)], check=True)
    _run(repo, "config", "user.email", "test@example.com")
    _run(repo, "config", "user.name", "Test")
    _commit(repo, {"README.md": "ours\n"}, "Initial")
    _run(repo, "remote", "add", "origin", str(origin))
    return repo, target_bare, target_work, target_base


def _push_main(repo: Path) -> None:
    _run(repo, "push", "-q", "origin", "main:refs/heads/main")


def _use_target(monkeypatch, target_bare: Path) -> None:
    monkeypatch.setattr(
        upstream_sync, "fetch_target",
        lambda repo_path, target_repo, target_branch, **kw: _local_fetch(
            repo_path, target_bare, target_branch),
    )


def test_prepared_branch_is_one_commit_with_no_private_content_ticket_id_or_token(
    tmp_path, monkeypatch,
):
    repo, target_bare, _target_work, target_base = _simple_repos(tmp_path)
    _commit(repo, {
        "feature.py": "ok = 1\n",
        "vendor/secret.txt": "PRIVATE-CONTENT-XYZ\n",
        ".mcp.json": '{"token": "SECRET-TOKEN-42"}\n',
    }, "UNB-1: Add feature see http://box.local/session/abc123")
    _push_main(repo)
    _use_target(monkeypatch, target_bare)
    request = _request(
        items=[{"id": "UNB-1", "title": "UNB-1: Add feature",
                "description": "Adds the feature. Refers to UNB-1."}],
        dependencies=[],
    )
    preview = contribute.build_preview(
        repo, request, _setting(never_sent_paths=["vendor/"]),
        integration_branch="main", box_url="http://box.local")

    branch = preview["branch"]
    history = _run(repo, "log", "-p", f"{target_base}..{branch}")
    assert "PRIVATE-CONTENT-XYZ" not in history
    assert "SECRET-TOKEN-42" not in history
    assert "UNB-1" not in history
    assert "session/abc123" not in history
    assert _run(repo, "rev-list", "--count", f"{target_base}..{branch}") == "1"
    assert _run(repo, "rev-parse", f"{branch}^") == target_base
    assert _run(repo, "diff", "--name-only", f"{target_base}..{branch}") == "feature.py"
    message = _run(repo, "log", "-1", "--format=%B", branch)
    assert "Add feature" in message
    assert "UNB-1" not in message


def test_only_picked_ticket_commits_are_replayed_and_recorded_merge_commit_wins(
    tmp_path, monkeypatch,
):
    repo, target_bare, _target_work, _target_base = _simple_repos(tmp_path)
    _commit(repo, {"one.py": "1\n"}, "UNB-1: Add one")
    _commit(repo, {"two.py": "2\n"}, "UNB-2: builds on UNB-1")
    _commit(repo, {"other.txt": "unpicked\n"}, "UNB-4: follow up on one (UNB-1)")
    _commit(repo, {"three.py": "3\n"}, "Add three (UNB-1) (#12)")
    _commit(repo, {"noise.py": "noise\n"}, "UNB-5: an older subject for the same key")
    recorded = _commit(repo, {"recorded.py": "ok\n"}, "Landed work for UNB-5")
    _push_main(repo)
    _use_target(monkeypatch, target_bare)

    preview = contribute.build_preview(
        repo, _request(items=[{"id": "UNB-1", "title": "UNB-1: Add one",
                               "description": "Adds one."}], dependencies=[]),
        _setting(), integration_branch="main", box_url="http://box.local")
    changed = _run(
        repo, "diff", "--name-only", f"{preview['target_commit']}..{preview['branch']}"
    ).splitlines()
    assert changed == ["one.py", "three.py"]
    assert "two.py" not in changed

    recorded_preview = contribute.build_preview(
        repo, _request(items=[{
            "id": "UNB-5", "title": "UNB-5: Recorded", "description": "",
            "merge_commit": recorded,
        }], dependencies=[]),
        _setting(), integration_branch="main", box_url="http://box.local")
    recorded_changed = _run(
        repo, "diff", "--name-only",
        f"{recorded_preview['target_commit']}..{recorded_preview['branch']}",
    ).splitlines()
    assert recorded_changed == ["recorded.py"]


def test_a_merge_commit_is_replayed_with_its_first_parent(tmp_path, monkeypatch):
    repo, target_bare, _target_work, _target_base = _simple_repos(tmp_path)
    _run(repo, "checkout", "-q", "-b", "feature")
    _commit(repo, {"merged.py": "merged\n"}, "UNB-1: Feature branch commit")
    _run(repo, "checkout", "-q", "main")
    _run(repo, "merge", "--no-ff", "-q", "-m", "Merge feature (UNB-1)", "feature")
    merge_sha = _run(repo, "rev-parse", "HEAD")
    _push_main(repo)
    _use_target(monkeypatch, target_bare)

    for extra in ({"merge_commit": merge_sha}, {}):
        item = {"id": "UNB-1", "title": "UNB-1: Feature", "description": ""}
        item.update(extra)
        preview = contribute.build_preview(
            repo, _request(items=[item], dependencies=[]), _setting(),
            integration_branch="main", box_url="http://box.local")
        changed = _run(
            repo, "diff", "--name-only", f"{preview['target_commit']}..{preview['branch']}"
        ).splitlines()
        assert changed == ["merged.py"]


def test_a_conflict_only_in_a_never_sent_path_is_resolved_to_the_target(
    tmp_path, monkeypatch,
):
    repo, target_bare, target_work, _target_base = _simple_repos(
        tmp_path, {"README.md": "upstream\n", "vendor/lib.txt": "base\n"})
    _commit(repo, {"vendor/lib.txt": "base\n"}, "Add vendor base")
    _commit(repo, {"vendor/lib.txt": "ours\n", "feature.py": "ok\n"},
            "UNB-1: Touch vendor and feature")
    _push_main(repo)
    _commit(target_work, {"vendor/lib.txt": "target\n"}, "Move vendor upstream")
    _run(target_work, "push", "-q", "origin", "HEAD:refs/heads/trunk")
    _use_target(monkeypatch, target_bare)

    preview = contribute.build_preview(
        repo, _request(items=[{"id": "UNB-1", "title": "UNB-1: Touch vendor",
                               "description": "Adds feature."}], dependencies=[]),
        _setting(never_sent_paths=["vendor/"]), integration_branch="main",
        box_url="http://box.local")
    changed = _run(
        repo, "diff", "--name-only", f"{preview['target_commit']}..{preview['branch']}"
    ).splitlines()
    assert changed == ["feature.py"]
    assert _run(repo, "show", f"{preview['branch']}:vendor/lib.txt") == "target"


def test_a_conflict_names_the_unpicked_ticket_and_the_watcher_reports_failure(
    tmp_path, monkeypatch,
):
    repo, target_bare, target_work, _target_base = _simple_repos(
        tmp_path, {"README.md": "upstream\n", "a.py": "base\n"})
    _commit(repo, {"a.py": "base\n"}, "Add base file")
    _commit(repo, {"a.py": "one\n"}, "UNB-1: Add one")
    _commit(repo, {"a.py": "two\n"}, "UNB-2: Another change")
    _push_main(repo)
    _commit(target_work, {"a.py": "target\n"}, "Move a upstream")
    _run(target_work, "push", "-q", "origin", "HEAD:refs/heads/trunk")
    _use_target(monkeypatch, target_bare)
    request = _request(
        items=[{"id": "UNB-1", "title": "UNB-1: Add one", "description": "Adds one."}],
        dependencies=[])
    with pytest.raises(contribute.ContributeError) as exc:
        contribute.build_preview(
            repo, request, _setting(), integration_branch="main",
            box_url="http://box.local")
    assert "a.py" in str(exc.value)
    assert "UNB-2" in str(exc.value)
    assert "not picked" in str(exc.value)

    monkeypatch.setattr(upstream_sync, "local_origin", lambda _repo: REPO)
    monkeypatch.setattr(upstream_sync, "integration_branch_for", lambda _client, _repo: "main")
    failures: list[dict] = []

    class Client:
        project_id = "core"
        base_url = "http://box.local"

        def get_contribution_requests(self, project, *, repo=None, status=None):
            return {"requests": [dict(request, id="req-fail")]}

        def get_contributions(self, project, *, repo=None):
            return {"contributions": [_setting()]}

        def post_contribution_preview(self, **payload):
            raise AssertionError("preview should not be posted for a conflict")

        def post_contribution_failure(self, **payload):
            failures.append(payload)
            return {"id": payload["request_id"], "status": "failed"}

    prepared = contribute.prepare_pending(
        Client(), repo=repo, project_id="", log=lambda _line: None)
    assert prepared == []
    assert len(failures) == 1
    assert failures[0]["request_id"] == "req-fail"
    assert failures[0]["repo"] == REPO
    assert "a.py" in failures[0]["reason"] and "UNB-2" in failures[0]["reason"]


def test_filtering_everything_out_fails_with_nothing_to_send(tmp_path, monkeypatch):
    repo, target_bare, _target_work, _target_base = _simple_repos(tmp_path)
    _commit(repo, {"vendor/only.txt": "secret\n"}, "UNB-1: Only vendor")
    _push_main(repo)
    _use_target(monkeypatch, target_bare)
    with pytest.raises(contribute.ContributeError, match="nothing to send"):
        contribute.build_preview(
            repo, _request(items=[{"id": "UNB-1", "title": "UNB-1: Only vendor",
                                   "description": ""}], dependencies=[]),
            _setting(never_sent_paths=["vendor/"]), integration_branch="main",
            box_url="http://box.local")


def test_plain_text_has_no_ids_links_or_internal_context_and_keeps_utf8_and_hashes():
    description = (
        "First line about GRPH-1 and OTHER-22.\n"
        "Supports UTF-8 and hashes with SHA-256.\n"
        "See [the ticket](http://box.local/items/OTHER-22) and "
        "https://graphban.internal/p/OTHER/tracker?x=1 and [docs](https://example.com/doc).\n"
        "Also http://box.local:8000/tracker?select=GRPH-1.\n"
        "## Acceptance\n"
        "- GRPH-1 works.\n"
        "## Context from GRPH-P170\n"
        "Copied from GRPH-P170 at v1.0.\n"
    )
    text = contribute.plain_text(
        description, keys=["GRPH-1"], box_url="http://box.local",
        project_tags=["GRPH", "OTHER"], box_names=["https://graphban.internal"])
    for absent in ("GRPH-1", "OTHER-22", "box.local", "graphban.internal",
                   "/items/", "/p/OTHER", "## Acceptance", "Context from",
                   "Copied from"):
        assert absent not in text, absent
    assert "UTF-8" in text and "SHA-256" in text
    assert "https://example.com/doc" in text
    title = contribute.preview_title(
        [{"id": "UNB-1", "title": "UNB-1: Show list"}], project_tags=["UNB"])
    assert title == "Show list"


def test_prepared_commit_uses_the_checkouts_identity_not_the_targets(tmp_path, monkeypatch):
    repo, target_bare, target_work, _target_base = _simple_repos(tmp_path)
    _run(target_work, "config", "user.name", "Target Owner")
    _run(target_work, "config", "user.email", "target@example.com")
    _commit(target_work, {"upstream.txt": "upstream\n"}, "Move upstream")
    _run(target_work, "push", "-q", "origin", "HEAD:refs/heads/trunk")
    _run(repo, "config", "user.name", "Checkout Dev")
    _run(repo, "config", "user.email", "dev@example.com")
    _commit(repo, {"feature.py": "ok = 1\n"}, "UNB-1: Add feature")
    _push_main(repo)
    _use_target(monkeypatch, target_bare)

    preview = contribute.build_preview(
        repo, _request(items=[{"id": "UNB-1", "title": "UNB-1: Add feature",
                               "description": "Adds it."}], dependencies=[]),
        _setting(), integration_branch="main", box_url="http://box.local")
    branch = preview["branch"]
    assert _run(repo, "log", "-1", "--format=%an <%ae>", branch) == (
        "Checkout Dev <dev@example.com>")
    assert _run(repo, "log", "-1", "--format=%cn <%ce>", branch) == (
        "Checkout Dev <dev@example.com>")
    assert _run(repo, "log", "-1", "--format=%an <%ae>", preview["target_commit"]) == (
        "Target Owner <target@example.com>")


def test_a_checkout_with_no_git_identity_fails_with_a_plain_reason(tmp_path, monkeypatch):
    repo, target_bare, _target_work, _target_base = _simple_repos(tmp_path)
    _commit(repo, {"feature.py": "ok = 1\n"}, "UNB-1: Add feature")
    _push_main(repo)
    _use_target(monkeypatch, target_bare)
    _run(repo, "config", "--unset", "user.name")
    _run(repo, "config", "--unset", "user.email")
    for var in ("GIT_AUTHOR_NAME", "GIT_AUTHOR_EMAIL", "GIT_COMMITTER_NAME",
                "GIT_COMMITTER_EMAIL", "EMAIL"):
        monkeypatch.delenv(var, raising=False)
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", os.devnull)
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")
    monkeypatch.setenv("HOME", str(tmp_path / "nohome"))
    # A CI host's passwd/hostname gives `git var` an auto-detected identity when no
    # config is set, while this laptop's fails. Make the auto-detect succeed unless
    # the code explicitly asks git to refuse it, so the test fails on every host.
    real_git = contribute._git

    def git_with_host_autodetect(path, *args, env=None, timeout=120.0):
        if "var" in args and "user.useConfigOnly=true" not in args:
            return subprocess.CompletedProcess(
                ["git", *args], 0,
                stdout="Runner <runner@host.invalid> 1700000000 +0000\n", stderr="")
        return real_git(path, *args, env=env, timeout=timeout)

    monkeypatch.setattr(contribute, "_git", git_with_host_autodetect)

    with pytest.raises(contribute.ContributeError) as exc:
        contribute.build_preview(
            repo, _request(items=[{"id": "UNB-1", "title": "UNB-1: Add feature",
                                   "description": "Adds it."}], dependencies=[]),
            _setting(), integration_branch="main", box_url="http://box.local")
    assert "no git identity set" in str(exc.value)


def test_preview_cleans_server_text_against_the_watchers_own_box_url(tmp_path, monkeypatch):
    repo, target_bare, _target_work, _target_base = _simple_repos(tmp_path)
    _commit(repo, {"feature.py": "ok = 1\n"}, "UNB-1: Add feature")
    _push_main(repo)
    _use_target(monkeypatch, target_bare)
    description = (
        "See http://ubuntu-srv:8080/items/7 and "
        "http://ubuntu-srv:8080/p/UNB/x now."
    )
    preview = contribute.build_preview(
        repo, _request(items=[{
            "id": "UNB-1",
            "title": "UNB-1: Show list",
            "description": "Original description.",
            "plain_title": "Show list at http://ubuntu-srv:8080/items/7",
            "plain_description": description,
        }], dependencies=[]),
        _setting(), integration_branch="main", box_url="http://ubuntu-srv:8080")
    assert "ubuntu-srv" not in preview["title"]
    assert "ubuntu-srv" not in preview["description"]
    message = _run(repo, "log", "-1", "--format=%B", preview["branch"])
    assert "ubuntu-srv" not in message
    assert "See" in preview["description"] and "now." in preview["description"]


def test_plain_text_keeps_nested_list_indentation():
    text = "Intro\n  - nested\n    - deeper\n"
    cleaned = contribute.plain_text(text)
    assert "  - nested" in cleaned
    assert "    - deeper" in cleaned
    assert contribute._tidy("  - nested  \n") == "  - nested\n"


def test_preview_keeps_an_android_link_and_code_indentation(tmp_path, monkeypatch):
    repo, target_bare, _target_work, _target_base = _simple_repos(tmp_path)
    _commit(repo, {"feature.py": "ok = 1\n"}, "UNB-1: Add feature")
    _push_main(repo)
    _use_target(monkeypatch, target_bare)
    description = (
        "See [the guide](https://developer.android.com/p/guide) and UNB-1.\n\n"
        "```yaml\n"
        "  b: 2\n"
        "```\n"
    )
    preview = contribute.build_preview(
        repo, _request(items=[{"id": "UNB-1", "title": "UNB-1: Add feature",
                               "description": description}], dependencies=[]),
        _setting(), integration_branch="main", box_url="http://box.local")
    assert "https://developer.android.com/p/guide" in preview["description"]
    assert "  b: 2" in preview["description"]
    assert "UNB-1" not in preview["description"]



# ---- Sending to the target: the watcher opens only the approved preview (GRPH-3567, P170) ----


def _approved_request(preview: dict, request_id: str = "req123") -> dict:
    preview["preview_id"] = "a" * 64
    return {
        "id": request_id,
        "repo": REPO,
        "status": "prepared",
        "target_repo": TARGET,
        "target_branch": "trunk",
        "preview": preview,
        "approved": True,
        "approval": {
            "preview_id": preview["preview_id"],
            "by": "u_person",
            "at": "2027-01-02T12:00:00+00:00",
            "branch": preview["branch"],
            "commit": preview["commit"],
            "target_commit": preview["target_commit"],
            "title": preview["title"],
            "description": preview["description"],
            "target_repo": TARGET,
            "target_branch": "trunk",
        },
    }


class _OpenClient:
    def __init__(self, requests: list[dict], settings: list[dict]):
        self.requests = requests
        self.settings = settings
        self.posted: list[dict] = []
        self.problems: list[dict] = []

    project_id = "core"
    base_url = "http://box.local"

    def get_contribution_requests(self, project, *, repo=None, status=None):
        assert (project, repo, status) == ("core", REPO, "prepared")
        return {"requests": self.requests}

    def get_contributions(self, project, *, repo=None):
        assert project == "core"
        return {"contributions": self.settings}

    def post_contribution_opened(self, **payload):
        self.posted.append(payload)
        return {"id": payload["request_id"], "status": "opened"}

    def post_contribution_opening_problem(self, **payload):
        self.problems.append(payload)
        return {"id": payload["request_id"], "status": "prepared"}


class _GhDone:
    def __init__(self, returncode=0, stdout="", stderr=""):
        self.returncode = returncode
        self.stdout = stdout
        self.stderr = stderr


def _pr_row(preview: dict, number: int = 5, *, sha: str | None = None,
            base: str = "trunk", branch: str | None = None) -> dict:
    return {
        "number": number,
        "html_url": f"https://github.com/upstream/project/pull/{number}",
        "head": {"ref": branch or preview["branch"], "sha": sha or preview["commit"]},
        "base": {"ref": base},
        "title": preview["title"],
        "body": preview["description"],
    }


def _prepared_for_open(tmp_path, monkeypatch):
    repo, target_bare, _target_work, _target_base = _simple_repos(tmp_path)
    _commit(repo, {"feature.py": "ok = 1\n"}, "GRPH-1: add feature")
    _push_main(repo)
    _use_target(monkeypatch, target_bare)
    preview = contribute.build_preview(
        repo, _request(items=[{"id": "GRPH-1", "title": "GRPH-1: Add feature",
                               "description": "Adds it."}], dependencies=[]),
        _setting(), integration_branch="main", box_url="http://box.local")
    monkeypatch.setattr(upstream_sync, "local_origin", lambda _repo: REPO)
    return repo, preview


def test_open_approved_opens_against_the_approved_preview_target(
        tmp_path, monkeypatch):
    """Fault D: the PR opens against the target stored with the approved preview."""
    repo, preview = _prepared_for_open(tmp_path, monkeypatch)
    request = _approved_request(preview)
    request["preview"]["target_repo"] = TARGET
    client = _OpenClient([request], [_setting()])
    created: list[list[str]] = []

    def fake_gh(repo_path, *args, timeout=30.0):
        if "-X" in args:
            created.append(list(args))
            return _GhDone(stdout=json.dumps(_pr_row(preview, 5)))
        return _GhDone(stdout="[]")

    monkeypatch.setattr(contribute, "_gh", fake_gh)
    opened = contribute.open_approved(client, repo=repo, project_id="", log=lambda _l: None)
    assert opened == ["req123"]
    assert len(created) == 1
    assert "repos/upstream/project/pulls" in created[0]
    assert "base=trunk" in " ".join(created[0])


def test_build_preview_reports_the_prepared_commit_sha(tmp_path, monkeypatch):
    repo, preview = _prepared_for_open(tmp_path, monkeypatch)
    assert preview["commit"] == _run(repo, "rev-parse", preview["branch"])
    assert preview["target_repo"] == TARGET
    assert _run(repo, "rev-list", "--parents", "-n", "1", preview["commit"]) == (
        f"{preview['commit']} {preview['target_commit']}"
    )


def test_open_approved_opens_one_pr_for_the_approved_preview(tmp_path, monkeypatch):
    repo, preview = _prepared_for_open(tmp_path, monkeypatch)
    request = _approved_request(preview)
    client = _OpenClient([request], [_setting()])
    created: list[dict] = []
    lookups: list[list[str]] = []
    prs: list[dict] = []

    def fake_gh(repo_path, *args, timeout=30.0):
        if "-X" in args:
            created.append(list(args))
            prs.append(_pr_row(preview, 5))
            return _GhDone(stdout=json.dumps(prs[-1]))
        lookups.append(list(args))
        return _GhDone(stdout=json.dumps(prs))

    monkeypatch.setattr(contribute, "_gh", fake_gh)
    opened = contribute.open_approved(client, repo=repo, project_id="", log=lambda _l: None)
    assert opened == ["req123"]
    assert len(created) == 1
    assert any("pulls?state=all&head=acme:" in " ".join(args) for args in lookups)
    create_args = created[0]
    assert "repos/upstream/project/pulls" in create_args
    joined = " ".join(create_args)
    assert f"title={preview['title']}" in joined
    assert "head=acme:gbfleet/contribute/req123" in joined
    assert "base=trunk" in joined
    assert client.posted == [{
        "request_id": "req123", "repo": REPO, "pr_number": 5,
        "preview_id": request["approval"]["preview_id"],
        "pr_url": "https://github.com/upstream/project/pull/5", "project_id": "core",
    }]
    assert client.problems == []
    origin = _run(repo, "remote", "get-url", "origin")
    head = _run(repo, "rev-parse", f"refs/heads/{preview['branch']}")
    assert _run(Path(origin), "rev-parse", f"refs/heads/{preview['branch']}") == head

    # The same Send reported again finds the existing PR instead of opening another.
    again = contribute.open_approved(client, repo=repo, project_id="", log=lambda _l: None)
    assert again == ["req123"]
    assert len(created) == 1
    assert len(client.posted) == 2
    assert client.posted[1]["pr_number"] == 5


def test_open_approved_pushes_the_approved_commit_not_the_moved_local_branch(tmp_path, monkeypatch):
    """Fault 3: replacing the local branch on the same base cannot be pushed instead."""
    repo, preview = _prepared_for_open(tmp_path, monkeypatch)
    request = _approved_request(preview)
    client = _OpenClient([request], [_setting()])
    tree = _run(repo, "rev-parse", f"{preview['branch']}^{{tree}}")
    other = _run(repo, "commit-tree", tree, "-p", preview["target_commit"], "-m", "another")
    _run(repo, "update-ref", f"refs/heads/{preview['branch']}", other)
    assert other != preview["commit"]
    created: list[list[str]] = []

    def fake_gh(repo_path, *args, timeout=30.0):
        if "-X" in args:
            created.append(list(args))
            return _GhDone(stdout=json.dumps(_pr_row(preview, 5)))
        return _GhDone(stdout="[]")

    monkeypatch.setattr(contribute, "_gh", fake_gh)
    opened = contribute.open_approved(client, repo=repo, project_id="", log=lambda _l: None)
    assert opened == ["req123"]
    assert len(created) == 1
    origin = Path(_run(repo, "remote", "get-url", "origin"))
    assert _run(origin, "rev-parse", f"refs/heads/{preview['branch']}") == preview["commit"]


def test_open_approved_refuses_an_approved_commit_whose_parent_is_not_the_target(
        tmp_path, monkeypatch):
    repo, preview = _prepared_for_open(tmp_path, monkeypatch)
    tree = _run(repo, "rev-parse", f"{preview['branch']}^{{tree}}")
    other = _run(repo, "commit-tree", tree, "-p", preview["commit"], "-m", "wrong parent")
    preview = {**preview, "commit": other}
    request = _approved_request(preview)
    client = _OpenClient([request], [_setting()])
    created: list[list[str]] = []

    def fake_gh(repo_path, *args, timeout=30.0):
        if "-X" in args:
            created.append(list(args))
            return _GhDone(stdout=json.dumps(_pr_row(preview, 5)))
        return _GhDone(stdout="[]")

    monkeypatch.setattr(contribute, "_gh", fake_gh)
    opened = contribute.open_approved(client, repo=repo, project_id="", log=lambda _l: None)
    assert opened == []
    assert created == []
    assert client.posted == []
    assert client.problems and "target commit" in client.problems[0]["problem"]


def test_open_approved_reports_a_missing_approved_commit_as_a_problem(tmp_path, monkeypatch):
    repo, preview = _prepared_for_open(tmp_path, monkeypatch)
    preview = {**preview, "commit": "d" * 40}
    request = _approved_request(preview)
    client = _OpenClient([request], [_setting()])
    created: list[list[str]] = []

    def fake_gh(repo_path, *args, timeout=30.0):
        if "-X" in args:
            created.append(list(args))
            return _GhDone(stdout=json.dumps(_pr_row(preview, 5)))
        return _GhDone(stdout="[]")

    monkeypatch.setattr(contribute, "_gh", fake_gh)
    opened = contribute.open_approved(client, repo=repo, project_id="", log=lambda _l: None)
    assert opened == []
    assert created == []
    assert client.posted == []
    assert client.problems and "not in this checkout" in client.problems[0]["problem"]


def test_open_approved_reports_a_refused_pr_as_a_problem(tmp_path, monkeypatch):
    """Fault 6: a refused PR is stored as a plain problem, not only logged."""
    repo, preview = _prepared_for_open(tmp_path, monkeypatch)
    request = _approved_request(preview)
    client = _OpenClient([request], [_setting()])

    def fake_gh(repo_path, *args, timeout=30.0):
        if "-X" in args:
            return _GhDone(returncode=1, stderr="HTTP 403: pull request refused")
        return _GhDone(stdout="[]")

    monkeypatch.setattr(contribute, "_gh", fake_gh)
    opened = contribute.open_approved(client, repo=repo, project_id="", log=lambda _l: None)
    assert opened == []
    assert client.posted == []
    assert len(client.problems) == 1
    assert client.problems[0]["request_id"] == "req123"
    assert "could not be opened" in client.problems[0]["problem"]
    assert "403" in client.problems[0]["problem"]


def test_open_approved_reports_a_refused_push_as_a_problem(tmp_path, monkeypatch):
    repo, preview = _prepared_for_open(tmp_path, monkeypatch)
    request = _approved_request(preview)
    client = _OpenClient([request], [_setting()])
    origin = Path(_run(repo, "remote", "get-url", "origin"))
    hook = origin / "hooks" / "pre-receive"
    hook.write_text("#!/bin/sh\nexit 1\n", encoding="utf-8")
    hook.chmod(0o755)

    def fake_gh(repo_path, *args, timeout=30.0):
        if "-X" in args:
            raise AssertionError("no PR should be created after a refused push")
        return _GhDone(stdout="[]")

    monkeypatch.setattr(contribute, "_gh", fake_gh)
    opened = contribute.open_approved(client, repo=repo, project_id="", log=lambda _l: None)
    assert opened == []
    assert client.posted == []
    assert client.problems and "could not be pushed" in client.problems[0]["problem"]


def test_open_approved_reuses_a_closed_or_merged_matching_pr(tmp_path, monkeypatch):
    """Fault 4: a lost report plus a closed or merged PR must not open a second one."""
    repo, preview = _prepared_for_open(tmp_path, monkeypatch)
    request = _approved_request(preview)
    client = _OpenClient([request], [_setting()])
    created: list[list[str]] = []
    row = _pr_row(preview, 5)

    def fake_gh(repo_path, *args, timeout=30.0):
        if "-X" in args:
            created.append(list(args))
            return _GhDone(stdout=json.dumps(_pr_row(preview, 6)))
        assert "pulls?state=all" in " ".join(args)
        return _GhDone(stdout=json.dumps([row]))

    monkeypatch.setattr(contribute, "_gh", fake_gh)
    opened = contribute.open_approved(client, repo=repo, project_id="", log=lambda _l: None)
    assert opened == ["req123"]
    assert created == []
    assert client.posted[0]["pr_number"] == 5


@pytest.mark.parametrize("change", ["sha", "base", "title", "body"])
def test_open_approved_stops_when_an_existing_pr_differs_from_the_approval(
        tmp_path, monkeypatch, change):
    repo, preview = _prepared_for_open(tmp_path, monkeypatch)
    request = _approved_request(preview)
    client = _OpenClient([request], [_setting()])
    created: list[list[str]] = []
    row = _pr_row(
        preview, 5,
        sha="d" * 40 if change == "sha" else preview["commit"],
        base="other" if change == "base" else "trunk",
    )
    if change in ("title", "body"):
        row[change] = "Edited on GitHub"

    def fake_gh(repo_path, *args, timeout=30.0):
        if "-X" in args:
            created.append(list(args))
            return _GhDone(stdout=json.dumps(_pr_row(preview, 6)))
        return _GhDone(stdout=json.dumps([row]))

    monkeypatch.setattr(contribute, "_gh", fake_gh)
    opened = contribute.open_approved(client, repo=repo, project_id="", log=lambda _l: None)
    assert opened == []
    assert created == []
    assert client.posted == []
    assert client.problems
    assert "approved preview" in client.problems[0]["problem"]


def test_open_approved_refuses_without_a_person_send(tmp_path, monkeypatch):
    repo, preview = _prepared_for_open(tmp_path, monkeypatch)
    request = _approved_request(preview)
    request["approval"] = None
    request["approved"] = False
    called: list[str] = []
    monkeypatch.setattr(contribute, "_gh", lambda *a, **kw: called.append("gh"))
    client = _OpenClient([request], [_setting()])
    opened = contribute.open_approved(client, repo=repo, project_id="", log=lambda _l: None)
    assert opened == []
    assert called == []
    assert client.posted == []


def test_open_approved_requires_the_servers_approved_true_and_a_sending_setting(
        tmp_path, monkeypatch):
    """Fault 5: approved=false or a removed/non-sending setting never falls back to the request."""
    repo, preview = _prepared_for_open(tmp_path, monkeypatch)
    request = _approved_request(preview)
    called: list[str] = []
    monkeypatch.setattr(contribute, "_gh", lambda *a, **kw: called.append("gh"))
    for mutation in ("approved_false", "setting_removed", "setting_own"):
        changed = json.loads(json.dumps(request))
        settings = [_setting()]
        if mutation == "approved_false":
            changed["approved"] = False
        elif mutation == "setting_removed":
            settings = []
        else:
            settings = [_setting(method="own")]
        client = _OpenClient([changed], settings)
        opened = contribute.open_approved(client, repo=repo, project_id="", log=lambda _l: None)
        assert opened == [], mutation
        assert client.posted == [], mutation
    assert called == []


@pytest.mark.parametrize("field,value,phrase", [
    ("branch", "gbfleet/contribute/other", "prepared branch"),
    ("commit", "d" * 40, "prepared commit"),
    ("target_commit", "d" * 40, "target commit"),
    ("title", "Different title", "title"),
    ("description", "Different words.", "description"),
    ("preview_id", "b" * 64, "preview changed"),
])
def test_open_approved_refuses_a_preview_that_changed_after_send(
        tmp_path, monkeypatch, field, value, phrase):
    repo, preview = _prepared_for_open(tmp_path, monkeypatch)
    request = _approved_request(preview)
    request["preview"] = {**preview, field: value}
    request["approved"] = False
    called: list[str] = []
    monkeypatch.setattr(contribute, "_gh", lambda *a, **kw: called.append("gh"))
    client = _OpenClient([request], [_setting()])
    lines: list[str] = []
    opened = contribute.open_approved(client, repo=repo, project_id="", log=lines.append)
    assert opened == []
    assert called == []
    assert client.posted == []
    assert any(phrase in line for line in lines)


def test_open_approved_refuses_a_changed_target_branch(tmp_path, monkeypatch):
    repo, preview = _prepared_for_open(tmp_path, monkeypatch)
    request = _approved_request(preview)
    called: list[str] = []
    monkeypatch.setattr(contribute, "_gh", lambda *a, **kw: called.append("gh"))
    client = _OpenClient([request], [_setting(target_branch="release")])
    lines: list[str] = []
    opened = contribute.open_approved(client, repo=repo, project_id="", log=lines.append)
    assert opened == []
    assert called == []
    assert client.posted == []
    assert any("target branch" in line for line in lines)


def test_blank_target_branch_builds_and_opens_against_the_resolved_default(
        tmp_path, monkeypatch):
    """Fault A: a blank setting resolves the default branch, reports it, approves it
    and opens the PR against it, with a real git repository."""
    repo, target_bare, _target_work, _target_base = _simple_repos(tmp_path)
    _commit(repo, {"feature.py": "ok = 1\n"}, "GRPH-1: add feature")
    _push_main(repo)
    _use_target(monkeypatch, target_bare)
    monkeypatch.setattr(
        upstream_sync, "read_target",
        lambda target_repo, **kw: upstream_sync.TargetReading(
            True, "2027-01-02T00:00:00+00:00", "read", default_branch="trunk"),
    )
    preview = contribute.build_preview(
        repo, _request(items=[{"id": "GRPH-1", "title": "GRPH-1: Add feature",
                               "description": "Adds it."}], dependencies=[]),
        _setting(target_branch=""), integration_branch="main",
        box_url="http://box.local")
    assert preview["target_branch"] == "trunk"
    request = _approved_request(preview)
    request["target_branch"] = None
    request["approval"]["target_branch"] = preview["target_branch"]
    client = _OpenClient([request], [_setting(target_branch="")])
    created: list[list[str]] = []

    def fake_gh(repo_path, *args, timeout=30.0):
        if "-X" in args:
            created.append(list(args))
            return _GhDone(stdout=json.dumps(_pr_row(preview, 9)))
        return _GhDone(stdout="[]")

    monkeypatch.setattr(contribute, "_gh", fake_gh)
    monkeypatch.setattr(upstream_sync, "local_origin", lambda _repo: REPO)
    opened = contribute.open_approved(client, repo=repo, project_id="", log=lambda _l: None)
    assert opened == ["req123"]
    assert len(created) == 1
    assert "base=trunk" in " ".join(created[0])
    assert client.posted and client.posted[0]["pr_number"] == 9
    assert client.problems == []


def test_every_refusal_after_send_reaches_the_page_as_an_opening_problem(
        tmp_path, monkeypatch):
    """Fault B: an approved preview refused by opening_refusal reports its reason."""
    repo, preview = _prepared_for_open(tmp_path, monkeypatch)
    request = _approved_request(preview)
    called: list[str] = []
    monkeypatch.setattr(contribute, "_gh", lambda *a, **kw: called.append("gh"))
    for settings in ([], [_setting(method="own")],
                     [_setting(target_branch="release")],
                     [_setting(target_repo="github.com/stranger/other")]):
        client = _OpenClient([json.loads(json.dumps(request))], settings)
        lines: list[str] = []
        opened = contribute.open_approved(client, repo=repo, project_id="", log=lines.append)
        assert opened == []
        assert len(client.problems) == 1, (settings, lines)
        assert client.problems[0]["request_id"] == "req123"
        assert client.problems[0]["problem"]
    assert called == []


def test_an_unapproved_preview_refusal_does_not_report_a_problem(tmp_path, monkeypatch):
    repo, preview = _prepared_for_open(tmp_path, monkeypatch)
    request = _approved_request(preview)
    request["approval"] = None
    request["approved"] = False
    called: list[str] = []
    monkeypatch.setattr(contribute, "_gh", lambda *a, **kw: called.append("gh"))
    client = _OpenClient([request], [_setting()])
    opened = contribute.open_approved(client, repo=repo, project_id="", log=lambda _l: None)
    assert opened == []
    assert called == []
    assert client.problems == []
