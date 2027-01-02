"""GRPH-3781: each child's own TMPDIR, removed after exit; pressure event on the temp folder."""
from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace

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
