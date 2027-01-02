"""GRPH-3781: each child's own TMPDIR, removed after exit; pressure event on the temp folder."""
from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

from gbfleet import piece_report, supervisor
from gbfleet import spawn as sp
from test_spawn import _launch


def _events(monkeypatch) -> list:
    events: list = []
    monkeypatch.setattr(sp.observe, "emit", lambda name, **kw: events.append((name, kw)))
    return events


def _child(tmp: Path, running: bool = False):
    return SimpleNamespace(tmpdir=tmp, running=running, branch="gb/x")


def _git(cwd: Path, *args: str) -> None:
    subprocess.run(["git", "-c", "user.email=a@b", "-c", "user.name=t", *args], cwd=cwd,
                   check=True, capture_output=True)


def test_spawn_sets_tmpdir_and_it_is_removed_after_a_normal_exit(tmp_path: Path, scripts, log_dir: Path):
    probe = tmp_path / "probe.py"
    probe.write_text("import os\nfor name in ('TMPDIR', 'TEMP', 'TMP'):\n    print(os.environ[name])\n")
    launch = _launch({**scripts, "probe": probe}, "probe", tmp_path / "mcp.json")
    child = sp.spawn(launch, tmp_path, "gb/w", log_dir)
    assert child.process.wait(timeout=20) == 0
    assert child.tmpdir is not None and child.tmpdir.is_dir()
    assert child.stdout_text().splitlines() == [str(child.tmpdir)] * 3
    (child.tmpdir / "scratch").mkdir()
    (child.tmpdir / "scratch" / "f").write_text("x")
    assert sp.clear_child_tmp(child) is True
    assert not child.tmpdir.exists()
    assert log_dir.exists()  # nothing outside the child's own directory


def test_cleanup_leaves_a_preexisting_directory_alone(tmp_path: Path, scripts, log_dir: Path):
    marker = log_dir / "child-tmp" / "existing"
    marker.parent.mkdir()
    marker.write_text("prior work")
    child = sp.spawn(_launch(scripts, "sleeper", tmp_path / "mcp.json"), tmp_path, "gb/w", log_dir)
    sp.stop(child, sp.Reason.SHUTDOWN)
    assert sp.clear_child_tmp(child) is True
    assert marker.read_text() == "prior work"


def test_next_launch_in_the_same_slot_leaves_a_kept_checkout_alone(
    tmp_path: Path, scripts, log_dir: Path, monkeypatch
):
    _events(monkeypatch)
    launch = _launch(scripts, "sleeper", tmp_path / "mcp.json")
    first = sp.spawn(launch, tmp_path, "gb/w", log_dir)
    sp.stop(first, sp.Reason.SHUTDOWN)
    assert first.tmpdir is not None
    repo = first.tmpdir / "scratch"
    repo.mkdir()
    _git(repo, "init", "-q")
    (repo / "local").write_text("unpublished")
    assert sp.clear_child_tmp(first) is False

    second = sp.spawn(launch, tmp_path, "gb/w", log_dir)
    sp.stop(second, sp.Reason.SHUTDOWN)
    assert second.tmpdir != first.tmpdir
    assert sp.clear_child_tmp(second) is True
    assert (repo / "local").read_text() == "unpublished"


def test_a_killed_child_is_cleared_and_a_running_one_is_not(tmp_path: Path):
    tmp = tmp_path / "t"
    tmp.mkdir()
    (tmp / "f").write_text("x")
    proc = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"])
    child = SimpleNamespace(tmpdir=tmp, running=True, branch="b")
    try:
        assert sp.clear_child_tmp(child) is True and tmp.exists()  # still running: untouched
    finally:
        proc.kill()
        proc.wait()
    child.running = False
    assert sp.clear_child_tmp(child) is True
    assert not tmp.exists()


def test_a_checkout_with_unpushed_work_is_kept_and_reported(tmp_path: Path, monkeypatch):
    events = _events(monkeypatch)
    tmp = tmp_path / "t"
    repo = tmp / "scratch"
    repo.mkdir(parents=True)
    _git(repo, "init", "-q")
    (repo / "a").write_text("a")
    _git(repo, "add", "a")
    _git(repo, "commit", "-qm", "unpushed")
    assert sp.clear_child_tmp(_child(tmp)) is False
    assert (repo / "a").exists()
    assert events[0][0] == "child_tmp_kept"


def test_a_detached_head_with_an_unpushed_commit_is_kept(tmp_path: Path, monkeypatch):
    """A commit that exists only on a detached HEAD is work on no remote."""
    events = _events(monkeypatch)
    origin = tmp_path / "origin.git"
    subprocess.run(["git", "init", "-q", "--bare", str(origin)], check=True)
    seed = tmp_path / "seed"
    subprocess.run(["git", "clone", "-q", str(origin), str(seed)], check=True, capture_output=True)
    (seed / "base").write_text("base")
    _git(seed, "add", "base")
    _git(seed, "commit", "-qm", "base")
    _git(seed, "push", "-q", "origin", "HEAD")

    kept = tmp_path / "kept"
    kept.mkdir()
    subprocess.run(["git", "clone", "-q", str(origin), str(kept / "c")], check=True,
                   capture_output=True)
    repo = kept / "c"
    _git(repo, "checkout", "-q", "--detach", "HEAD")
    (repo / "local").write_text("local")
    _git(repo, "add", "local")
    _git(repo, "commit", "-qm", "unpublished")
    assert sp.clear_child_tmp(_child(kept)) is False
    assert (repo / "local").exists()
    assert events[0][0] == "child_tmp_kept"

    # Detached at the commit origin already has is not unpublished work.
    gone = tmp_path / "gone"
    gone.mkdir()
    subprocess.run(["git", "clone", "-q", str(origin), str(gone / "c")], check=True,
                   capture_output=True)
    _git(gone / "c", "checkout", "-q", "--detach", "HEAD")
    assert sp.clear_child_tmp(_child(gone)) is True
    assert not gone.exists()


def test_a_pushed_clean_checkout_is_removed(tmp_path: Path):
    origin = tmp_path / "origin.git"
    subprocess.run(["git", "init", "-q", "--bare", str(origin)], check=True)
    tmp = tmp_path / "t"
    tmp.mkdir()
    subprocess.run(["git", "clone", "-q", str(origin), str(tmp / "c")], check=True,
                   capture_output=True)
    repo = tmp / "c"
    (repo / "a").write_text("a")
    _git(repo, "add", "a")
    _git(repo, "commit", "-qm", "m")
    _git(repo, "push", "-q", "origin", "HEAD")
    assert sp.clear_child_tmp(_child(tmp)) is True
    assert not tmp.exists()


def _pushed_clone(tmp_path: Path) -> tuple[Path, Path]:
    """A child's temp directory holding one clean clone whose only commit is on its origin."""
    origin = tmp_path / "origin.git"
    subprocess.run(["git", "init", "-q", "--bare", str(origin)], check=True)
    tmp = tmp_path / "t"
    tmp.mkdir()
    subprocess.run(["git", "clone", "-q", str(origin), str(tmp / "c")], check=True,
                   capture_output=True)
    repo = tmp / "c"
    (repo / "a").write_text("a")
    _git(repo, "add", "a")
    _git(repo, "commit", "-qm", "m")
    _git(repo, "push", "-q", "origin", "HEAD")
    return tmp, repo


def _kept(tmp: Path, repo: Path, events: list) -> None:
    assert sp._unpushed_checkouts(tmp) == [repo]
    assert sp.clear_child_tmp(_child(tmp)) is False
    assert repo.is_dir()
    name, kw = events[-1]
    assert name == "child_tmp_kept" and kw["checkouts"] == [str(repo)]
    assert kw["reasons"] == [sp._UNPUSHED]


def test_work_held_only_in_a_stash_is_kept_and_reported(tmp_path: Path, monkeypatch):
    """A stash is a commit no branch and no HEAD lists, and the tree it leaves is clean."""
    events = _events(monkeypatch)
    tmp, repo = _pushed_clone(tmp_path)
    (repo / "a").write_text("local change")
    _git(repo, "stash", "push", "-q")
    assert (repo / "a").read_text() == "a"
    _kept(tmp, repo, events)
    shown = subprocess.run(["git", "show", "stash:a"], cwd=repo, check=True,
                           capture_output=True, text=True)
    assert shown.stdout == "local change"


def test_a_commit_only_a_tag_reaches_is_kept(tmp_path: Path, monkeypatch):
    events = _events(monkeypatch)
    tmp, repo = _pushed_clone(tmp_path)
    _git(repo, "checkout", "-q", "--detach", "HEAD")
    (repo / "b").write_text("b")
    _git(repo, "add", "b")
    _git(repo, "commit", "-qm", "tagged only")
    _git(repo, "tag", "wip")
    _git(repo, "checkout", "-q", "-")
    _git(repo, "reflog", "expire", "--expire=now", "--all")  # the tag alone reaches it
    _kept(tmp, repo, events)


def test_a_commit_only_a_reflog_reaches_is_kept(tmp_path: Path, monkeypatch):
    """`reset --hard` back to the pushed commit leaves the new one in the reflog alone."""
    events = _events(monkeypatch)
    tmp, repo = _pushed_clone(tmp_path)
    (repo / "b").write_text("b")
    _git(repo, "add", "b")
    _git(repo, "commit", "-qm", "reset away")
    _git(repo, "reset", "-q", "--hard", "HEAD~1")
    _kept(tmp, repo, events)


def test_a_push_to_a_remote_inside_the_same_directory_is_not_a_push(tmp_path: Path, monkeypatch):
    """That remote is removed with the directory, so the commit would be held nowhere."""
    events = _events(monkeypatch)
    tmp = tmp_path / "t"
    tmp.mkdir()
    subprocess.run(["git", "init", "-q", "--bare", str(tmp / "origin.git")], check=True)
    repo = tmp / "c"
    subprocess.run(["git", "clone", "-q", str(tmp / "origin.git"), str(repo)], check=True,
                   capture_output=True)
    (repo / "a").write_text("a")
    _git(repo, "add", "a")
    _git(repo, "commit", "-qm", "m")
    _git(repo, "push", "-q", "origin", "HEAD")
    kept = sp._kept_checkouts(tmp)
    # The bare repository holds the same commit and has no remote at all.
    assert sorted(kept) == [(repo, sp._UNPUSHED), (tmp / "origin.git", sp._UNPUSHED)]
    assert sp.clear_child_tmp(_child(tmp)) is False
    assert events[-1][0] == "child_tmp_kept" and repo.is_dir()


def test_which_remote_urls_name_a_path_on_this_machine():
    assert sp._path_of_remote("git@github.com:o/r.git") is None
    assert sp._path_of_remote("https://github.com/o/r.git") is None
    assert sp._path_of_remote("ssh://git@host/o/r.git") is None
    assert sp._path_of_remote("../origin.git") == "../origin.git"
    assert sp._path_of_remote("./a:b") == "./a:b"
    assert sp._path_of_remote("/srv/r.git") == "/srv/r.git"
    assert sp._path_of_remote("file:///srv/r.git") == "/srv/r.git"


def test_a_linked_worktree_is_judged_by_what_it_alone_holds(tmp_path: Path, monkeypatch):
    """Its repository is outside the temp directory, so that one's branches and stash stay."""
    events = _events(monkeypatch)
    _tmp, outer = _pushed_clone(tmp_path)
    # The outer repository has a branch and a stash that are on no remote.
    _git(outer, "branch", "local-only")
    _git(outer, "checkout", "-q", "local-only")
    (outer / "b").write_text("b")
    _git(outer, "add", "b")
    _git(outer, "commit", "-qm", "unpushed in the outer repository")
    (outer / "b").write_text("stashed")
    _git(outer, "stash", "push", "-q")
    pushed = subprocess.run(["git", "rev-parse", "HEAD~1"], cwd=outer, check=True,
                            capture_output=True, text=True).stdout.strip()

    gone = tmp_path / "gone"
    gone.mkdir()
    _git(outer, "worktree", "add", "-q", "--detach", str(gone / "w"), pushed)
    assert sp.clear_child_tmp(_child(gone)) is True
    assert not gone.exists() and events == []
    stash = subprocess.run(["git", "show", "stash:b"], cwd=outer, check=True,
                           capture_output=True, text=True)
    assert stash.stdout == "stashed"  # nothing of the outer repository was touched

    kept = tmp_path / "kept"
    kept.mkdir()
    tree = kept / "w"
    _git(outer, "worktree", "add", "-q", "--detach", str(tree), pushed)
    (tree / "c").write_text("c")
    _git(tree, "add", "c")
    _git(tree, "commit", "-qm", "only this worktree's HEAD")
    _kept(kept, tree, events)
    _git(tree, "checkout", "-q", "--detach", pushed)  # now only its HEAD reflog reaches it
    _kept(kept, tree, events)
    (tree / "untracked").write_text("x")
    assert sp._kept_checkouts(kept) == [(tree, sp._UNSAVED)]


def test_a_checkout_that_cannot_be_read_is_kept(tmp_path: Path, monkeypatch):
    events = _events(monkeypatch)
    tmp, repo = _pushed_clone(tmp_path)
    monkeypatch.setattr(sp, "_git", lambda args, cwd: (1, ""))
    assert sp.clear_child_tmp(_child(tmp)) is False
    assert events[-1][1]["reasons"] == [sp._UNREAD] and repo.is_dir()


@pytest.mark.parametrize("reap", [supervisor._reap_exited, supervisor._reap_all])
def test_the_drain_clears_the_temp_directory_of_a_child_that_exited(reap, tmp_path: Path,
                                                                    monkeypatch):
    """Both reaps call the cleanup, after the pieces are read and before the worktree goes."""
    order = []
    monkeypatch.setattr(piece_report, "final", lambda *a: order.append("final"))

    def reap_held(*_a, **_k):
        order.append(("reap", tmp.exists()))
        raise RuntimeError("reap interrupted")

    monkeypatch.setattr(supervisor.wt_mod, "reap_held", reap_held)
    monkeypatch.setattr(supervisor, "_repo_of", lambda child: child.worktree)
    monkeypatch.setattr(supervisor, "_salvage_items", lambda child: ["GRPH-7"])
    tmp = tmp_path / "child-tmp-x"
    (tmp / "scratch").mkdir(parents=True)
    (tmp / "scratch" / "f").write_text("x")
    beside = tmp_path / "beside"
    beside.write_text("not the child's")
    child = SimpleNamespace(worktree="w", branch="b", base="", adapter="claude", running=False,
                            reaped=False, marker="", tmpdir=tmp)
    wave = SimpleNamespace(failures=[], partition=None)
    reap(wave, [child])
    assert not tmp.exists()
    assert order == ["final", ("reap", False)]
    assert beside.read_text() == "not the child's"


def test_file_limit_pressure_is_reported_once_with_numbers(tmp_path: Path, monkeypatch):
    events = _events(monkeypatch)
    sp._pressure_reported.clear()
    st = SimpleNamespace(f_blocks=1000, f_bavail=900, f_frsize=4096,
                         f_files=1_048_576, f_ffree=164_782)  # 85% of files, 10% of space
    monkeypatch.setattr(os, "statvfs", lambda p: st, raising=False)
    sp.report_tmp_pressure(tmp_path)
    sp.report_tmp_pressure(tmp_path)
    assert [e[0] for e in events] == ["tmp_pressure"]
    kw = events[0][1]
    assert kw["limit"] == "files" and kw["total"] == 1_048_576 and kw["used"] == 883_794
    st.f_ffree = 1_048_576  # back under: a later rise is reported again
    sp.report_tmp_pressure(tmp_path)
    st.f_ffree = 100
    sp.report_tmp_pressure(tmp_path)
    assert len(events) == 2
    sp._pressure_reported.clear()
