"""Create, classify, salvage — and the credential that must not reach a commit.

PRD-22 D-g. The tests that matter here are the ones about a result that reads clean
while being wrong: a worktree called clean with a live seat in it, a salvage that
reports success while the branch already carries the secret, and a removal that
succeeds by forcing away the work salvage exists to keep.
"""

from __future__ import annotations

import json
import os
import signal
import subprocess
import sys
import time
from pathlib import Path

import pytest

import gbfleet
from gbfleet import hostos, observe
from gbfleet.worktree import (
    BranchExists,
    Disposition,
    GitError,
    Orphan,
    ResumeFailed,
    SEAT_FILES,
    branch_name,
    bounce_branch_of,
    choose_resume,
    create,
    is_dirty,
    orphans,
    paths_unchanged,
    porcelain,
    qualify_host,
    reap,
    reap_held,
    resume,
    resume_bounced,
    resume_bounced_apart,
    salvage,
    salvage_message,
    is_salvage_subject,
    agent_slug,
    sweep_worktree_processes,
    _belongs_to_kept,
)

SEAT = SEAT_FILES[0]
SECRET = "gbf_live_seat_do_not_commit"


def _git(cwd: Path, *args: str) -> str:
    return subprocess.run(
        ["git", *args], cwd=str(cwd), capture_output=True, text=True, check=True
    ).stdout


def _plant_seat(wt: Path) -> Path:
    seat = wt / SEAT
    seat.parent.mkdir(parents=True, exist_ok=True)
    seat.write_text(f'{{"apiKey": "{SECRET}"}}\n', encoding="utf-8")
    return seat


# --- naming -----------------------------------------------------------------------


def test_the_branch_is_named_after_the_agent_not_the_item():
    """One worker owns a cluster, not an item, so an item-derived name stops being
    true the moment the cluster changes underneath it."""
    assert branch_name("wave-3", "GRPH-A7") == "gb/wave-3-grph-a7"
    assert branch_name("wave-3", "GRPH-A7") == branch_name("wave-3", "GRPH-A7")
    assert branch_name("wave-3", "GRPH-A7") != branch_name("wave-4", "GRPH-A7")


def test_the_agent_id_is_not_truncated_into_a_collision():
    """The bug a plausible `[:8]` would have shipped.

    Server agent ids are `<TAG>-A<n>`, so every id in a project shares a prefix and
    differs only in a trailing number. Cut at eight characters and `GRPH-A1234` is
    `grph-a12` — the same branch as `GRPH-A12` — which arrives the moment a project
    passes its hundredth agent, and puts two workers on one branch each committing
    onto the other's history.
    """
    assert branch_name("w", "GRPH-A12") != branch_name("w", "GRPH-A1234")
    assert branch_name("w", "GRPH-A1") != branch_name("w", "GRPH-A11")
    assert agent_slug("GRPH-A1234") == "grph-a1234"


def test_an_id_git_would_reject_is_made_safe_rather_than_trusted():
    assert "/" not in agent_slug("GRPH/../../etc")
    assert " " not in branch_name("wave one", "GRPH A1")
    with pytest.raises(ValueError):
        agent_slug("///")


# --- creation ---------------------------------------------------------------------


def test_create_makes_a_worktree_on_its_own_branch(git_repo: Path, tmp_path: Path):
    wt = create(git_repo, tmp_path / "w1", "wave-1", "GRPH-A1")
    assert wt.path.is_dir()
    assert (wt.path / "README.md").exists()
    assert _git(wt.path, "rev-parse", "--abbrev-ref", "HEAD").strip() == wt.branch


def test_an_existing_branch_refuses_rather_than_forcing_or_suffixing(
    git_repo: Path, tmp_path: Path
):
    """Both alternatives are silent: forcing attaches a worker to somebody else's
    history, auto-suffixing makes the name stop identifying the agent."""
    create(git_repo, tmp_path / "w1", "wave-1", "GRPH-A1")
    with pytest.raises(BranchExists) as exc:
        create(git_repo, tmp_path / "w2", "wave-1", "GRPH-A1")
    assert "gb/wave-1-grph-a1" in str(exc.value)
    assert not (tmp_path / "w2").exists()


# --- what "dirty" means -----------------------------------------------------------


def test_a_worktree_holding_only_a_seat_file_is_dirty(git_repo: Path, tmp_path: Path):
    """The definition D-g insists on. A dirty check covering only tracked
    modifications would call this clean while a live credential sat in it."""
    wt = create(git_repo, tmp_path / "w1", "wave-1", "GRPH-A1")
    assert not is_dirty(wt.path)

    _plant_seat(wt.path)
    assert is_dirty(wt.path)
    assert any(SEAT in line for line in porcelain(wt.path))


# --- salvage ----------------------------------------------------------------------


def test_salvage_commits_the_work_and_not_the_credential(git_repo: Path, tmp_path: Path):
    wt = create(git_repo, tmp_path / "w1", "wave-1", "GRPH-A1")
    (wt.path / "feature.py").write_text("print('work')\n", encoding="utf-8")
    _plant_seat(wt.path)

    result = salvage(wt.path)

    assert result.committed and result.commit
    assert "feature.py" in result.files
    assert SEAT not in result.files

    committed = _git(wt.path, "show", "--pretty=format:", "--name-only", result.commit)
    assert "feature.py" in committed
    assert SEAT not in committed

    blob = _git(wt.path, "show", f"{result.commit}:feature.py")
    assert SECRET not in blob
    assert SECRET not in _git(wt.path, "log", "-p", "-1")


def test_is_salvage_subject_matches_only_the_salvage_prefix():
    """GRPH-926. A worker subject must not be classified as salvage or PRs stay closed."""
    assert is_salvage_subject(salvage_message("cursor-agent", ["GRPH-1"]))
    assert is_salvage_subject("WIP: salvaged by gbfleet (fake)")
    assert not is_salvage_subject("GRPH-918: Tracker defaults to Active, not All")
    assert not is_salvage_subject("")


def test_a_tree_holding_only_a_credential_is_not_reported_as_salvaged(
    git_repo: Path, tmp_path: Path
):
    """There is nothing to commit, but the tree was NOT clean. Saying `salvaged` would
    claim a commit that does not exist; saying `clean` would claim a tree that held a
    live seat. It gets its own answer."""
    wt = create(git_repo, tmp_path / "w1", "wave-1", "GRPH-A1")
    _plant_seat(wt.path)

    result = salvage(wt.path)
    assert result.committed is False
    assert result.commit is None


def test_salvage_reports_a_credential_the_worker_committed_itself(
    git_repo: Path, tmp_path: Path
):
    """The case salvage cannot fix, and therefore must not paper over.

    A headless agent that runs `git add -A && git commit` has already put the seat in
    the branch. Salvage's own commit is clean and reporting only that would be true
    and useless — the branch carries the secret either way.
    """
    wt = create(git_repo, tmp_path / "w1", "wave-1", "GRPH-A1")
    _plant_seat(wt.path)
    _git(wt.path, "add", "-A")
    _git(wt.path, "-c", "user.email=w@e.invalid", "-c", "user.name=W", "commit", "-qm", "worker commit")

    (wt.path / "feature.py").write_text("print('more')\n", encoding="utf-8")
    result = salvage(wt.path)

    assert result.committed
    assert SEAT not in result.files
    assert result.credential_in_history == [SEAT], (
        "salvage reported a clean result for a branch that already contains the seat"
    )


def test_salvage_leaves_a_clean_tree_alone(git_repo: Path, tmp_path: Path):
    wt = create(git_repo, tmp_path / "w1", "wave-1", "GRPH-A1")
    before = _git(wt.path, "rev-parse", "HEAD").strip()
    result = salvage(wt.path)
    assert not result.committed
    assert _git(wt.path, "rev-parse", "HEAD").strip() == before


def test_salvage_refuses_a_seat_named_with_backslash_separators(
    git_repo: Path, tmp_path: Path, monkeypatch
):
    """THE CALL (GRPH-588 bounce). Inspect that salvage mentions is_seat_file stayed
    green when leaked used `set(staged) & set(SEAT_FILES)` — git reports forward
    slashes, so the intersection still worked. A backslash staged name is what
    Windows filesystem-derived paths look like.
    """
    from gbfleet import worktree as wtmod

    wt = create(git_repo, tmp_path / "w1", "wave-1", "GRPH-A1")
    (wt.path / "feature.py").write_text("print('work')\n", encoding="utf-8")
    _plant_seat(wt.path)

    real = wtmod._git

    def git(cwd, *args, **kw):
        if args and args[0] == "reset" and "--" in args:
            return ""  # leave the seat in the index
        out = real(cwd, *args, **kw)
        if "--name-only" in args:
            return "\n".join(ln.replace("/", "\\") for ln in out.splitlines())
        return out

    monkeypatch.setattr(wtmod, "_git", git)

    with pytest.raises(GitError, match="reached the index"):
        salvage(wt.path)


# --- reap -------------------------------------------------------------------------


def test_reaping_a_clean_worktree_removes_it(git_repo: Path, tmp_path: Path):
    wt = create(git_repo, tmp_path / "w1", "wave-1", "GRPH-A1")
    reaped = reap(wt)
    assert reaped.disposition is Disposition.CLEAN
    assert reaped.removed
    assert not wt.path.exists()


def test_reaping_a_dirty_worktree_salvages_then_removes(git_repo: Path, tmp_path: Path):
    """Nothing is destroyed: the work is in git, recoverable indefinitely, and the cost
    is a branch rather than a working tree."""
    wt = create(git_repo, tmp_path / "w1", "wave-1", "GRPH-A1")
    (wt.path / "feature.py").write_text("print('work')\n", encoding="utf-8")

    reaped = reap(wt)
    assert reaped.disposition is Disposition.SALVAGED
    assert reaped.removed and not wt.path.exists()
    assert reaped.salvage and reaped.salvage.commit

    kept = _git(git_repo, "show", f"{reaped.branch}:feature.py")
    assert kept == "print('work')\n"
    shape = reaped.diff_shape
    assert shape["files_added"] == 1
    assert "feature.py" in shape["added"]
    assert shape["net_lines"] >= 1
    assert shape["files_deleted"] == 0


def test_after_reap_the_seat_file_is_gone(git_repo: Path, tmp_path: Path):
    """Acceptance walk step 8, including the Cursor case inside the worktree."""
    wt = create(git_repo, tmp_path / "w1", "wave-1", "GRPH-A1")
    (wt.path / "feature.py").write_text("x\n", encoding="utf-8")
    seat = _plant_seat(wt.path)
    assert seat.exists()

    reaped = reap(wt)
    assert reaped.removed
    assert not seat.exists()
    assert not wt.path.exists()
    assert SECRET not in _git(git_repo, "log", "-p", "--all")


def test_a_tree_holding_only_a_seat_reaps_as_its_own_outcome(
    git_repo: Path, tmp_path: Path
):
    wt = create(git_repo, tmp_path / "w1", "wave-1", "GRPH-A1")
    _plant_seat(wt.path)

    reaped = reap(wt)
    assert reaped.disposition is Disposition.ONLY_CREDENTIAL
    assert reaped.removed
    assert not wt.path.exists()


def test_an_unexpected_leftover_is_left_alone_rather_than_forced(
    git_repo: Path, tmp_path: Path, monkeypatch
):
    """`--force` after a salvage that quietly failed deletes the work this design
    exists to keep. Disk growing is a much smaller problem."""
    wt = create(git_repo, tmp_path / "w1", "wave-1", "GRPH-A1")
    (wt.path / "feature.py").write_text("x\n", encoding="utf-8")

    import gbfleet.worktree as mod

    # Something is in the tree AFTER salvage has run. Simulated by making the file
    # appear between the two porcelain calls rather than by breaking salvage, because
    # the point is the reaction, not any particular way of getting there.
    original = mod.porcelain
    calls = {"n": 0}

    def appears_late(path):
        calls["n"] += 1
        if calls["n"] > 1:
            (path / "appeared-late.txt").write_text("?\n", encoding="utf-8")
        return original(path)

    monkeypatch.setattr(mod, "porcelain", appears_late)

    reaped = mod.reap(wt)
    assert reaped.disposition is Disposition.LEFT_DIRTY
    assert not reaped.removed
    assert wt.path.exists(), "forced away a worktree it could not account for"
    assert "not forcing" in reaped.reason


# --- stopping what an ended child left running inside its worktree (GRPH-3289) -------
#
# A builder child that starts a dev server in the background and exits leaves it running
# in its OWN session, out of reach of the group signal, still writing into the worktree —
# so the folder is left behind and blocks the item's rework. These drive real processes:
# the leak is a kernel fact, not a mock, and the sweep must stop it without touching
# anything that works elsewhere.

posix_only = pytest.mark.skipif(hostos.WINDOWS, reason="the cwd sweep is POSIX; Windows skips it")


def _running(pid: int) -> bool:
    """Alive and not a zombie — a corpse still answers `kill(pid, 0)`."""
    return hostos.pid_is_alive(pid) and not hostos.pid_is_zombie(pid)


def _stop_leftovers(*procs) -> None:
    for p in procs:
        pid = p.pid if isinstance(p, subprocess.Popen) else int(p)
        try:
            os.kill(pid, 9)
        except OSError:
            pass
    for p in procs:
        if isinstance(p, subprocess.Popen):
            try:
                p.wait(timeout=5)
            except subprocess.TimeoutExpired:
                pass


#: The ended child's marker in these tests (GRPH-3294). A process carrying it in its
#: environment is proven to be that child's; anything else in the tree is left running.
MARK = "test-marker-0123456789abcdef"


def _marked_env(marker: str | None) -> dict | None:
    if marker is None:
        return None
    return {**os.environ, hostos.CHILD_MARKER_ENV: marker}


def _detached_server(cwd: Path, marker: str | None = None) -> subprocess.Popen:
    """A background process in a session of its own, working at `cwd` — the leaked dev
    server, modelled. `spawn_kwargs` puts it in its own session, so a group signal aimed
    at the child that started it cannot reach it. With `marker`, it carries the ended
    child's environment marker — the proof the sweep stops it on (GRPH-3294)."""
    return subprocess.Popen(
        [sys.executable, "-c", "import time; time.sleep(300)"],
        cwd=str(cwd), stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
        env=_marked_env(marker),
        **hostos.spawn_kwargs(),
    )


# The child starts a server in a NEW session with its working directory inside the
# worktree, publishes the server's pid by rename (existence must mean complete content),
# then exits ('exit') or keeps running until stopped ('sleep').
_CHILD_STARTS_A_SERVER = (
    "import os, subprocess, sys, time\n"
    "server = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(300)'],\n"
    "    cwd=sys.argv[1], start_new_session=True,\n"
    "    stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)\n"
    "tmp = sys.argv[2] + '.tmp'\n"
    "with open(tmp, 'w') as f:\n"
    "    f.write(str(server.pid))\n"
    "os.replace(tmp, sys.argv[2])\n"
    "if sys.argv[3] == 'sleep':\n"
    "    time.sleep(300)\n"
)


def _child_with_server(wt: Path, marker: Path, mode: str, env_marker: str | None = None):
    child = subprocess.Popen(
        [sys.executable, "-c", _CHILD_STARTS_A_SERVER, str(wt), str(marker), mode],
        cwd=str(wt), env=_marked_env(env_marker), **hostos.spawn_kwargs(),
    )
    deadline = time.monotonic() + 20
    while not marker.exists():
        if time.monotonic() > deadline:
            child.kill()
            pytest.fail("the child never started its server")
        time.sleep(0.05)
    return child, int(marker.read_text().strip())


@posix_only
@pytest.mark.parametrize("entry", ["reap", "reap_held", "sweep"])
def test_default_leaves_a_detached_server_running_and_names_it(
    git_repo: Path, tmp_path: Path, entry: str
):
    wt = create(git_repo, tmp_path / "w1", "wave-1", "GRPH-A1")
    server = _detached_server(wt.path)
    try:
        heard = []
        with observe.listening(lambda e, f: heard.append((e, f))):
            if entry == "reap":
                assert reap(wt).removed
            elif entry == "reap_held":
                assert reap_held(wt, "fake").removed
            else:
                sweep = sweep_worktree_processes(wt.path)
                assert sweep.skipped and not sweep.stopped
                assert server.pid in sweep.uncertain

        assert server.poll() is None
        skipped = [f for e, f in heard if e == "worktree_sweep_skipped"]
        assert any(p["pid"] == server.pid for p in skipped[0]["uncertain"])
    finally:
        _stop_leftovers(server)


@posix_only
def test_reap_stops_a_server_the_ended_child_left_and_removes_the_folder(
    git_repo: Path, tmp_path: Path
):
    wt = create(git_repo, tmp_path / "w1", "wave-1", "GRPH-A1")
    child, server_pid = _child_with_server(wt.path, tmp_path / "server.pid", "exit",
                                           env_marker=MARK)
    try:
        child.wait(timeout=20)  # the child exits on its own
        assert _running(server_pid)
        # The server is in a session of its own, so the group signal that could stop the
        # child cannot reach it — the leak this item is about.
        assert os.getpgid(server_pid) != os.getpgid(0)
        reaped = reap(wt, keep_pids=(), marker=MARK)
        assert not _running(server_pid), "the leaked server outlived the reap"
        assert reaped.removed and not wt.path.exists()
    finally:
        _stop_leftovers(child, server_pid)


@posix_only
def test_reap_stops_the_server_after_a_wall_clock_stop_too(git_repo: Path, tmp_path: Path):
    """The same cleanup runs for a child stopped at its wall-clock limit: the group
    signal kills the child but not the server in its own session, and the reap that
    follows stops the server exactly as it does for a child that exited on its own."""
    wt = create(git_repo, tmp_path / "w1", "wave-1", "GRPH-A1")
    child, server_pid = _child_with_server(wt.path, tmp_path / "server.pid", "sleep",
                                           env_marker=MARK)
    try:
        assert _running(server_pid)
        assert os.getpgid(child.pid) != os.getpgid(0)
        os.killpg(os.getpgid(child.pid), 9)  # the wall-clock stop signals the child's group
        child.wait(timeout=20)
        assert _running(server_pid), "the group signal should not have reached the server"
        reaped = reap(wt, keep_pids=(), marker=MARK)
        assert not _running(server_pid), "the reap after a wall-clock stop left the server"
        assert reaped.removed and not wt.path.exists()
    finally:
        _stop_leftovers(child, server_pid)


@posix_only
def test_reap_leaves_processes_in_other_worktrees_and_outside_alone(
    git_repo: Path, tmp_path: Path
):
    wt_a = create(git_repo, tmp_path / "a", "wave-1", "GRPH-A1")
    wt_b = create(git_repo, tmp_path / "b", "wave-1", "GRPH-A2")
    in_a = _detached_server(wt_a.path, marker=MARK)
    in_b = _detached_server(wt_b.path)
    outside = _detached_server(tmp_path)
    try:
        assert _running(in_a.pid) and _running(in_b.pid) and _running(outside.pid)
        reaped = reap(wt_a, keep_pids=[in_b.pid], marker=MARK)
        assert reaped.removed and not wt_a.path.exists()
        assert not _running(in_a.pid), "the server in the reaped tree should be stopped"
        assert _running(in_b.pid), "another child's worktree was signalled"
        assert _running(outside.pid), "a process outside any worktree was signalled"
    finally:
        _stop_leftovers(in_a, in_b, outside)


@posix_only
def test_a_kept_pid_is_never_signalled_even_inside_the_tree(git_repo: Path, tmp_path: Path):
    wt = create(git_repo, tmp_path / "w1", "wave-1", "GRPH-A1")
    proc = _detached_server(wt.path)  # its cwd IS inside the tree
    try:
        sweep = sweep_worktree_processes(wt.path, keep_pids=[proc.pid])
        assert _running(proc.pid), "a live child's pid was signalled despite keep_pids"
        assert proc.pid not in sweep.stopped
    finally:
        _stop_leftovers(proc)


# The live sibling's cwd is B. It starts a sleeper whose cwd is A and waits. The sweep
# of A is handed only the sibling's pid. Keeping that exact pid used to leave the
# sleeper to be killed by cwd, and the sibling's wait then reported -9.
_SIBLING_WAITS_ON_HELPER = (
    "import os, subprocess, sys\n"
    "helper = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(30)'],\n"
    "    cwd=sys.argv[1], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)\n"
    "marker = sys.argv[2]\n"
    "with open(marker + '.tmp', 'w') as f:\n"
    "    f.write(str(helper.pid))\n"
    "os.replace(marker + '.tmp', marker)\n"
    "rc = helper.wait()\n"
    "with open(sys.argv[3], 'w') as f:\n"
    "    f.write(str(rc))\n"
)


def _sibling_waiting(helper_cwd: Path, sibling_cwd: Path, marker: Path, report: Path):
    child = subprocess.Popen(
        [sys.executable, "-c", _SIBLING_WAITS_ON_HELPER,
         str(helper_cwd), str(marker), str(report)],
        cwd=str(sibling_cwd), stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
        **hostos.spawn_kwargs(),
    )
    deadline = time.monotonic() + 20
    while not marker.exists():
        if time.monotonic() > deadline or child.poll() is not None:
            child.kill()
            pytest.fail("the live sibling never started its helper")
        time.sleep(0.05)
    return child, int(marker.read_text().strip())


@posix_only
def test_a_live_siblings_helper_working_inside_the_tree_is_not_signalled(tmp_path: Path):
    """A helper belongs to the live sibling even when its cwd is the tree being swept.

    Reproduced on macOS: directories A and B, a live Python child with cwd B that
    starts a 30s sleeper with cwd A and waits for it, then
    `sweep_worktree_processes(A, keep_pids=[child.pid])`. The sweep kept only the
    exact pid and SIGKILLed by cwd, so the helper landed in `stopped` and the
    parent's wait reported -9. A leak that nobody live owns, in the same tree, is
    still stopped — protecting the sibling is not protecting every process there.
    """
    tree_a = tmp_path / "a"
    tree_b = tmp_path / "b"
    tree_a.mkdir()
    tree_b.mkdir()
    report = tmp_path / "helper-exit"
    child, helper = _sibling_waiting(tree_a, tree_b, tmp_path / "helper.pid", report)
    leak = _detached_server(tree_a, marker=MARK)
    try:
        cwds = hostos.process_cwds([child.pid, helper, leak.pid])
        assert Path(cwds[child.pid]).resolve() == tree_b.resolve(), cwds
        assert Path(cwds[helper]).resolve() == tree_a.resolve(), cwds
        assert Path(cwds[leak.pid]).resolve() == tree_a.resolve(), cwds
        sweep = sweep_worktree_processes(tree_a, keep_pids=[child.pid], marker=MARK)
        reported = report.read_text() if report.exists() else "still waiting"
        assert helper not in sweep.stopped, f"a live sibling's helper was signalled ({reported})"
        assert _running(helper), f"a live sibling's helper was killed ({reported})"
        assert child.poll() is None, f"the live parent exited {child.poll()} ({reported})"
        assert reported == "still waiting", f"the parent saw its helper exit {reported}"
        assert not _running(leak.pid), "a leak that belongs to no live child was left running"
        assert leak.pid in sweep.stopped
    finally:
        _stop_leftovers(child, helper, leak)


@posix_only
def test_an_unreadable_parent_is_left_running_when_a_live_child_is_kept(
    git_repo: Path, tmp_path: Path, monkeypatch
):
    """Not knowing who a process belongs to is not a reason to signal it.

    With a live child in `keep_pids`, a process inside the tree whose parent
    chain cannot be read stays running and is named. Killing it would be the
    sibling-helper bug on a host where `ps` returned nothing.
    """
    wt = create(git_repo, tmp_path / "w1", "wave-1", "GRPH-A1")
    leak = _detached_server(wt.path)
    sibling = _detached_server(tmp_path)  # live, and its cwd is outside the tree
    try:
        monkeypatch.setattr(hostos, "process_parents", lambda: {})
        heard: list = []
        with observe.listening(lambda e, f: heard.append((e, f))):
            sweep = sweep_worktree_processes(wt.path, keep_pids=[sibling.pid], marker=MARK)
        assert _running(leak.pid), "a process whose parent could not be read was killed"
        assert leak.pid in sweep.uncertain
        events = [f for e, f in heard if e == "worktree_sweep"]
        assert events, "the unreadable-parent process was not named"
        assert any(u["pid"] == leak.pid for u in events[0]["uncertain"])
    finally:
        _stop_leftovers(leak, sibling)


def test_belongs_to_kept_walks_the_whole_chain_and_refuses_an_unreadable_one():
    """A grandchild is a descendant. One hop would call it somebody else's."""
    parents = {5: 4, 4: 3, 3: 2, 9: 1, 8: 7}
    assert _belongs_to_kept(5, {3}, parents) is True
    assert _belongs_to_kept(3, {3}, parents) is True
    assert _belongs_to_kept(9, {3}, parents) is False
    assert _belongs_to_kept(8, {3}, {8: 7}) is None  # 7's parent was not readable
    assert _belongs_to_kept(5, {3}, {}) is None


@posix_only
def test_an_unreadable_cwd_is_left_running_and_named(git_repo: Path, tmp_path: Path, monkeypatch):
    wt = create(git_repo, tmp_path / "w1", "wave-1", "GRPH-A1")
    proc = _detached_server(tmp_path)  # a real live process, cwd outside the tree
    try:
        original = hostos.process_cwds

        def unreadable(pids):
            d = original(pids)
            d.pop(proc.pid, None)  # pretend this one's cwd could not be read
            return d

        monkeypatch.setattr(hostos, "process_cwds", unreadable)
        heard: list = []
        with observe.listening(lambda e, f: heard.append((e, f))):
            sweep = sweep_worktree_processes(wt.path, keep_pids=(), marker=MARK)
        assert _running(proc.pid), "a process whose cwd could not be read was killed"
        assert proc.pid in sweep.uncertain
        events = [f for e, f in heard if e == "worktree_sweep"]
        assert events, "the uncertain process was not named in an event"
        assert any(u["pid"] == proc.pid for u in events[0]["uncertain"])
    finally:
        _stop_leftovers(proc)


def test_reap_on_a_platform_that_cannot_read_cwds_skips_the_sweep_and_says_so(
    git_repo: Path, tmp_path: Path, monkeypatch
):
    wt = create(git_repo, tmp_path / "w1", "wave-1", "GRPH-A1")
    monkeypatch.setattr(hostos, "cwd_sweep_supported", lambda: False)
    heard: list = []
    with observe.listening(lambda e, f: heard.append((e, f))):
        reaped = reap(wt, keep_pids=())
    assert reaped.removed and not wt.path.exists()  # the reap itself still works
    events = [f for e, f in heard if e == "worktree_sweep_skipped"]
    assert events, "the skip was not reported — an absence would read as a clean sweep"
    assert events[0]["reason"]


# --- only what is PROVEN to come from the ended child is stopped (GRPH-3294) ---------
#
# A working directory does not show who started a process. The sweep stops a process
# only when its cwd is inside the tree AND its environment carries the ended child's
# marker. Everything else — a person's shell, the sweeper's own parent, another child's
# process, a live sibling's detached helper — is left running. Real processes throughout:
# the ownership question is a kernel fact, not a mock.


@posix_only
def test_an_unmarked_shell_in_the_tree_is_left_running(git_repo: Path, tmp_path: Path):
    """A person's shell that cd'd into the tree died with -9 before the marker gate."""
    wt = create(git_repo, tmp_path / "w1", "wave-1", "GRPH-A1")
    unmarked = {k: v for k, v in os.environ.items() if k != hostos.CHILD_MARKER_ENV}
    shell = subprocess.Popen(
        ["/bin/sh", "-c", "sleep 300"], cwd=str(wt.path), env=unmarked,
        stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
    )
    try:
        sweep = sweep_worktree_processes(wt.path, keep_pids=(), marker=MARK)
        assert shell.poll() is None, "an unmarked shell in the tree was signalled"
        assert shell.pid not in sweep.stopped
        # macOS can withhold the environment of a protected system binary: that
        # shell is then named as uncertain, but the sweep is not skipped (GRPH-3318).
        # A readable, unmarked shell stays out of the uncertain list.
        if sys.platform == "darwin" and shell.pid in sweep.uncertain:
            assert not sweep.skipped
            assert "environment" in sweep.reason
        else:
            assert shell.pid not in sweep.uncertain
    finally:
        _stop_leftovers(shell)


#: The parent works in the tree AND carries the marker — the worst case for the
#: ancestor guard. It starts a marked leak, then its own child runs the sweep. Only
#: keeping the sweeper's ancestors (not just os.getpid()) leaves this parent alive.
_SWEEPER_PARENT = (
    "import json, os, subprocess, sys\n"
    "sys.path.insert(0, sys.argv[1])\n"
    "from gbfleet import hostos\n"
    "leak = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(300)'],\n"
    "    cwd=sys.argv[2], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,\n"
    "    **hostos.spawn_kwargs())\n"
    "with open(sys.argv[3] + '.tmp', 'w') as f:\n"
    "    f.write(str(leak.pid))\n"
    "os.replace(sys.argv[3] + '.tmp', sys.argv[3])\n"
    "swept = subprocess.run([sys.executable, '-c',\n"
    "    'import sys; sys.path.insert(0, sys.argv[1]);'\n"
    "    'from gbfleet.worktree import sweep_worktree_processes;'\n"
    "    's = sweep_worktree_processes(sys.argv[2], keep_pids=(), marker=sys.argv[3]);'\n"
    "    'print(\",\".join(str(p) for p in s.stopped))',\n"
    "    sys.argv[1], sys.argv[2], sys.argv[4]], capture_output=True, text=True)\n"
    "with open(sys.argv[5], 'w') as f:\n"
    "    f.write(json.dumps({'stopped': swept.stdout.strip(), 'rc': swept.returncode,\n"
    "                        'stderr': swept.stderr[-400:]}))\n"
)


@posix_only
def test_the_sweepers_own_parent_in_the_tree_is_left_running(git_repo: Path, tmp_path: Path):
    wt = create(git_repo, tmp_path / "w1", "wave-1", "GRPH-A1")
    src = str(Path(gbfleet.__file__).resolve().parent.parent)
    report = tmp_path / "report.json"
    parent = subprocess.Popen(
        [sys.executable, "-c", _SWEEPER_PARENT, src, str(wt.path),
         str(tmp_path / "leak.pid"), MARK, str(report)],
        cwd=str(wt.path), env=_marked_env(MARK),
        stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
    )
    try:
        rc = parent.wait(timeout=60)
        assert rc == 0, f"the sweeper's own parent died with {rc}"
        payload = json.loads(report.read_text())
        assert payload["rc"] == 0, payload["stderr"]
        leak_pid = int((tmp_path / "leak.pid").read_text().strip())
        assert str(leak_pid) in payload["stopped"].split(",")
        assert str(parent.pid) not in payload["stopped"].split(",")
        assert not _running(leak_pid), "the marked leak outlived the sweep"
    finally:
        _stop_leftovers(parent)
        if (tmp_path / "leak.pid").exists():
            _stop_leftovers(int((tmp_path / "leak.pid").read_text().strip()))


@posix_only
def test_a_process_carrying_another_childs_marker_is_left_running(
    git_repo: Path, tmp_path: Path
):
    wt = create(git_repo, tmp_path / "w1", "wave-1", "GRPH-A1")
    other = _detached_server(wt.path, marker="another-childs-marker")
    try:
        sweep = sweep_worktree_processes(wt.path, keep_pids=(), marker=MARK)
        assert _running(other.pid), "a process carrying another child's marker was signalled"
        assert other.pid not in sweep.stopped
    finally:
        _stop_leftovers(other)


#: A live sibling starts a helper in a NEW session with its own marker, publishes the
#: pid, then exits. The helper's parent chain now ends at pid 1 — the old sweep read
#: that as "belongs to nobody live" and killed it by cwd.
_DETACHER = (
    "import os, subprocess, sys\n"
    "sys.path.insert(0, sys.argv[1])\n"
    "from gbfleet import hostos\n"
    "helper = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(300)'],\n"
    "    cwd=sys.argv[2], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,\n"
    "    **hostos.spawn_kwargs())\n"
    "with open(sys.argv[3] + '.tmp', 'w') as f:\n"
    "    f.write(str(helper.pid))\n"
    "os.replace(sys.argv[3] + '.tmp', sys.argv[3])\n"
)


@posix_only
def test_a_live_siblings_detached_helper_whose_parent_exited_is_left_running(
    git_repo: Path, tmp_path: Path
):
    wt = create(git_repo, tmp_path / "w1", "wave-1", "GRPH-A1")
    src = str(Path(gbfleet.__file__).resolve().parent.parent)
    sibling_marker = "live-siblings-marker"
    detacher = subprocess.Popen(
        [sys.executable, "-c", _DETACHER, src, str(wt.path), str(tmp_path / "helper.pid")],
        cwd=str(tmp_path), env=_marked_env(sibling_marker),
        stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
    )
    try:
        assert detacher.wait(timeout=30) == 0
        helper = int((tmp_path / "helper.pid").read_text().strip())
        assert _running(helper)
        assert hostos.process_parents().get(helper) != detacher.pid, (
            "the helper's parent had not exited"
        )
        sweep = sweep_worktree_processes(wt.path, keep_pids=(), marker=MARK)
        assert _running(helper), "a live sibling's detached helper was signalled"
        assert helper not in sweep.stopped
    finally:
        _stop_leftovers(detacher)
        if (tmp_path / "helper.pid").exists():
            _stop_leftovers(int((tmp_path / "helper.pid").read_text().strip()))


@posix_only
@pytest.mark.parametrize("marker", [None, ""], ids=["no-marker", "empty-marker"])
def test_no_recorded_marker_leaves_every_process_running(
    git_repo: Path, tmp_path: Path, marker
):
    """A child started before this change has no recorded marker: its tree is not swept."""
    wt = create(git_repo, tmp_path / "w1", "wave-1", "GRPH-A1")
    leak = _detached_server(wt.path, marker=MARK)
    try:
        heard: list = []
        with observe.listening(lambda e, f: heard.append((e, f))):
            sweep = sweep_worktree_processes(wt.path, keep_pids=(), marker=marker)
        assert _running(leak.pid), "a process was signalled with no recorded marker"
        assert not sweep.stopped
        assert sweep.skipped and "marker" in sweep.reason
        events = [f for e, f in heard if e == "worktree_sweep_skipped"]
        assert events and "marker" in events[0]["reason"]
    finally:
        _stop_leftovers(leak)


@posix_only
def test_a_locked_worktree_is_not_swept_on_repeated_passes(git_repo: Path, tmp_path: Path):
    """`git worktree lock` means do not touch. The record stays after a refused removal,
    so every later pass would kill again — the sweep must signal nothing, every pass."""
    wt = create(git_repo, tmp_path / "w1", "wave-1", "GRPH-A1")
    leak = _detached_server(wt.path, marker=MARK)
    subprocess.run(["git", "worktree", "lock", str(wt.path)], cwd=str(git_repo),
                   check=True, capture_output=True)
    try:
        for _ in range(2):
            heard: list = []
            with observe.listening(lambda e, f: heard.append((e, f))):
                sweep = sweep_worktree_processes(wt.path, keep_pids=(), marker=MARK)
            assert sweep.skipped and "locked" in sweep.reason
            assert not sweep.stopped
            assert _running(leak.pid), "a process inside a locked worktree was signalled"
            assert any(e == "worktree_sweep_skipped" for e, _ in heard)
    finally:
        subprocess.run(["git", "worktree", "unlock", str(wt.path)], cwd=str(git_repo),
                       check=False, capture_output=True)
        _stop_leftovers(leak)


@posix_only
def test_a_start_time_mismatch_between_proof_and_signal_is_not_signalled(
    git_repo: Path, tmp_path: Path, monkeypatch
):
    """A pid reused between the proof and the kill is a different process."""
    wt = create(git_repo, tmp_path / "w1", "wave-1", "GRPH-A1")
    leak = _detached_server(wt.path, marker=MARK)
    reads: dict[int, int] = {}

    def reused(pid: int):
        reads[pid] = reads.get(pid, 0) + 1
        return "first-start" if reads[pid] == 1 else "second-start"

    try:
        monkeypatch.setattr(hostos, "process_start_token", reused)
        sweep = sweep_worktree_processes(wt.path, keep_pids=(), marker=MARK)
        assert _running(leak.pid), "a pid whose start time changed was signalled"
        assert leak.pid not in sweep.stopped
        assert leak.pid in sweep.uncertain
        assert reads[leak.pid] >= 2, "the start time was not read again before the signal"
    finally:
        _stop_leftovers(leak)


@posix_only
def test_sigterm_goes_first_and_sigkill_only_to_what_outlives_it(
    git_repo: Path, tmp_path: Path, monkeypatch
):
    wt = create(git_repo, tmp_path / "w1", "wave-1", "GRPH-A1")
    polite = _detached_server(wt.path, marker=MARK)
    stubborn = subprocess.Popen(
        [sys.executable, "-c",
         "import signal, time; signal.signal(signal.SIGTERM, signal.SIG_IGN); time.sleep(300)"],
        cwd=str(wt.path), env=_marked_env(MARK),
        stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
        **hostos.spawn_kwargs(),
    )
    real_end = hostos.end_pid
    signalled: list[tuple[int, int]] = []

    def recording(pid: int, sig: int = signal.SIGKILL):
        signalled.append((pid, sig))
        real_end(pid, sig)

    try:
        monkeypatch.setattr(hostos, "end_pid", recording)
        monkeypatch.setattr("gbfleet.worktree.SWEEP_TERM_WAIT", 0.5)
        sweep = sweep_worktree_processes(wt.path, keep_pids=(), marker=MARK)
        assert not sweep.skipped, sweep.reason
        assert {polite.pid, stubborn.pid} <= set(sweep.stopped)
        assert not _running(polite.pid) and not _running(stubborn.pid)
        first = {}
        for pid, sig in signalled:
            first.setdefault(pid, sig)
        assert first[polite.pid] == signal.SIGTERM, "SIGTERM did not go first"
        assert first[stubborn.pid] == signal.SIGTERM, "SIGTERM did not go first"
        assert (polite.pid, signal.SIGKILL) not in signalled, (
            "SIGKILL went to a process that had already exited on SIGTERM"
        )
        assert (stubborn.pid, signal.SIGKILL) in signalled, (
            "what outlived SIGTERM was not SIGKILLed"
        )
    finally:
        _stop_leftovers(polite, stubborn)


@posix_only
@pytest.mark.parametrize("term_wait", [0, 0.5], ids=["escalation", "term_wait"])
def test_reaped_during_state_lookup_is_a_successful_sweep(
    tmp_path: Path, monkeypatch, term_wait: float
):
    proc = _detached_server(tmp_path, marker=MARK)
    read_state = hostos.pid_zombie_status

    def reap_before_ps(pid: int):
        # The sweep has already seen a live PID. Reap it before the real ps
        # sees the vanished process, as an init process can do on Linux.
        assert proc.wait(timeout=5) == -signal.SIGTERM
        return read_state(pid)

    try:
        monkeypatch.setattr(hostos, "own_live_pids", lambda: [proc.pid])
        monkeypatch.setattr(hostos, "pid_zombie_status", reap_before_ps)
        monkeypatch.setattr("gbfleet.worktree.SWEEP_TERM_WAIT", term_wait)
        heard = []
        with observe.listening(lambda e, f: heard.append((e, f))):
            sweep = sweep_worktree_processes(tmp_path, keep_pids=(), marker=MARK)
        assert not sweep.skipped, sweep.reason
        assert sweep.stopped == (proc.pid,)
        assert any(e == "worktree_sweep" and f["stopped"] == [proc.pid] for e, f in heard)
        assert not any(e == "worktree_sweep_skipped" for e, _ in heard)
    finally:
        if proc.poll() is None:
            _stop_leftovers(proc)


@posix_only
@pytest.mark.parametrize("term_wait", [0, 0.5], ids=["escalation", "term_wait"])
def test_failed_state_lookup_after_sigterm_skips_escalation(
    tmp_path: Path, monkeypatch, term_wait: float
):
    proc = _detached_server(tmp_path, marker=MARK)
    signals = []
    real_run = hostos.subprocess.run

    def end_pid(pid, sig=signal.SIGKILL):
        signals.append((pid, sig))
        if sig == signal.SIGTERM:
            proc.terminate()
            # Leave the exited child unreaped so kill(pid, 0) still succeeds.
            deadline = time.monotonic() + 5
            while not hostos.pid_is_zombie(pid):
                assert time.monotonic() < deadline
                time.sleep(0.01)
            monkeypatch.setattr(hostos.subprocess, "run", fail_state)

    def fail_state(argv, *args, **kwargs):
        if argv == ["ps", "-o", "state=", "-p", str(proc.pid)]:
            return subprocess.CompletedProcess(argv, 1, stdout="", stderr="")
        return real_run(argv, *args, **kwargs)

    try:
        monkeypatch.setattr(hostos, "own_live_pids", lambda: [proc.pid])
        monkeypatch.setattr(hostos, "end_pid", end_pid)
        monkeypatch.setattr("gbfleet.worktree.SWEEP_TERM_WAIT", term_wait)
        monkeypatch.setattr("gbfleet.worktree.SWEEP_EXIT_WAIT", 0)
        heard = []
        with observe.listening(lambda e, f: heard.append((e, f))):
            sweep = sweep_worktree_processes(tmp_path, keep_pids=(), marker=MARK)
        assert signals == [(proc.pid, signal.SIGTERM)]
        assert sweep.skipped and "state" in sweep.reason
        assert sweep.stopped == (proc.pid,)
        event = next(f for e, f in heard if e == "worktree_sweep_skipped")
        assert event["reason"] == sweep.reason
        assert event["stopped"] == [proc.pid] and event["stopped_count"] == 1
    finally:
        _stop_leftovers(proc)


@posix_only
def test_events_name_pid_and_program_only_never_arguments_or_environment(
    git_repo: Path, tmp_path: Path, monkeypatch
):
    """A fake secret in an argument and in the environment appears in no event."""
    wt = create(git_repo, tmp_path / "w1", "wave-1", "GRPH-A1")
    fake_secret = "FAKE-SECRET-do-not-log-8f3a"
    stopped_leak = subprocess.Popen(
        [sys.executable, "-c", "import time; time.sleep(300)", fake_secret],
        cwd=str(wt.path), env={**_marked_env(MARK), "FAKE_SECRET": fake_secret},
        stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
        **hostos.spawn_kwargs(),
    )
    uncertain_proc = subprocess.Popen(
        [sys.executable, "-c", "import time; time.sleep(300)", fake_secret],
        cwd=str(tmp_path), env={"FAKE_SECRET": fake_secret},
        stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
        **hostos.spawn_kwargs(),
    )
    try:
        original = hostos.process_cwds

        def unreadable(pids):
            d = original(pids)
            d.pop(uncertain_proc.pid, None)
            return d

        # The sweep names every own process whose cwd cannot be read, including
        # host processes this test did not start. CI failed `assert entry["name"]`
        # with None when one of those had no readable program name, while the
        # planted secret was still absent from the event.
        monkeypatch.setattr(
            hostos, "own_live_pids",
            lambda: [stopped_leak.pid, uncertain_proc.pid],
        )
        monkeypatch.setattr(hostos, "process_cwds", unreadable)
        heard: list = []
        with observe.listening(lambda e, f: heard.append((e, f))):
            sweep = sweep_worktree_processes(wt.path, keep_pids=(), marker=MARK)
        assert stopped_leak.pid in sweep.stopped
        assert uncertain_proc.pid in sweep.uncertain
        assert heard, "the sweep emitted no event at all"
        blob = json.dumps(heard)
        assert fake_secret not in blob, "an event carried an argument or environment secret"
        for _, fields in heard:
            for entry in fields.get("uncertain", []):
                assert set(entry) == {"pid", "name"}
                assert entry["name"] and fake_secret not in str(entry["name"])
    finally:
        _stop_leftovers(stopped_leak, uncertain_proc)


@posix_only
def test_events_list_at_most_twenty_processes_with_the_full_count(
    git_repo: Path, tmp_path: Path, monkeypatch
):
    wt = create(git_repo, tmp_path / "w1", "wave-1", "GRPH-A1")
    pids = list(range(900001, 900026))
    monkeypatch.setattr(hostos, "own_live_pids", lambda: pids)
    monkeypatch.setattr(hostos, "pid_is_alive", lambda p: True)
    monkeypatch.setattr(hostos, "pid_zombie_status", lambda p: False)
    monkeypatch.setattr(hostos, "process_name", lambda p: "python")
    monkeypatch.setattr(hostos, "process_cwds", lambda ps: {})
    heard: list = []
    with observe.listening(lambda e, f: heard.append((e, f))):
        sweep = sweep_worktree_processes(wt.path, keep_pids=(), marker=MARK)
    assert len(sweep.uncertain) == 25
    event = [f for e, f in heard if e == "worktree_sweep"][0]
    assert len(event["uncertain"]) == 20
    assert event["uncertain_count"] == 25

    monkeypatch.setattr(hostos, "process_cwds", lambda ps: {p: str(wt.path) for p in ps})
    monkeypatch.setattr(hostos, "process_env_marker", lambda p: MARK)
    monkeypatch.setattr(hostos, "process_has_controlling_tty", lambda p: False)
    monkeypatch.setattr(hostos, "process_start_token", lambda p: "t")
    monkeypatch.setattr(hostos, "end_pid", lambda p, sig=signal.SIGKILL: None)
    monkeypatch.setattr("gbfleet.worktree.SWEEP_TERM_WAIT", 0.05)
    monkeypatch.setattr("gbfleet.worktree.SWEEP_EXIT_WAIT", 0.05)
    heard = []
    with observe.listening(lambda e, f: heard.append((e, f))):
        sweep = sweep_worktree_processes(wt.path, keep_pids=(), marker=MARK)
    assert len(sweep.stopped) == 25
    event = [f for e, f in heard if e == "worktree_sweep"][0]
    assert len(event["stopped"]) == 20
    assert event["stopped_count"] == 25


class _NoProcPath(type(Path())):
    """A Path with /proc hidden, so the ps/lsof branch runs on Linux as well as macOS."""

    def is_dir(self):
        if str(self) == "/proc":
            return False
        return super().is_dir()


@posix_only
@pytest.mark.parametrize("tool", ["ps", "lsof"])
@pytest.mark.parametrize("behaviour", ["hang", "fail"])
def test_a_hung_or_failed_process_tool_signals_nothing_and_reports_skipped(
    git_repo: Path, tmp_path: Path, monkeypatch, tool: str, behaviour: str
):
    """A fake tool that hangs and one that fails: nothing is signalled, and the skip
    is reported with a reason — a failed `ps` used to read as a clean sweep."""
    wt = create(git_repo, tmp_path / "w1", "wave-1", "GRPH-A1")
    leak = _detached_server(wt.path, marker=MARK)
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    fake = bin_dir / tool
    fake.write_text(
        "#!/bin/sh\nsleep 30\n" if behaviour == "hang"
        else "#!/bin/sh\necho 'noisy secret output'\nexit 1\n",
        encoding="utf-8",
    )
    fake.chmod(0o755)
    monkeypatch.setenv("PATH", f"{bin_dir}:{os.environ['PATH']}")
    monkeypatch.setattr(hostos, "Path", _NoProcPath)
    monkeypatch.setattr(hostos, "PROC_TOOL_TIMEOUT", 0.5)
    signalled: list[int] = []
    monkeypatch.setattr(hostos, "end_pid",
                        lambda p, sig=signal.SIGKILL: signalled.append(p))
    try:
        heard: list = []
        with observe.listening(lambda e, f: heard.append((e, f))):
            sweep = sweep_worktree_processes(wt.path, keep_pids=(), marker=MARK)
        assert sweep.skipped and sweep.reason
        assert not sweep.stopped and signalled == []
        assert _running(leak.pid), "a tool failure still signalled a process"
        events = [f for e, f in heard if e == "worktree_sweep_skipped"]
        assert events and events[0]["reason"]
        assert "noisy secret" not in json.dumps(heard)
    finally:
        _stop_leftovers(leak)


@posix_only
@pytest.mark.parametrize("location", ["argument", "unrelated_environment_value"])
def test_marker_text_outside_the_marker_entry_does_not_prove_ownership(
    tmp_path: Path, monkeypatch, location: str
):
    """Neither argv nor a space inside another variable's value starts an entry."""
    marker = "a" * 32
    token = f"{hostos.CHILD_MARKER_ENV}={marker}"
    argv = [sys.executable, "-c", "import time; time.sleep(60)"]
    env = {}
    if location == "argument":
        argv.append(token)
    else:
        env["EXAMPLE"] = f"text {token}"
    proc = subprocess.Popen(
        argv, cwd=str(tmp_path), env=env,
        stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
    )
    signalled: list[int] = []
    monkeypatch.setattr(
        hostos, "end_pid", lambda p, sig=signal.SIGKILL: signalled.append(p))
    try:
        # macOS makes the environment readable a few ms after Popen returns; reading
        # immediately raced it and failed 10 of 12 reruns (GRPH-3298). Wait for the
        # kernel record to be readable before asserting what it does NOT contain.
        deadline = time.monotonic() + 10
        while hostos.process_env_marker(proc.pid) is None:
            if time.monotonic() > deadline:
                pytest.fail("the process environment never became readable")
            time.sleep(0.02)
        assert hostos.process_env_marker(proc.pid) == ""
        sweep = sweep_worktree_processes(tmp_path, keep_pids=(), marker=marker)
        assert not sweep.skipped, sweep.reason
        assert proc.pid not in sweep.stopped
        assert proc.pid not in sweep.uncertain
        assert signalled == []
        assert proc.poll() is None
    finally:
        _stop_leftovers(proc)


@posix_only
@pytest.mark.parametrize("entry", ["reap", "reap_held"])
def test_a_sweep_that_raises_still_salvages_the_childs_work(
    git_repo: Path, tmp_path: Path, monkeypatch, entry: str
):
    """GRPH-3298 defect 1: a host-wide read raised and the exception left reap before
    salvage, so the child's uncommitted work never reached its branch. The sweep is
    best-effort; the salvage must happen anyway, and the skip is recorded with a reason.

    Sabotage: drop the try/except around the sweep in `reap` and this raises.
    """
    wt = create(git_repo, tmp_path / "w1", "wave-1", "GRPH-A1")
    (wt.path / "wip.py").write_text("x = 1\n", encoding="utf-8")

    def boom(*_a, **_k):
        raise RuntimeError("a host-wide read blew up")

    monkeypatch.setattr(gbfleet.worktree, "sweep_worktree_processes", boom)
    heard: list = []
    with observe.listening(lambda e, f: heard.append((e, f))):
        if entry == "reap":
            result = reap(wt, keep_pids=(), marker=MARK)
        else:
            result = reap_held(wt, "fake", ["GRPH-A1"], keep_pids=(), marker=MARK)
    assert result.removed
    assert result.salvage and result.salvage.committed, "the work was not salvaged"
    skipped = [f for e, f in heard if e == "worktree_sweep_skipped"]
    assert skipped and "RuntimeError" in skipped[0]["reason"], heard


@posix_only
def test_a_process_with_a_controlling_terminal_is_left_running_and_named(
    git_repo: Path, tmp_path: Path
):
    """A person's shell can inherit the marker through a tmux server the child started.
    Even carrying the marker, a process with a controlling terminal is left running and
    named — while a genuine leftover without one in the same tree is still stopped."""
    from tests.test_hostos import _pty_child

    wt = create(git_repo, tmp_path / "w1", "wave-1", "GRPH-A1")
    shell, master = _pty_child(wt.path, marker=MARK)
    leak = _detached_server(wt.path, marker=MARK)
    try:
        sweep = sweep_worktree_processes(wt.path, keep_pids=(), marker=MARK)
        assert not sweep.skipped, sweep.reason
        assert shell.pid not in sweep.stopped
        assert shell.pid in sweep.uncertain, "the interactive shell was not named as left running"
        assert leak.pid in sweep.stopped, "a genuine leftover was spared along with the shell"
        assert shell.poll() is None
        assert not _running(leak.pid)
    finally:
        os.close(master)
        _stop_leftovers(shell, leak)


@posix_only
@pytest.mark.parametrize("failed_read", [1, 2], ids=["initial", "before_sigterm"])
def test_a_failed_start_lookup_skips_the_sweep_before_signalling_either_process(
    tmp_path: Path, monkeypatch, failed_read: int
):
    first = _detached_server(tmp_path, marker=MARK)
    second = _detached_server(tmp_path, marker=MARK)
    try:
        monkeypatch.setattr(hostos, "own_live_pids", lambda: [first.pid, second.pid])
        real_run = hostos.subprocess.run
        # Fail the last initial lookup or the first check immediately before SIGTERM.
        victim = second if failed_read == 1 else first
        reads = 0

        def run(argv, *args, **kwargs):
            nonlocal reads
            if argv == ["ps", "-o", "lstart=", "-p", str(victim.pid)]:
                reads += 1
                if reads == failed_read:
                    return subprocess.CompletedProcess(argv, 1, stdout="", stderr="")
            return real_run(argv, *args, **kwargs)

        monkeypatch.setattr(hostos.subprocess, "run", run)
        signalled = []
        monkeypatch.setattr(hostos, "end_pid", lambda pid, sig=None: signalled.append(pid))
        monkeypatch.setattr("gbfleet.worktree.SWEEP_TERM_WAIT", 0)
        monkeypatch.setattr("gbfleet.worktree.SWEEP_EXIT_WAIT", 0)
        heard = []
        with observe.listening(lambda e, f: heard.append((e, f))):
            sweep = sweep_worktree_processes(tmp_path, keep_pids=(), marker=MARK)
        assert sweep.skipped and "start" in sweep.reason
        assert victim.pid in sweep.uncertain
        assert not sweep.stopped and signalled == []
        assert first.poll() is None and second.poll() is None
        assert any(e == "worktree_sweep_skipped" and f["reason"] == sweep.reason
                   for e, f in heard)
    finally:
        _stop_leftovers(first, second)


@posix_only
def test_an_unreadable_environment_leaves_that_process_running_and_stops_the_proven_one(
    git_repo: Path, tmp_path: Path, monkeypatch
):
    """GRPH-3318: one unreadable live environment demotes only that process. The
    proven leftover beside it is still stopped — on macOS a protected `/bin/sh` in
    the folder used to disarm the whole sweep."""
    wt = create(git_repo, tmp_path / "w1", "wave-1", "GRPH-A1")
    marked = _detached_server(wt.path, marker=MARK)
    victim = _detached_server(wt.path)
    try:
        real_marker = hostos.process_env_marker

        def marker(pid: int):
            return None if pid == victim.pid else real_marker(pid)

        monkeypatch.setattr(hostos, "process_env_marker", marker)
        heard: list = []
        with observe.listening(lambda e, f: heard.append((e, f))):
            sweep = sweep_worktree_processes(wt.path, keep_pids=(), marker=MARK)
        assert not sweep.skipped, sweep.reason
        assert sweep.stopped == (marked.pid,)
        assert not _running(marked.pid), "the proven leftover was left running"
        assert _running(victim.pid), "a process whose environment could not be read was signalled"
        assert victim.pid in sweep.uncertain
        assert marked.pid not in sweep.uncertain
        assert "environment" in sweep.reason
        events = [f for e, f in heard if e == "worktree_sweep"]
        assert events and "environment" in events[0]["reason"]
        assert any(u["pid"] == victim.pid for u in events[0]["uncertain"])
        assert not any(e == "worktree_sweep_skipped" for e, _ in heard)
    finally:
        _stop_leftovers(marked, victim)


@posix_only
def test_only_an_unreadable_process_in_the_folder_signals_nothing(
    git_repo: Path, tmp_path: Path, monkeypatch
):
    """Nothing proven means nothing signalled — the unreadable process is named,
    not killed, and the sweep says why it was left running."""
    wt = create(git_repo, tmp_path / "w1", "wave-1", "GRPH-A1")
    victim = _detached_server(wt.path)
    try:
        monkeypatch.setattr(hostos, "process_env_marker", lambda pid: None)
        signalled: list[int] = []
        monkeypatch.setattr(
            hostos, "end_pid", lambda p, sig=signal.SIGKILL: signalled.append(p))
        sweep = sweep_worktree_processes(wt.path, keep_pids=(), marker=MARK)
        assert not sweep.stopped and signalled == []
        assert victim.pid in sweep.uncertain
        assert _running(victim.pid)
        assert "environment" in sweep.reason
    finally:
        _stop_leftovers(victim)


# macOS hides the environment of its own protected binaries even from their owner:
# this child's `/bin/sleep` carries the marker, but no sweep can read it (GRPH-3318).
_CHILD_STARTS_A_PROTECTED_SLEEP = (
    "import os, subprocess, sys\n"
    "server = subprocess.Popen(['/bin/sleep', '300'],\n"
    "    cwd=sys.argv[1], start_new_session=True,\n"
    "    stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)\n"
    "tmp = sys.argv[2] + '.tmp'\n"
    "with open(tmp, 'w') as f:\n"
    "    f.write(str(server.pid))\n"
    "os.replace(tmp, sys.argv[2])\n"
)


@pytest.mark.skipif(sys.platform != "darwin",
                    reason="only macOS withholds a protected binary's environment")
def test_macos_protected_sleep_beside_a_proven_leftover(git_repo: Path, tmp_path: Path):
    """The real thing, no mock: a `/bin/sleep` the ended child started stays running
    and named, while the proven leftover beside it is stopped."""
    wt = create(git_repo, tmp_path / "w1", "wave-1", "GRPH-A1")
    pidfile = tmp_path / "sleep.pid"
    child = subprocess.Popen(
        [sys.executable, "-c", _CHILD_STARTS_A_PROTECTED_SLEEP, str(wt.path), str(pidfile)],
        cwd=str(wt.path), env=_marked_env(MARK), **hostos.spawn_kwargs(),
    )
    deadline = time.monotonic() + 20
    while not pidfile.exists():
        if time.monotonic() > deadline:
            child.kill()
            pytest.fail("the child never started its /bin/sleep")
        time.sleep(0.05)
    sleep_pid = int(pidfile.read_text().strip())
    proven = _detached_server(wt.path, marker=MARK)
    try:
        child.wait(timeout=20)
        assert hostos.process_env_marker(sleep_pid) is None, (
            "macOS showed the protected binary's environment — the premise is gone"
        )
        sweep = sweep_worktree_processes(wt.path, keep_pids=(), marker=MARK)
        assert not sweep.skipped, sweep.reason
        assert sweep.stopped == (proven.pid,)
        assert not _running(proven.pid), "the proven leftover was left running"
        assert _running(sleep_pid), "the protected /bin/sleep was signalled"
        assert sleep_pid in sweep.uncertain
        assert "environment" in sweep.reason
    finally:
        _stop_leftovers(child, proven, sleep_pid)


# --- orphans ----------------------------------------------------------------------


def test_orphans_lists_salvaged_branches_and_not_attached_ones(
    git_repo: Path, tmp_path: Path
):
    live = create(git_repo, tmp_path / "live", "wave-1", "GRPH-A1")
    dead = create(git_repo, tmp_path / "dead", "wave-1", "GRPH-A2")
    (dead.path / "feature.py").write_text("x\n", encoding="utf-8")
    reap(dead)

    found = orphans(git_repo)
    names = [o.branch for o in found]
    assert dead.branch in names
    assert live.branch not in names, "a branch with a live worktree is not an orphan"

    row = next(o for o in found if o.branch == dead.branch)
    assert isinstance(row, Orphan)
    assert row.salvaged
    assert row.commit


def test_orphans_ignores_branches_that_are_not_ours(git_repo: Path, tmp_path: Path):
    _git(git_repo, "branch", "feature/human-work")
    dead = create(git_repo, tmp_path / "dead", "wave-1", "GRPH-A2")
    (dead.path / "f.py").write_text("x\n", encoding="utf-8")
    reap(dead)

    names = [o.branch for o in orphans(git_repo)]
    assert names == [dead.branch]


def test_a_branch_with_no_salvage_commit_is_listed_but_not_called_salvaged(
    git_repo: Path, tmp_path: Path
):
    """A worker that exited cleanly having committed its own work leaves a branch with
    no WIP commit. It is still an orphan the planner may want to resume — reporting
    only salvaged branches would hide the tidiest workers."""
    wt = create(git_repo, tmp_path / "w1", "wave-1", "GRPH-A1")
    (wt.path / "f.py").write_text("x\n", encoding="utf-8")
    _git(wt.path, "add", "-A")
    _git(wt.path, "-c", "user.email=w@e.invalid", "-c", "user.name=W", "commit", "-qm", "real work")
    reap(wt)

    row = next(o for o in orphans(git_repo) if o.branch == wt.branch)
    assert row.salvaged is False
    assert row.subject == "real work"


def test_resume_checks_out_the_salvage_branch_not_head(git_repo: Path, tmp_path: Path):
    """P30 D9. Overnight retries used to cut from HEAD and redo the work."""
    wt = create(git_repo, tmp_path / "dead", "wave-1", "GRPH-A2")
    (wt.path / "wip.py").write_text("keep-me\n", encoding="utf-8")
    reaped = reap(wt, message=salvage_message("fake", ["GRPH-1"]))
    assert reaped.removed and not wt.path.exists()

    found = orphans(git_repo)
    row = next(o for o in found if o.branch == wt.branch)
    assert row.item_keys == ("GRPH-1",)
    assert row.salvaged

    picked = choose_resume(found, {"GRPH-1": {"status": "next", "claimed_by": ""}})
    assert [o.branch for o in picked] == [wt.branch]

    again = resume(git_repo, tmp_path / "again", row)
    assert again.branch == wt.branch
    assert (again.path / "wip.py").read_text(encoding="utf-8") == "keep-me\n"


def test_choose_resume_skips_done_review_claimed_and_blocked(git_repo: Path, tmp_path: Path):
    wt = create(git_repo, tmp_path / "dead", "wave-1", "GRPH-A2")
    (wt.path / "wip.py").write_text("x\n", encoding="utf-8")
    reap(wt, message=salvage_message("fake", ["GRPH-1"]))
    found = orphans(git_repo)
    for status in ("done", "review", "blocked"):
        assert choose_resume(found, {"GRPH-1": {"status": status}}) == []
    assert choose_resume(found, {"GRPH-1": {"status": "next", "claimed_by": "AGT"}}) == []
    assert choose_resume(found, {}) == []  # unknown item: do not resume


def test_choose_resume_eligible_for_in_progress_without_holder(git_repo: Path, tmp_path: Path):
    """GRPH-850: in_progress with no claimed_by is eligible — the holder died and the
    server has not yet requeued, or the item was left in this state by a bug."""
    wt = create(git_repo, tmp_path / "dead", "wave-1", "GRPH-A2")
    (wt.path / "wip.py").write_text("x\n", encoding="utf-8")
    reap(wt, message=salvage_message("fake", ["GRPH-1"]))
    found = orphans(git_repo)
    picked = choose_resume(found, {"GRPH-1": {"status": "in_progress", "claimed_by": ""}})
    assert [o.branch for o in picked] == [wt.branch]


def test_choose_resume_skips_in_progress_with_live_holder(git_repo: Path, tmp_path: Path):
    """GRPH-850: in_progress with a recent claimed_at and a holder is NOT eligible."""
    import time
    wt = create(git_repo, tmp_path / "dead", "wave-1", "GRPH-A2")
    (wt.path / "wip.py").write_text("x\n", encoding="utf-8")
    reap(wt, message=salvage_message("fake", ["GRPH-1"]))
    found = orphans(git_repo)
    now = int(time.time())
    picked = choose_resume(
        found,
        {"GRPH-1": {"status": "in_progress", "claimed_by": "GRPH-A99", "claimed_at": now}},
        lease_seconds=1800,
    )
    assert picked == []


def test_choose_resume_eligible_for_in_progress_with_stale_lease(git_repo: Path, tmp_path: Path):
    """GRPH-850: in_progress whose claimed_at is older than lease_seconds IS eligible —
    the holder's lease has expired and the item is claimable on the server by the same clock."""
    import time
    wt = create(git_repo, tmp_path / "dead", "wave-1", "GRPH-A2")
    (wt.path / "wip.py").write_text("x\n", encoding="utf-8")
    reap(wt, message=salvage_message("fake", ["GRPH-1"]))
    found = orphans(git_repo)
    now = int(time.time())
    stale_claimed_at = now - 3600  # 1 hour ago, well past the 30-min default lease
    picked = choose_resume(
        found,
        {"GRPH-1": {"status": "in_progress", "claimed_by": "GRPH-A99", "claimed_at": stale_claimed_at}},
        lease_seconds=1800,
    )
    assert [o.branch for o in picked] == [wt.branch]


def test_bounce_branch_of_needs_both_the_reason_and_the_ref():
    """Sabotage: treat any recorded branch as a bounce — first spawn resumes a
    leftover ref and never cuts from the base."""
    assert bounce_branch_of(None) == ""
    assert bounce_branch_of({}) == ""
    assert bounce_branch_of({"branch": "gb/w-1"}) == ""
    assert bounce_branch_of({"bounce_reason": "tests"}) == ""
    assert bounce_branch_of({"branch": "gb/w-1", "bounce_reason": "tests"}) == "gb/w-1"
    assert bounce_branch_of({"branch": "  ", "bounce_reason": "tests"}) == ""


def test_resume_bounced_checks_out_the_existing_head_and_merges_the_base(
    git_repo: Path, tmp_path: Path
):
    """GRPH-1031. A bounce of a pushed PR is not a salvage. The next spawn must
    resume THAT head, merged with main, not cut a sibling from main.

    Sabotage: `worktree add -b` from HEAD — kept.py is missing and this fails.
    Sabotage: checkout without merging — later.py is missing and this fails.
    """
    wt = create(git_repo, tmp_path / "round1", "wave-1", "GRPH-A2")
    (wt.path / "kept.py").write_text("round-1\n", encoding="utf-8")
    _git(wt.path, "add", "-A")
    _git(wt.path, "-c", "user.email=w@e.invalid", "-c", "user.name=W",
         "commit", "-qm", "round 1")
    reap(wt)
    assert not wt.path.exists()

    (git_repo / "later.py").write_text("from-main\n", encoding="utf-8")
    _git(git_repo, "add", "later.py")
    _git(git_repo, "commit", "-qm", "main moved")

    again = resume_bounced(git_repo, tmp_path / "round2", wt.branch, base="HEAD")
    assert again.branch == wt.branch
    assert (again.path / "kept.py").read_text(encoding="utf-8") == "round-1\n"
    assert (again.path / "later.py").read_text(encoding="utf-8") == "from-main\n"


def test_resume_bounced_refuses_a_missing_branch(git_repo: Path, tmp_path: Path):
    with pytest.raises(ResumeFailed):
        resume_bounced(git_repo, tmp_path / "nope", "gb/does-not-exist", base="HEAD")


def _branch_at(repo: Path, name: str, filename: str, body: str) -> None:
    _git(repo, "checkout", "-q", "-b", name, "HEAD")
    (repo / filename).write_text(body, encoding="utf-8")
    _git(repo, "add", filename)
    _git(repo, "commit", "-qm", f"{filename}: work")
    _git(repo, "checkout", "-q", "-")


def test_resume_bounced_apart_leaves_an_occupied_directory_untouched(
    git_repo: Path, tmp_path: Path,
):
    """GRPH-3283. The preferred `<wave>-<slot>-bounce` is used when it is free.
    When it already holds another checkout, including uncommitted changes, the
    next branch is checked out beside it and that directory is not reused,
    overwritten or removed.

    Sabotage: make `resume_bounced_apart` call `resume_bounced` on the preferred
    path only. The second call raises ResumeFailed and this fails.
    """
    _branch_at(git_repo, "gb/watch-747bcaaa747bcaaa-1", "a.py", "from-a\n")
    _branch_at(git_repo, "gb/watch-1544f9d91544f9d9-1", "b.py", "from-b\n")
    workspace = tmp_path / "ws"
    workspace.mkdir()
    first = resume_bounced_apart(
        git_repo, workspace, "watch", "1", "gb/watch-747bcaaa747bcaaa-1", base="HEAD",
    )
    assert first.path.name == "watch-1-bounce"
    assert (first.path / "a.py").read_text(encoding="utf-8") == "from-a\n"
    (first.path / "notes.txt").write_text("uncommitted\n", encoding="utf-8")

    second = resume_bounced_apart(
        git_repo, workspace, "watch", "1", "gb/watch-1544f9d91544f9d9-1", base="HEAD",
    )
    assert second.path.name == "watch-1-bounce-2"
    assert second.path != first.path
    assert second.branch == "gb/watch-1544f9d91544f9d9-1"
    assert (second.path / "b.py").read_text(encoding="utf-8") == "from-b\n"
    assert first.path.is_dir()
    assert (first.path / "notes.txt").read_text(encoding="utf-8") == "uncommitted\n"
    assert (first.path / "a.py").read_text(encoding="utf-8") == "from-a\n"


def test_paths_unchanged_is_true_only_for_the_named_files(git_repo: Path):
    """GRPH-1032. Merging main into a signed branch must not look like a new review when
    the item's own files are byte-identical. Empty paths cannot prove that.
    """
    old = _git(git_repo, "rev-parse", "HEAD").strip()
    (git_repo / "item.py").write_text("mine\n", encoding="utf-8")
    _git(git_repo, "add", "item.py")
    _git(git_repo, "commit", "-qm", "item")
    reviewed = _git(git_repo, "rev-parse", "HEAD").strip()
    (git_repo / "other.py").write_text("main\n", encoding="utf-8")
    _git(git_repo, "add", "other.py")
    _git(git_repo, "commit", "-qm", "main moved")
    head = _git(git_repo, "rev-parse", "HEAD").strip()

    assert paths_unchanged(git_repo, reviewed, head, ["item.py"])
    assert not paths_unchanged(git_repo, reviewed, head, ["other.py"])
    assert not paths_unchanged(git_repo, reviewed, head, ["item.py", "other.py"])
    assert not paths_unchanged(git_repo, reviewed, head, [])
    assert not paths_unchanged(git_repo, old, head, ["item.py"])


def test_resume_refuses_when_the_branch_is_not_a_descendant(
    git_repo: Path, tmp_path: Path
):
    """Recorded salvage commit no longer on the branch → spawn from HEAD, leave the ref."""
    wt = create(git_repo, tmp_path / "dead", "wave-1", "GRPH-A2")
    (wt.path / "wip.py").write_text("x\n", encoding="utf-8")
    reap(wt, message=salvage_message("fake", ["GRPH-1"]))
    row = next(o for o in orphans(git_repo) if o.branch == wt.branch)
    fake = Orphan(
        branch=row.branch, commit="0" * 40, subject=row.subject,
        salvaged=True, item_keys=row.item_keys, committed_at=row.committed_at,
    )
    with pytest.raises(ResumeFailed):
        resume(git_repo, tmp_path / "again", fake)


def test_two_ids_that_sanitise_to_one_name_are_refused_not_shared(
    git_repo: Path, tmp_path: Path
):
    """Sanitising is not injective, so the guarantee lives in `create`, not in the
    naming. `GRPH-A1` and `GRPH.A1` both land on `grph-a1`; the second worker must be
    refused rather than quietly handed the first one's branch."""
    create(git_repo, tmp_path / "w1", "wave-1", "GRPH-A1")
    with pytest.raises(BranchExists):
        create(git_repo, tmp_path / "w2", "wave-1", "GRPH.A1")


def _ignore_seats(repo: Path) -> None:
    """Make the repository look like the one this ships for.

    graphban's own .gitignore carries `.cursor/mcp.json` — and any repo whose agents
    use Cursor will, because otherwise every developer sees a permanently dirty tree.
    """
    (repo / ".gitignore").write_text(f"{SEAT}\n", encoding="utf-8")
    _git(repo, "add", ".gitignore")
    _git(repo, "-c", "user.email=t@e.invalid", "-c", "user.name=T", "commit", "-qm", "ignore seats")


def test_a_gitignored_seat_still_makes_the_worktree_need_attention(
    git_repo: Path, tmp_path: Path
):
    """The case that reads clean in the repository this actually runs on.

    D-g says a dirty check must include untracked files because "untracked is exactly
    where the seat file lives". It isn't untracked here — it is IGNORED, and
    `--untracked-files=all` does not report ignored paths. Routed through git's opinion,
    a worktree holding a live credential comes back CLEAN, skips salvage, and the one
    disposition the four-state enum exists to keep separate collapses into the
    reassuring one.
    """
    _ignore_seats(git_repo)
    wt = create(git_repo, tmp_path / "w1", "wave-1", "GRPH-A1")
    _plant_seat(wt.path)

    assert porcelain(wt.path) == [], "premise of this test is gone: git now reports it"
    assert is_dirty(wt.path), "a live credential in the tree read as clean"

    reaped = reap(wt)
    assert reaped.disposition is Disposition.ONLY_CREDENTIAL
    assert not (wt.path).exists()


def test_a_gitignored_seat_is_still_gone_after_reap(git_repo: Path, tmp_path: Path):
    """Walk step 8 has to hold whether or not git can see the file."""
    _ignore_seats(git_repo)
    wt = create(git_repo, tmp_path / "w1", "wave-1", "GRPH-A1")
    (wt.path / "feature.py").write_text("x\n", encoding="utf-8")
    seat = _plant_seat(wt.path)

    reaped = reap(wt)
    assert reaped.disposition is Disposition.SALVAGED
    assert not seat.exists()
    assert SECRET not in _git(git_repo, "log", "-p", "--all")


def test_a_committed_credential_is_reported_even_when_there_is_nothing_to_salvage(
    git_repo: Path, tmp_path: Path
):
    """The path a sabotage slipped through.

    `credential_in_history` was computed twice — once for this early return and once
    after the commit — so mutating the first call site left the other test green. This
    is the return that reads it, and nothing covered it.
    """
    wt = create(git_repo, tmp_path / "w1", "wave-1", "GRPH-A1")
    _plant_seat(wt.path)
    _git(wt.path, "add", "-A")
    _git(wt.path, "-c", "user.email=w@e.invalid", "-c", "user.name=W", "commit", "-qm", "worker committed its seat")

    result = salvage(wt.path)
    assert result.committed is False, "nothing new to stage, so nothing to commit"
    assert result.credential_in_history == [SEAT], (
        "reported nothing while the branch carries the seat"
    )


def test_a_worktree_is_never_removed_while_a_seat_is_still_in_it(
    git_repo: Path, tmp_path: Path, monkeypatch
):
    """Walk step 8's guarantee must not rest on the unlink having worked.

    Removing the seat and then removing the worktree is two steps, and the second one
    deletes the directory either way — so if the first silently did nothing, the
    credential goes with it and every observable sign says the reap was clean.

    The repository ignores seats, which is what makes this a real test rather than an
    accidental one: with the seat merely untracked, `git status` reports it and the
    guard would hold for a reason that has nothing to do with seats. A sabotage pass
    caught exactly that — the assertion was right and could not fail.
    """
    _ignore_seats(git_repo)
    wt = create(git_repo, tmp_path / "w1", "wave-1", "GRPH-A1")
    (wt.path / "feature.py").write_text("x\n", encoding="utf-8")
    seat = _plant_seat(wt.path)

    real_unlink = Path.unlink

    def refuse_the_seat(self, *a, **kw):
        if self.name == Path(SEAT).name:
            return None  # silently does nothing, which is the case being defended
        return real_unlink(self, *a, **kw)

    monkeypatch.setattr(Path, "unlink", refuse_the_seat)

    reaped = reap(wt)
    assert reaped.disposition is Disposition.LEFT_DIRTY
    assert not reaped.removed
    assert wt.path.exists() and seat.exists()


def test_a_locked_worktree_is_reported_rather_than_forced(git_repo: Path, tmp_path: Path):
    """`git worktree lock` is a deliberate human act meaning do not touch this.

    It is also the one case where declining to force is observable: git removes IGNORED
    files without `--force` quite happily, so the flag's absence protects less than it
    sounds like it does, and this is where it protects something.
    """
    wt = create(git_repo, tmp_path / "w1", "wave-1", "GRPH-A1")
    (wt.path / "feature.py").write_text("x\n", encoding="utf-8")
    _git(git_repo, "worktree", "lock", str(wt.path))

    reaped = reap(wt)
    assert reaped.disposition is Disposition.LEFT_DIRTY
    assert not reaped.removed
    assert wt.path.exists()
    assert "refused" in reaped.reason
    # The salvage still happened and is still reported — a tidy-up failure must not
    # discard the fact that the work was saved.
    assert reaped.salvage and reaped.salvage.committed


# ---- GRPH-781: `gbfleet up` from a repository root could not spawn anything ------------------

def _a_repo(tmp_path, name="myrepo"):
    repo = tmp_path / name
    repo.mkdir()
    subprocess.run(["git", "init", "-q", "-b", "main"], cwd=repo, check=True)
    (repo / "f.txt").write_text("x\n")
    subprocess.run(["git", "add", "-A"], cwd=repo, check=True)
    subprocess.run(["git", "-c", "user.email=a@b.c", "-c", "user.name=t",
                    "commit", "-qm", "init"], cwd=repo, check=True)
    return repo


def test_the_default_relative_repo_does_not_derive_a_workspace_git_reads_as_a_switch(
        tmp_path, monkeypatch):
    """THE BUG. `--repo` defaults to `.`, `Path(".").name` is the empty string, so the
    workspace derived to `-gbfleet` and `git worktree add` refused every child:

        git worktree add -q -b gb/wave-1 -gbfleet/wave-1 <sha> failed in . (129):
        error: unknown switch `g'

    Sabotage: take `Path(repo)` as given again and this fails."""
    from gbfleet.supervisor import _rooted

    repo = _a_repo(tmp_path)
    monkeypatch.chdir(repo)
    root, workspace = _rooted(Path("."), None)

    assert root == repo.resolve()
    assert workspace == tmp_path / "myrepo-gbfleet"
    assert not workspace.name.startswith("-"), "git reads a leading dash as a switch"
    # And the path a child is actually cut at, which is what git was handed.
    assert not str(workspace / "wave-1").lstrip("/").startswith("-")


def test_the_workspace_is_per_repository_and_the_repo_is_where_you_launched(tmp_path):
    """TWO QUESTIONS, and only one of them wants the main working tree (GRPH-784).

    The workspace must be per-repo, because `hold()` keys the lock on the main tree — one
    that forked per worktree would put children where the next supervisor does not look while
    both hold the same lock.

    The repo must NOT be, because it is what children are cut from. Sweeping it to the main
    tree moved the base commit silently.

    Sabotage: return `repo_root` for both and this fails."""
    from gbfleet.supervisor import _rooted

    repo = _a_repo(tmp_path)
    linked = tmp_path / "myrepo-wt"
    subprocess.run(["git", "worktree", "add", "-q", "-b", "side", str(linked)],
                   cwd=repo, check=True)

    top_repo, top_ws = _rooted(repo, None)
    linked_repo, linked_ws = _rooted(linked, None)

    assert top_ws == linked_ws == tmp_path / "myrepo-gbfleet", "the workspace is per-repo"
    assert top_repo == repo.resolve()
    assert linked_repo == linked.resolve(), (
        "children must be cut from the tree the operator launched in")


def test_a_child_is_cut_from_the_branch_the_supervisor_was_launched_on(tmp_path):
    """THE BOUNCE, end to end. `worktree.create` runs `rev-parse HEAD` with `cwd=repo`, so a
    repo swept to the main tree builds every child on the main tree's HEAD — on a machine
    whose main checkout is detached and behind, that is every child on a stale commit with no
    error, surfacing only as reviewers reading diffs against the wrong base.

    Sabotage: hand `create` the main working tree and this fails."""
    from gbfleet.supervisor import _rooted
    from gbfleet.worktree import create

    repo = _a_repo(tmp_path)
    linked = tmp_path / "myrepo-wt"
    subprocess.run(["git", "worktree", "add", "-q", "-b", "feat-x", str(linked)],
                   cwd=repo, check=True)
    # The two trees diverge: the linked one moves on, the main one does not.
    (linked / "g.txt").write_text("y\n")
    subprocess.run(["git", "add", "-A"], cwd=linked, check=True)
    subprocess.run(["git", "-c", "user.email=a@b.c", "-c", "user.name=t",
                    "commit", "-qm", "on feat-x"], cwd=linked, check=True)
    here = subprocess.run(["git", "rev-parse", "HEAD"], cwd=linked,
                          capture_output=True, text=True, check=True).stdout.strip()
    there = subprocess.run(["git", "rev-parse", "HEAD"], cwd=repo,
                           capture_output=True, text=True, check=True).stdout.strip()
    assert here != there, "the fixture did not actually diverge"

    launch_repo, workspace = _rooted(linked, None)
    tree = create(launch_repo, workspace / "slot-1", "wave-1", "A1", base="HEAD")
    assert tree.base == here, "the child was cut from a tree the operator is not standing in"


def test_an_explicit_workspace_is_still_honoured(tmp_path):
    """Resolving the repo must not quietly override `--workspace`."""
    from gbfleet.supervisor import _rooted

    repo = _a_repo(tmp_path)
    mine = tmp_path / "somewhere-else"
    assert _rooted(repo, mine)[1] == mine


def test_up_and_until_derive_through_the_same_function(tmp_path):
    """They drifted once already — `mcp` resolved its repo and these two did not. One
    function is what stops the next divergence being invisible."""
    import inspect

    from gbfleet import supervisor, until

    for fn in (supervisor.up, until.run):
        assert "_rooted(repo, workspace)" in inspect.getsource(fn), (
            f"{fn.__qualname__} derives its workspace some other way")


# --- a branch is judged by every commit, not its tip (GRPH-1022) ------------------------------
#
# Sabotage: make `branch_history` count only the tip subject as a salvage and the
# resumed-worktree tests below go red — the buried salvage stops being seen.

from gbfleet import propose as propose_mod  # noqa: E402
from gbfleet import worktree as wt_mod  # noqa: E402
from gbfleet.worktree import branch_history, salvage_refusal  # noqa: E402


def _commit_file(repo: Path, path: str, subject: str) -> str:
    (repo / path).parent.mkdir(parents=True, exist_ok=True)
    (repo / path).write_text(subject + "\n", encoding="utf-8")
    _git(repo, "add", path)
    _git(repo, "commit", "-qm", subject)
    return _git(repo, "rev-parse", "HEAD").strip()


@pytest.fixture
def published(git_repo: Path, tmp_path: Path) -> Path:
    bare = tmp_path / "origin.git"
    _git(tmp_path, "init", "-q", "--bare", str(bare))
    _git(git_repo, "remote", "add", "origin", str(bare))
    _git(git_repo, "push", "-q", "origin", "main:main")
    _git(git_repo, "fetch", "-q", "origin")
    return git_repo


@pytest.fixture
def forge(monkeypatch):
    opened: list[tuple[str, str, str, str]] = []
    monkeypatch.setattr(wt_mod, "default_ref", lambda repo, remote: "origin/main")

    def propose(repo, branch, base, *, title, body, **_kw):
        opened.append((branch, base, title, body))
        return propose_mod.Proposed(branch=branch, url=f"https://x/pull/{len(opened)}", ok=True)

    monkeypatch.setattr(propose_mod, "propose", propose)
    return opened


def _branch(repo: Path, name: str, commits: list[tuple[str, str]]) -> None:
    """`name` cut from main carrying `(path, subject)` commits, then main checked out again."""
    _git(repo, "checkout", "-q", "-b", name, "main")
    for path, subject in commits:
        _commit_file(repo, path, subject)
    _git(repo, "checkout", "-q", "main")


#: `gb/p47c-1` as it was found: GRPH-961's salvage, GRPH-981's finished work on top, and a tip
#: subject naming only its PRD.
P47C = [("ui/triage.tsx", "WIP: salvaged by gbfleet (qwen-code) items=GRPH-961"),
        ("ui/approval.tsx", "PRD-47 S4 tail: earned-approval copy")]


def test_a_salvage_buried_under_a_real_commit_is_still_a_salvage(git_repo: Path):
    """The resumed-worktree case. The tip reads clean; the history does not."""
    _branch(git_repo, "gb/w-1", [("a.txt", "WIP: salvaged by gbfleet (claude) items=GRPH-7"),
                                 ("b.txt", "GRPH-7: finish the work")])
    history = branch_history(git_repo, "gb/w-1", "main")

    assert not is_salvage_subject(_git(git_repo, "log", "-1", "--format=%s", "gb/w-1"))
    assert history.carries_salvage and not history.bare_salvage
    assert [keys for _sha, keys in history.salvages] == [("GRPH-7",)]
    assert history.items == ("GRPH-7",)
    # Its own item's salvage, finished: the ordinary resume, which proposes.
    assert salvage_refusal(history, ["GRPH-7"]) == ""


def test_orphans_judged_against_a_base_see_the_buried_salvage(git_repo: Path):
    _branch(git_repo, "gb/p47c-1", P47C)
    by_tip = {o.branch: o for o in orphans(git_repo)}["gb/p47c-1"]
    by_history = {o.branch: o for o in orphans(git_repo, base="main")}["gb/p47c-1"]

    assert by_tip.salvaged is False  # what `up`'s resume still asks
    assert by_history.salvaged is True and by_history.item_keys == ("GRPH-961",)


def test_a_branch_naming_two_items_is_refused_naming_both(git_repo: Path):
    _branch(git_repo, "gb/p47c-1", P47C)
    reason = salvage_refusal(branch_history(git_repo, "gb/p47c-1", "main", ["GRPH-981"]),
                             ["GRPH-981"])
    assert "GRPH-961" in reason and "GRPH-981" in reason


def test_prose_ids_from_another_tag_are_not_items(git_repo: Path):
    """`PRD-47` in a subject is prose; only the items' own tag counts."""
    _branch(git_repo, "gb/w-2", [("a.txt", "WIP: salvaged by gbfleet (x) items=GRPH-7"),
                                 ("b.txt", "PRD-47 S4: GRPH-7 tail")])
    assert branch_history(git_repo, "gb/w-2", "main").items == ("GRPH-7",)


def test_a_salvage_naming_no_item_is_refused(git_repo: Path):
    _branch(git_repo, "gb/w-3", [("a.txt", "WIP: salvaged by gbfleet (x)"),
                                 ("b.txt", "GRPH-7: finish")])
    assert "names no item" in salvage_refusal(
        branch_history(git_repo, "gb/w-3", "main", ["GRPH-7"]), ["GRPH-7"])


def test_propose_refuses_the_laundered_salvage(published: Path, forge):
    """`gb/p47c-1` reads clean at its tip; proposing it for GRPH-981 is refused, not opened."""
    from gbfleet.supervisor import Wave, propose_branch

    _branch(published, "gb/p47c-1", P47C)
    wave = Wave()
    propose_branch(wave, published, "gb/p47c-1", ["GRPH-981"], client=None)

    assert forge == []
    reason = wave.unproposed["gb/p47c-1"]
    assert "GRPH-961" in reason and "GRPH-981" in reason


def test_propose_opens_a_finished_resume_titled_after_the_build_not_the_salvage(
        published: Path, forge):
    from gbfleet.supervisor import Wave, propose_branch

    _branch(published, "gb/w-1", [("a.txt", "WIP: salvaged by gbfleet (claude) items=GRPH-7"),
                                  ("b.txt", "GRPH-7: finish the work")])
    propose_branch(Wave(), published, "gb/w-1", ["GRPH-7"], client=None)

    assert [(b, t) for b, _base, t, _body in forge] == [("gb/w-1", "GRPH-7: finish the work")]


def test_a_bare_salvage_is_still_never_proposed(published: Path, forge):
    """GRPH-926 preserved."""
    from gbfleet.supervisor import Wave, propose_branch

    _branch(published, "gb/w-4", [("a.txt", "WIP: salvaged by gbfleet (claude) items=GRPH-7")])
    wave = Wave()
    propose_branch(wave, published, "gb/w-4", ["GRPH-7"], client=None)

    assert forge == []
    assert wave.proposed["gb/w-4"].reason == "salvage commit is not proposed as a PR"


# --- the route back: `recover_branch` --------------------------------------------------------


def test_recover_rebases_a_salvage_onto_the_trunk_and_proposes_it(published: Path, forge):
    from gbfleet.supervisor import recover_branch

    _branch(published, "gb/p47b-1",
            [("ui/memory.tsx", "WIP: salvaged by gbfleet (qwen-code) items=GRPH-959")])
    source_tip = _git(published, "rev-parse", "gb/p47b-1").strip()
    # The trunk moves on after the salvage was cut: the recovery must rebase onto it.
    _commit_file(published, "later.txt", "GRPH-1: later trunk work")
    _git(published, "push", "-q", "origin", "main:main")
    _git(published, "fetch", "-q", "origin")

    got = recover_branch(published, "gb/p47b-1", "GRPH-959")

    assert got.reason == "" and got.url
    assert got.recovered == "gb/recover--GRPH-959"
    assert _git(published, "rev-parse", "gb/p47b-1").strip() == source_tip  # not moved
    assert wt_mod.is_ancestor(published, "origin/main", got.recovered)
    assert _git(published, "show", f"{got.recovered}:ui/memory.tsx").strip()
    assert _git(published, "ls-remote", "origin", got.recovered).strip()
    (branch, _base, title, body), = forge
    assert branch == got.recovered
    assert title.startswith("GRPH-959") and "WIP" not in title
    assert "Attests: GRPH-959" in body and got.salvages[0][:12] in body


def test_recover_refuses_a_branch_naming_two_items(published: Path, forge):
    from gbfleet.supervisor import recover_branch

    _branch(published, "gb/p47c-1", P47C)
    got = recover_branch(published, "gb/p47c-1", "GRPH-981")

    assert forge == [] and not got.recovered
    assert "GRPH-961" in got.reason and "GRPH-981" in got.reason
    assert not wt_mod.branch_exists(published, "gb/recover--GRPH-981")


def test_recover_dry_run_changes_nothing(published: Path, forge):
    from gbfleet.supervisor import recover_branch

    _branch(published, "gb/w-5", [("a.txt", "WIP: salvaged by gbfleet (x) items=GRPH-5"),
                                  ("b.txt", "GRPH-5: done")])
    got = recover_branch(published, "gb/w-5", "GRPH-5", dry_run=True)

    assert got.dry_run and got.reason == "" and len(got.commits) == 2 and len(got.salvages) == 1
    assert forge == [] and not wt_mod.branch_exists(published, "gb/recover--GRPH-5")


# --- a taken slot path, and a prune that removes finished checkouts (GRPH-2679) ---

#: A saved host id, so the new cut is `gb/line-<host><clone>-N` (GRPH-2776)
#: while the old checkout of `gb/line-N` still occupies `line-N`. An empty host
#: skips that name as BranchExists and never reaches the collision.
HOST = "81b7ab9d21fb6412"


def _add_slot(repo: Path, path: Path, branch: str, *, unique: str = "",
              dirty: str = "", seat: bool = False) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    _git(repo, "worktree", "add", "-q", "-b", branch, str(path), "main")
    if unique:
        (path / unique).write_text("unique\n", encoding="utf-8")
        _git(path, "add", unique)
        _git(path, "commit", "-qm", f"unique {branch}")
    if dirty:
        (path / dirty).write_text("dirty\n", encoding="utf-8")
    if seat:
        seat_path = path / SEAT
        seat_path.parent.mkdir(parents=True, exist_ok=True)
        seat_path.write_text('{"apiKey": "secret"}\n', encoding="utf-8")


def _cut(repo: Path, workspace: Path, monkeypatch, *, host: str = HOST,
         item: str = "GRPH-2679"):
    """One fresh cut, with the launch recorded and not run."""
    from gbfleet.seat import Seat
    from gbfleet.supervisor import Limits, Wave, _start

    launched: list = []
    monkeypatch.setattr(
        "gbfleet.supervisor.start_one",
        lambda tree, *args, **kwargs: launched.append(tree),
    )
    wave = Wave()
    seat = Seat(code="WORKER-1", server_url="http://gb.invalid", api_key="k", item=item)
    list(_start(
        wave, [seat], lambda *a, **k: None, repo, workspace, "line", None,
        Limits(max_workers=1), base="main", host=host,
    ))
    return launched, wave


def test_a_clean_worktree_on_another_branch_is_moved_aside_and_the_build_starts(
    git_repo: Path, tmp_path: Path, monkeypatch,
):
    """The slot path is taken by `gb/line-1`. The new cut's name is free, so the
    old branch is not a name collision. A clean checkout is moved aside, its
    branch kept, and the build starts on the slot path."""
    workspace = tmp_path / "ws"
    old = workspace / "line-1"
    _add_slot(git_repo, old, "gb/line-1", unique="old.txt")
    tip = _git(git_repo, "rev-parse", "gb/line-1").strip()

    launched, wave = _cut(git_repo, workspace, monkeypatch)

    assert wave.failures == []
    assert len(launched) == 1
    assert launched[0].path == old
    assert launched[0].branch == f"gb/line-{qualify_host(git_repo, HOST)}-1"
    assert _git(git_repo, "rev-parse", "gb/line-1").strip() == tip
    aside = workspace / "line-1-held-gb-line-1"
    assert (aside / "old.txt").read_text(encoding="utf-8") == "unique\n"
    assert _git(aside, "rev-parse", "--abbrev-ref", "HEAD").strip() == "gb/line-1"


def test_a_dirty_worktree_at_the_slot_path_is_left_and_the_next_path_is_used(
    git_repo: Path, tmp_path: Path, monkeypatch,
):
    """A dirty checkout is not moved and not deleted. The next slot is another path."""
    workspace = tmp_path / "ws"
    old = workspace / "line-1"
    _add_slot(git_repo, old, "gb/line-1", dirty="dirty.txt")

    launched, wave = _cut(git_repo, workspace, monkeypatch)

    assert wave.failures == []
    assert [tree.path for tree in launched] == [workspace / "line-2"]
    assert launched[0].branch == f"gb/line-{qualify_host(git_repo, HOST)}-2"
    assert (old / "dirty.txt").read_text(encoding="utf-8") == "dirty\n"
    assert _git(old, "rev-parse", "--abbrev-ref", "HEAD").strip() == "gb/line-1"


def test_no_free_slot_path_names_the_item_and_leaves_the_dirty_tree(
    git_repo: Path, tmp_path: Path, monkeypatch,
):
    """Past the slot cap the spawn raises, naming the item and the path. The
    dirty tree is unchanged. WorktreeUnavailable is not a GitError, so `_start`
    does not record it as a wave failure and return."""
    from gbfleet.worktree import GitError, WorktreeUnavailable

    assert not issubclass(WorktreeUnavailable, GitError)
    monkeypatch.setattr("gbfleet.supervisor.SLOT_SEARCH_LIMIT", 1)
    workspace = tmp_path / "ws"
    old = workspace / "line-1"
    _add_slot(git_repo, old, "gb/line-1", dirty="dirty.txt")

    with pytest.raises(WorktreeUnavailable) as caught:
        _cut(git_repo, workspace, monkeypatch)

    assert caught.value.item == "GRPH-2679"
    assert caught.value.path.name == "line-1"
    assert "no worktree" in str(caught.value)
    assert (old / "dirty.txt").read_text(encoding="utf-8") == "dirty\n"
    assert old.is_dir()


def test_a_missing_worktree_notice_names_the_item_and_the_path(monkeypatch):
    """A line drain has no PRD. The notice still names the item and the path."""
    from gbfleet.until_notices import notify_worktree_unavailable

    notices: list = []
    events: list = []
    monkeypatch.setattr(
        "gbfleet.until_notices.observe.emit",
        lambda name, **kw: events.append((name, kw)),
    )
    got = notify_worktree_unavailable(
        object(), item="GRPH-2679", path="/wt/line-17", on_notice=notices.append,
    )
    assert got is not None
    assert got["outcome"] == "stalled"
    assert got["open"] == [{"item": "GRPH-2679", "reason": "no worktree: /wt/line-17"}]
    assert notices == [got]
    assert ("worktree_unavailable",) == (events[-1][0],)
    assert events[-1][1]["item"] == "GRPH-2679"
    assert events[-1][1]["path"] == "/wt/line-17"


def test_an_unchanged_notice_is_not_posted_again():
    """The server said the text did not change. That is not a second notice."""
    from gbfleet.until_notices import notify_worktree_unavailable

    class Planner:
        def post_drain_notice(self, **kwargs):
            return {"changed": False}

    notices: list = []
    assert notify_worktree_unavailable(
        Planner(), item="GRPH-2679", path="/wt/line-17", prd="PRD-1",
        on_notice=notices.append,
    ) is None
    assert notices == []


def test_the_spawn_failure_calls_the_worktree_notice():
    """The drain's except is what posts the notice. A helper nobody calls is not
    the fix: dropping this call leaves the item next with no notice."""
    import inspect

    from gbfleet import until as until_mod

    src = inspect.getsource(until_mod._loop)
    mark = src.index("except wt_mod.WorktreeUnavailable as exc:")
    generic = src.index("except Exception as exc:", mark)
    body = src[mark:generic]
    assert "notify_worktree_unavailable(" in body
    assert "path=str(exc.path)" in body
    assert "children=children" in src
    assert "done_of=lambda: _done_for_prune(planner)" in src


def test_done_item_ids_are_only_status_done():
    from gbfleet import until as until_mod

    class Planner:
        def call(self, name, **kwargs):
            assert name == "search_items"
            return {"results": [
                {"id": "GRPH-1", "status": "done"},
                {"id": "GRPH-2", "status": "review"},
                {"id": "GRPH-3", "status": "in_progress"},
                {"id": "GRPH-4", "status": ""},
            ]}

    assert until_mod._done_item_ids(Planner()) == {"GRPH-1"}


def test_prune_removes_a_finished_checkout_and_keeps_the_rest(
    git_repo: Path, tmp_path: Path, monkeypatch,
):
    """Each case the cycle has to tell apart.

    A clean stale checkout with a unique commit is removed and its branch kept.
    A dirty one, and one that only holds a seat file, are left and named dirty.
    A checkout a live child holds is left. A live lease whose item is not done
    is left. A done item is removed even while its lease is still live. A
    lapsed checkout already on main is removed and its branch deleted. No lease
    row and no item record is not finished, so that checkout stays. A child
    that has exited holds nothing.
    """
    from types import SimpleNamespace

    from gbfleet import until as until_mod
    from gbfleet.supervisor import Wave
    from gbfleet.worktree import KEPT_DIRTY, KEPT_LEASE, KEPT_LIVE, KEPT_UNIQUE

    # Seat files are gitignored in the product. Commit that here so a seat file
    # is invisible to porcelain and only is_dirty's seat check can keep the tree.
    (git_repo / ".gitignore").write_text(".cursor/\n.grok/\n", encoding="utf-8")
    _git(git_repo, "add", ".gitignore")
    _git(git_repo, "commit", "-qm", "ignore seat files")
    root = tmp_path / "slots"
    paths = {}
    _add_slot(git_repo, root / "a", "gb/line-1", unique="only.txt")
    _add_slot(git_repo, root / "b", "gb/line-2", dirty="dirty.txt")
    _add_slot(git_repo, root / "c", "gb/line-3")
    _add_slot(git_repo, root / "d", "gb/line-4")
    _add_slot(git_repo, root / "e", "gb/line-5")
    _add_slot(git_repo, root / "f", "gb/line-6")
    _add_slot(git_repo, root / "g", "gb/line-7", seat=True)
    _add_slot(git_repo, root / "h", "gb/line-8")
    for name, letter in (
        ("gb/line-1", "a"), ("gb/line-2", "b"), ("gb/line-3", "c"),
        ("gb/line-4", "d"), ("gb/line-5", "e"), ("gb/line-6", "f"),
        ("gb/line-7", "g"), ("gb/line-8", "h"),
    ):
        paths[name] = root / letter
    tip = _git(git_repo, "rev-parse", "gb/line-1").strip()
    leases = [
        {"live": False, "branch": "gb/line-1", "item": "GRPH-1"},
        {"live": False, "branch": "gb/line-2", "item": "GRPH-2"},
        {"live": False, "branch": "gb/line-3", "item": "GRPH-3"},
        {"live": True, "branch": "gb/line-4", "item": "GRPH-4"},
        {"live": True, "branch": "gb/line-5", "item": "GRPH-5"},
        {"live": False, "branch": "gb/line-7", "item": "GRPH-7"},
        {"live": False, "branch": "gb/line-8", "item": "GRPH-8"},
    ]
    children = [
        SimpleNamespace(running=True, worktree=paths["gb/line-3"]),
        SimpleNamespace(running=False, worktree=paths["gb/line-8"]),
    ]
    events: list = []
    monkeypatch.setattr(
        "gbfleet.until_notices.observe.emit",
        lambda name, **kw: events.append((name, kw)),
    )
    wave = Wave()
    pruned = until_mod._prune_wave_slots(
        wave, git_repo, "line", "main", {}, prs=lambda _repo: [], leases=leases,
        children=children, done_items={"GRPH-5"},
    )

    assert pruned is not None
    assert not paths["gb/line-1"].exists()
    assert _git(git_repo, "rev-parse", "gb/line-1").strip() == tip
    assert pruned.kept["gb/line-1"] == KEPT_UNIQUE
    assert (paths["gb/line-2"] / "dirty.txt").read_text(encoding="utf-8") == "dirty\n"
    assert pruned.kept["gb/line-2"] == KEPT_DIRTY
    assert paths["gb/line-3"].is_dir()
    assert pruned.kept["gb/line-3"] == KEPT_LIVE
    assert paths["gb/line-4"].is_dir()
    assert _git(paths["gb/line-4"], "rev-parse", "--abbrev-ref", "HEAD").strip() == "gb/line-4"
    assert paths["gb/line-5"].exists() is False
    assert pruned.kept["gb/line-5"] == KEPT_LEASE
    assert paths["gb/line-6"].is_dir()
    assert (paths["gb/line-7"] / SEAT).is_file()
    assert pruned.kept["gb/line-7"] == KEPT_DIRTY
    assert not paths["gb/line-8"].exists()
    missing = subprocess.run(
        ["git", "rev-parse", "--verify", "--quiet", "refs/heads/gb/line-8"],
        cwd=str(git_repo), capture_output=True, text=True,
    )
    assert missing.returncode != 0
    event = [kw for name, kw in events if name == "branch_prune"][0]
    assert "gb/line-2" in event["dirty"]
    assert "gb/line-7" in event["dirty"]
    assert "gb/line-1" in event["worktrees_removed"]
    assert "gb/line-5" in event["worktrees_removed"]
    assert "gb/line-8" in event["worktrees_removed"]
    assert "gb/line-3" not in event["worktrees_removed"]
    assert "gb/line-4" not in event["worktrees_removed"]
    assert "gb/line-6" not in event["worktrees_removed"]


def test_a_done_item_with_no_lease_row_is_removed(git_repo: Path, tmp_path: Path):
    """The lease row is gone once the child finishes, and a run with no drain
    has no rows at all. The item's recorded branch, or the seat instruction,
    still names the checkout. A neighbour with neither stays. An instruction
    that names an item which is not done stays, seat file and all. A PRD id in
    the standing orders is not the checkout's item.
    """
    from gbfleet.supervisor import Wave
    from gbfleet.worktree import KEPT_DIRTY, KEPT_UNIQUE

    (git_repo / ".gitignore").write_text(".gbfleet-*\n.cursor/\n.grok/\n", encoding="utf-8")
    _git(git_repo, "add", ".gitignore")
    _git(git_repo, "commit", "-qm", "ignore seat files")
    root = tmp_path / "slots"
    recorded = root / "recorded"
    instructed = root / "instructed"
    unknown = root / "unknown"
    unfinished = root / "unfinished"
    _add_slot(git_repo, recorded, "gb/line-9", unique="only.txt")
    _add_slot(git_repo, instructed, "gb/line-10")
    _add_slot(git_repo, unknown, "gb/line-6")
    _add_slot(git_repo, unfinished, "gb/line-11")
    tip = _git(git_repo, "rev-parse", "gb/line-9").strip()
    (instructed / ".gbfleet-instruction").write_text(
        "Register with enrolment_code='WORKER-TEST'.\n"
        "reviewing is the other half of it (PRD-39 D-h).\n"
        "This seat is BOUND to GRPH-10 and it is bound-only.\n",
        encoding="utf-8",
    )
    (unfinished / ".gbfleet-instruction").write_text(
        "This seat is BOUND to GRPH-11 and it is bound-only.\n",
        encoding="utf-8",
    )

    class Planner:
        def call(self, name, **kwargs):
            assert name == "search_items"
            return {"results": [
                {"id": "GRPH-9", "status": "done", "branch": "gb/line-9"},
                {"id": "GRPH-10", "status": "done", "branch": ""},
                {"id": "GRPH-11", "status": "in_progress", "branch": "gb/line-11"},
                {"id": "GRPH-6", "status": "done", "branch": "gb/line-elsewhere"},
            ]}

    from gbfleet import until as until_mod

    pruned = until_mod._prune_wave_slots(
        Wave(), git_repo, "line", "main", {}, prs=lambda _repo: [],
        leases=None, children=[],
        done_of=lambda: until_mod._done_for_prune(Planner()),
    )

    assert pruned is not None
    assert not recorded.exists()
    assert _git(git_repo, "rev-parse", "gb/line-9").strip() == tip
    assert pruned.kept["gb/line-9"] == KEPT_UNIQUE
    assert "gb/line-9" in pruned.worktrees_removed
    assert not instructed.exists()
    assert "gb/line-10" in pruned.worktrees_removed
    assert unknown.is_dir()
    assert "gb/line-6" not in pruned.worktrees_removed
    assert (unfinished / ".gbfleet-instruction").is_file()
    assert pruned.kept["gb/line-11"] == KEPT_DIRTY


def test_finished_branches_come_from_the_item_record():
    """A done item's branch is finished. One shared with an item that is not
    done is not. An empty branch records nothing."""
    from gbfleet import until as until_mod

    class Planner:
        def call(self, name, **kwargs):
            assert name == "search_items"
            return {"results": [
                {"id": "GRPH-1", "status": "done", "branch": "gb/line-1"},
                {"id": "GRPH-2", "status": "in_progress", "branch": "gb/line-2"},
                {"id": "GRPH-3", "status": "done", "branch": "gb/line-3"},
                {"id": "GRPH-4", "status": "review", "branch": "gb/line-3"},
                {"id": "GRPH-5", "status": "done", "branch": ""},
            ]}

    done, branches = until_mod._done_for_prune(Planner())
    assert done == {"GRPH-1", "GRPH-3", "GRPH-5"}
    assert branches == {"gb/line-1"}
    assert until_mod._done_item_ids(Planner()) == done


def test_a_skipped_cycle_does_not_ask_which_items_are_done(git_repo: Path, tmp_path: Path):
    """done_of runs only when this cycle will actually prune. A skipped cycle
    must not treat an unread board as every item being done."""
    from gbfleet import until as until_mod
    from gbfleet.supervisor import Wave

    _git(git_repo, "checkout", "-q", "-b", "gb/line-1")
    (git_repo / "u.txt").write_text("u\n", encoding="utf-8")
    _git(git_repo, "add", "u.txt")
    _git(git_repo, "commit", "-qm", "unique")
    _git(git_repo, "checkout", "-q", "main")
    asked: list = []
    state: dict = {}
    wave = Wave()

    def done_of():
        asked.append(1)
        return set()

    until_mod._prune_wave_slots(
        wave, git_repo, "line", "main", state, prs=lambda _repo: [],
        clock=lambda: 0.0, done_of=done_of,
    )
    until_mod._prune_wave_slots(
        wave, git_repo, "line", "main", state, prs=lambda _repo: [],
        clock=lambda: 0.0, done_of=done_of,
    )
    assert asked == [1]
    assert _git(git_repo, "rev-parse", "--verify", "--quiet", "refs/heads/gb/line-1").strip()
