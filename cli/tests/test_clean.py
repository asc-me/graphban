"""GRPH-2355 — `gban clean`: dry run by default, and a backup before anything is removed."""
from __future__ import annotations

import json
import shlex
import subprocess
from pathlib import Path

import pytest
from gban import clean, cli, output
from gban import clean_branches as cb
from gban import clean_worktrees as cw


def git(cwd, *a):
    return subprocess.run(["git", "-C", str(cwd), *a], check=True, capture_output=True,
                          text=True).stdout.strip()


def commit(repo, name, text):
    (Path(repo) / name).write_text(text)
    git(repo, "add", name)
    git(repo, "commit", "-q", "-m", f"{name}: {text}")
    return git(repo, "rev-parse", "HEAD")


@pytest.fixture(autouse=True)
def _isolated_home(tmp_path, monkeypatch):
    monkeypatch.setenv("GRAPHBAN_HOME", str(tmp_path / "home"))
    for var in ("GRAPHBAN_URL", "GRAPHBAN_PROJECT"):
        monkeypatch.delenv(var, raising=False)


@pytest.fixture()
def world(tmp_path):
    """A clone of a bare origin carrying every kind of branch and worktree the rules know."""
    origin = tmp_path / "origin.git"
    git(tmp_path, "init", "-q", "--bare", "-b", "main", str(origin))
    repo = tmp_path / "repo"
    git(tmp_path, "clone", "-q", str(origin), str(repo))
    git(repo, "config", "user.email", "t@t")
    git(repo, "config", "user.name", "t")
    commit(repo, "a", "1")
    git(repo, "push", "-q", "origin", "main")

    git(repo, "checkout", "-q", "-b", "merged")          # merged by ancestry
    commit(repo, "m", "1")
    git(repo, "push", "-q", "origin", "merged")
    git(repo, "checkout", "-q", "main")
    git(repo, "merge", "-q", "--ff-only", "merged")

    git(repo, "checkout", "-q", "-b", "squashed")        # squash-merged PR, tip == PR head
    squashed = commit(repo, "s", "1")
    git(repo, "push", "-q", "origin", "squashed")
    git(repo, "checkout", "-q", "-b", "wt-branch", "main")  # squash-merged, held by a worktree
    held = commit(repo, "w", "1")
    git(repo, "push", "-q", "origin", "wt-branch")
    git(repo, "checkout", "-q", "main")
    commit(repo, "s", "1 (squash)")  # the squash commits land on main as new commits
    commit(repo, "w", "1 (squash)")

    git(repo, "checkout", "-q", "-b", "open-pr")         # open PR: kept
    open_tip = commit(repo, "o", "1")
    git(repo, "push", "-q", "origin", "open-pr")
    git(repo, "checkout", "-q", "-b", "mine", "main")    # local only: listed, never removed
    commit(repo, "l", "1")
    git(repo, "checkout", "-q", "main")
    git(repo, "push", "-q", "origin", "main")
    git(repo, "remote", "set-head", "origin", "main")

    git(repo, "worktree", "add", "-q", str(tmp_path / "wt-held"), "wt-branch")
    git(repo, "worktree", "add", "-q", "--detach", str(tmp_path / "wt-detached"), "main")
    git(repo, "worktree", "add", "-q", "--detach", str(tmp_path / "wt-dirty"), "main")
    (tmp_path / "wt-dirty" / "scratch").write_text("not committed")

    prs = {
        "squashed": [cb.PullRequest("squashed", "MERGED", squashed)],
        "wt-branch": [cb.PullRequest("wt-branch", "MERGED", held)],
        "open-pr": [cb.PullRequest("open-pr", "OPEN", open_tip)],
    }
    return {"repo": repo, "tmp": tmp_path, "fetch": lambda _repo: prs}


def state(repo):
    return (git(repo, "for-each-ref"), git(repo, "worktree", "list", "--porcelain"))


def kw(world, **extra):
    return dict(fetch=world["fetch"], live_paths=list, **extra)


def test_dry_run_changes_nothing_and_lists_candidates_with_reasons(world):
    before = state(world["repo"])
    data = clean.run(world["repo"], **kw(world))
    assert state(world["repo"]) == before
    assert not data["applied"]
    branches = {b["name"]: b["reason"] for b in data["candidates"]["branches"]}
    assert branches == {
        "merged": cb.R_ANCESTOR,
        "squashed": cb.R_MERGED_PR,
        "wt-branch": "its worktree is removable and so is the branch",
    }
    trees = {Path(w["path"]).name for w in data["candidates"]["worktrees"]}
    assert trees == {"wt-held", "wt-detached"}
    kept = {b["name"]: b["reason"] for b in data["kept"]["branches"]}
    assert kept["open-pr"] == cb.R_OPEN_PR
    assert [b["name"] for b in data["kept"]["local_only"]] == ["mine"]
    assert data["totals"]["branches"] == 3 and data["totals"]["worktrees"] == 2
    text = output.render(clean.layout(data))
    assert "dry run: nothing changed" in text and "totals:" in text


def test_cli_dry_run_changes_nothing(world, monkeypatch, capsys):
    monkeypatch.setattr(cli.clean_mod, "run", lambda start, **k: _run(start, world, **k))
    before = state(world["repo"])
    assert cli.main(["clean", "--repo", str(world["repo"])]) == 0
    assert state(world["repo"]) == before
    out = capsys.readouterr().out
    assert "would remove 2 worktree(s) and 3 branch(es)" in out
    assert cli.main(["--json", "clean", "--repo", str(world["repo"])]) == 0
    assert json.loads(capsys.readouterr().out)["totals"]["local_only"] == 1
    assert state(world["repo"]) == before


_REAL_RUN = clean.run


def _run(start, world, **k):
    return _REAL_RUN(start, fetch=world["fetch"], live_paths=list, **k)


def test_apply_writes_the_backup_before_the_first_removal(world, monkeypatch, tmp_path):
    backups = tmp_path / "backups"
    seen: list[list[tuple[str, str]]] = []
    real_git, real_remove = clean._git, cw.remove

    def check_backup():
        files = sorted(backups.glob("backup-*.txt"))
        assert files, "a removal ran before the backup existed"
        seen.append(clean.read_backup(files[0]))

    def spy_git(repo, *args):
        if args[:2] == ("update-ref", "-d"):
            check_backup()
        return real_git(repo, *args)

    def spy_remove(*a, **k):
        check_backup()
        return real_remove(*a, **k)

    monkeypatch.setattr(clean, "_git", spy_git)
    monkeypatch.setattr(cw, "remove", spy_remove)
    tips = {n: git(world["repo"], "rev-parse", n) for n in ("merged", "squashed", "wt-branch")}
    data = clean.run(world["repo"], apply=True, backup_dir=backups, **kw(world))

    deleted = {b["name"]: b["sha"] for b in data["removed"]["branches"]}
    assert deleted == tips
    assert seen and all(dict(s) == tips for s in seen)  # complete before the first removal
    assert dict(clean.read_backup(data["backup"])) == tips
    assert {Path(p).name for p in data["removed"]["worktrees"]} == {"wt-held", "wt-detached"}
    refs = git(world["repo"], "for-each-ref", "--format=%(refname:short)", "refs/heads")
    assert set(refs.split()) == {"main", "open-pr", "mine"}
    assert (world["tmp"] / "wt-dirty" / "scratch").exists()
    text = output.render(clean.layout(data))
    assert data["backup"] in text and "git branch <name> <sha>" in text

    # Restoring is `git branch <name> <sha>`; the worktree is re-made from it.
    for name, sha in clean.read_backup(data["backup"]):
        git(world["repo"], "branch", name, sha)
    git(world["repo"], "worktree", "add", "-q", str(world["tmp"] / "wt-held"), "wt-branch")
    assert git(world["repo"], "rev-parse", "wt-branch") == tips["wt-branch"]


def test_backup_failure_removes_nothing(world, tmp_path):
    blocker = tmp_path / "not-a-dir"
    blocker.write_text("a file where the backup directory should be")
    before = state(world["repo"])
    with pytest.raises(clean.BackupFailed, match="nothing removed"):
        clean.run(world["repo"], apply=True, backup_dir=blocker / "sub", **kw(world))
    assert state(world["repo"]) == before


def test_backup_fsync_failure_removes_nothing(world, tmp_path, monkeypatch):
    def boom(_fd):
        raise OSError("disk full")
    monkeypatch.setattr(clean.os, "fsync", boom)
    before = state(world["repo"])
    with pytest.raises(clean.BackupFailed):
        clean.run(world["repo"], apply=True, backup_dir=tmp_path / "b", **kw(world))
    assert state(world["repo"]) == before
    assert not list((tmp_path / "b").glob("backup-*"))


def test_backup_on_windows_does_not_open_the_directory(tmp_path, monkeypatch):
    """Windows refuses os.open on a directory (EACCES); the file fsync stands."""
    real_open = clean.os.open

    def no_dirs(path, flags, *a, **k):
        if Path(path).is_dir():
            raise PermissionError(13, "Permission denied", str(path))
        return real_open(path, flags, *a, **k)
    monkeypatch.setattr(clean.os, "open", no_dirs)
    monkeypatch.setattr(clean, "_IS_WINDOWS", True)
    clean._fsync_directory(tmp_path)  # no raise


def test_cli_backup_failure_exits_refused(world, monkeypatch, tmp_path, capsys):
    monkeypatch.setattr(cli.clean_mod, "run", lambda start, **k: _run(start, world, **k))
    blocker = tmp_path / "file"
    blocker.write_text("x")
    before = state(world["repo"])
    code = cli.main(["clean", "--apply", "--repo", str(world["repo"]),
                     "--backup-dir", str(blocker / "sub")])
    assert code == cli.EXIT_REFUSED
    assert "nothing removed" in capsys.readouterr().err
    assert state(world["repo"]) == before


def test_invalid_scratchpad_root_stops_before_anything(world):
    before = state(world["repo"])
    with pytest.raises(cw.InvalidScratchpadRoot, match=r"\[oops"):
        clean.run(world["repo"], apply=True, extra_roots=["/tmp/[oops"], **kw(world))
    assert state(world["repo"]) == before


def test_configured_roots_reads_nested_or_dotted_and_refuses_a_non_list():
    assert clean.configured_roots({"clean": {"scratchpad_roots": ["/x/*"]}}) == ["/x/*"]
    assert clean.configured_roots({"clean.scratchpad_roots": ["/y"]}) == ["/y"]
    assert clean.configured_roots({}) == []
    with pytest.raises(cw.InvalidScratchpadRoot):
        clean.configured_roots({"clean": {"scratchpad_roots": "/z"}})


def test_unreadable_gbfleet_ledger_keeps_every_worktree(world, tmp_path):
    state_dir = tmp_path / "gbfleet-x"
    state_dir.mkdir()
    (state_dir / "k.children.json").write_text("{not json")
    pattern = str(tmp_path / "gbfleet-*" / "*.children.json")
    data = clean.run(world["repo"], fetch=world["fetch"],
                     live_paths=lambda: clean.live_child_worktrees(pattern))
    assert data["candidates"]["worktrees"] == []
    assert "wt-branch" not in {b["name"] for b in data["candidates"]["branches"]}
    assert "gbfleet ledger" in data["ledger_failure"]


def test_live_child_worktree_from_the_ledger_is_kept(world, tmp_path):
    state_dir = tmp_path / "gbfleet-x"
    state_dir.mkdir()
    (state_dir / "k.children.json").write_text(json.dumps(
        {"generation": 1, "children": [{"worktree": str(world["tmp"] / "wt-detached")}]}))
    pattern = str(tmp_path / "gbfleet-*" / "*.children.json")
    data = clean.run(world["repo"], fetch=world["fetch"],
                     live_paths=lambda: clean.live_child_worktrees(pattern))
    assert {Path(w["path"]).name for w in data["candidates"]["worktrees"]} == {"wt-held"}


def test_forge_failure_is_named_and_only_ancestors_are_candidates(world):
    def down(_repo):
        raise cb.ForgeError("gh pr list exited 1: auth")
    data = clean.run(world["repo"], fetch=down, live_paths=list)
    assert [b["name"] for b in data["candidates"]["branches"]] == ["merged"]
    assert "auth" in output.render(clean.layout(data))


def test_the_first_line_is_the_outcome_and_the_apply_is_a_next_step(world, monkeypatch, capsys):
    """The base was the first line, and the outcome the last (GRPH-3096)."""
    monkeypatch.setattr(cli.clean_mod, "run", lambda start, **k: _run(start, world, **k))
    repo = str(world["repo"])
    assert cli.main(["clean", "--repo", repo]) == 0
    lines = capsys.readouterr().out.splitlines()
    assert lines[0] == ("gban clean: dry run: nothing changed; would remove 2 worktree(s) and "
                        "3 branch(es)")
    # The same repository: without --repo the printed command would clean another one.
    assert lines[-2:] == ["Next:", f"  {shlex.join(['gban', 'clean', '--repo', repo, '--apply'])}"
                                   "  # remove the candidates"]
    assert cli.main(["clean", "--repo", repo, "--apply"]) == 0
    out = capsys.readouterr().out
    assert out.splitlines()[0] == "gban clean: removed 2 worktree(s) and 3 branch(es)"
    assert "Next:" not in out


def test_a_forge_failure_needs_attention_and_nothing_to_remove_has_no_next(world):
    def down(_repo):
        raise cb.ForgeError("gh pr list exited 1: auth")
    data = clean.run(world["repo"], fetch=down, live_paths=list)
    [problem] = clean.layout(data).problems
    assert "auth" in problem.text
    data["totals"].update(worktrees=0, branches=0)
    assert clean.layout(data).next == []
