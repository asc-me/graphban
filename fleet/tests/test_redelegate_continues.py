"""GRPH-1390 — a re-delegated item continues from its last committed branch, never main.

The GRPH-1360 case: attempt 3 committed a complete build on its branch and exited without
moving the item to review. The row is `next`, carries the branch, has no bounce reason and
no `WIP: salvaged` subject, so the next delegation was cut from the base and rebuilt it.
"""
from __future__ import annotations

import subprocess
from pathlib import Path

from gbfleet import worktree as wt

_CFG = ["-c", "user.email=a@b.c", "-c", "user.name=t"]


def _git(repo: Path, *args: str) -> str:
    done = subprocess.run(["git", *args], cwd=repo, capture_output=True, text=True)
    assert done.returncode == 0, done.stderr
    return done.stdout.strip()


def _repo(tmp_path: Path) -> Path:
    repo = tmp_path / "r"
    repo.mkdir()
    _git(repo, "init", "-q", "-b", "main")
    (repo / "a").write_text("1")
    _git(repo, "add", "-A")
    _git(repo, *_CFG, "commit", "-qm", "base")
    return repo


def _committed_attempt(repo: Path, branch: str) -> str:
    _git(repo, "checkout", "-q", "-b", branch)
    (repo / "built").write_text("work")
    _git(repo, "add", "-A")
    _git(repo, *_CFG, "commit", "-qm", "complete build")
    sha = _git(repo, "rev-parse", "HEAD")
    _git(repo, "checkout", "-q", "main")
    return sha


def _row(branch: str, **extra) -> dict:
    return {"status": "next", "claimed_by": "", "branch": branch, "bounce_reason": "", **extra}


def test_committed_attempt_without_bounce_is_continued(tmp_path):
    """Sabotage: make prior_branch_of return "" and the new branch lacks the commit."""
    repo = _repo(tmp_path)
    prior = _committed_attempt(repo, "gb/w-3")
    row = _row("gb/w-3")
    assert wt.bounce_branch_of(row) == ""
    branch = wt.prior_branch_of(repo, row, "main")
    assert branch == "gb/w-3"
    tree = wt.resume_bounced(repo, tmp_path / "wt", branch, base="main")
    assert tree.branch == "gb/w-3"
    assert _git(tree.path, "merge-base", "--is-ancestor", prior, "HEAD") == ""
    assert (tree.path / "built").read_text() == "work"


def test_branch_with_nothing_beyond_base_is_a_fresh_cut(tmp_path):
    repo = _repo(tmp_path)
    _git(repo, "branch", "gb/w-1")
    assert wt.prior_branch_of(repo, _row("gb/w-1"), "main") == ""


def test_explicit_start_over_is_honoured(tmp_path):
    repo = _repo(tmp_path)
    _committed_attempt(repo, "gb/w-3")
    row = _row("gb/w-3", bounce_reason="wrong approach; start over")
    assert wt.prior_branch_of(repo, row, "main") == ""


def test_missing_branch_or_row_is_a_fresh_cut(tmp_path):
    repo = _repo(tmp_path)
    assert wt.prior_branch_of(repo, None, "main") == ""
    assert wt.prior_branch_of(repo, _row("gb/gone-9"), "main") == ""
    assert wt.prior_branch_of(repo, _row(""), "main") == ""


def _diverted_salvage(repo: Path) -> tuple[str, str]:
    """Salvage, then a real commit, then a salvage `divert_branch` publishes on `--late`.

    Returns `(attested sha, late branch)`. `gb/w-4` is moved back to the attested sha.
    `divert_branch` does not move it; the published item ref is that sha, and the later
    salvage exists only on the divert. A resume of `gb/w-4` does not contain `later.txt`.
    """
    _git(repo, "checkout", "-q", "-b", "gb/w-4")
    (repo / "salvage.txt").write_text("first\n")
    _git(repo, "add", "-A")
    _git(repo, *_CFG, "commit", "-qm", "WIP: salvaged by gbfleet items=GRPH-2632")
    (repo / "built.txt").write_text("the build\n")
    _git(repo, "add", "-A")
    _git(repo, *_CFG, "commit", "-qm", "GRPH-2632: the build")
    attested = _git(repo, "rev-parse", "HEAD")
    (repo / "later.txt").write_text("the salvage\n")
    _git(repo, "add", "-A")
    _git(repo, *_CFG, "commit", "-qm", "WIP: salvaged by gbfleet items=GRPH-2632")
    target, reason = wt.salvage_push_target(
        repo, "gb/w-4", "main", [], item="GRPH-2632")
    assert "earlier work" in reason, reason
    assert "--GRPH-2632--late" in target, target
    _git(repo, "checkout", "-q", "main")
    _git(repo, "branch", "-f", "gb/w-4", attested)
    return attested, target


def test_a_diverted_salvage_is_resumed_from_late(tmp_path):
    """GRPH-2735. The next child takes the divert, which still has later.txt.

    Sabotage: make prior_branch_of return the recorded branch. later.txt is absent
    on that tip, so this fails.
    """
    repo = _repo(tmp_path)
    attested, late = _diverted_salvage(repo)
    row = _row("gb/w-4", id="GRPH-2632")
    branch = wt.prior_branch_of(repo, row, "main", item="GRPH-2632")
    assert branch == late
    # The row's id is the same name when the caller does not pass item.
    assert wt.prior_branch_of(repo, row, "main") == late
    choice = wt.prior_resume(repo, row, "main", item="GRPH-2632")
    assert late in choice.why
    assert "not dropped" in choice.why
    assert _git(repo, "rev-parse", "gb/w-4") == attested
    tree = wt.resume_bounced(repo, tmp_path / "wt", branch, base="main")
    assert tree.branch == late
    assert (tree.path / "later.txt").read_text() == "the salvage\n"
    assert (tree.path / "built.txt").read_text() == "the build\n"
    assert (tree.path / "salvage.txt").read_text() == "first\n"
    assert not (tmp_path / "wt-recorded").exists()


def test_a_divert_at_the_recorded_tip_is_the_branch_resumed(tmp_path):
    """Equal tips descend. The name still changes: the remote item ref can sit behind
    the divert the salvage was published on."""
    repo = _repo(tmp_path)
    _committed_attempt(repo, "gb/w-4")
    late = wt.divert_branch(repo, "gb/w-4", "GRPH-1")
    choice = wt.prior_resume(repo, _row("gb/w-4", id="GRPH-1"), "main")
    assert choice.branch == late == "gb/w-4--GRPH-1--late"
    assert "same tip" in choice.why


def test_a_divert_that_does_not_descend_is_not_resumed(tmp_path):
    """A `--late` cut from main is not this item's salvage. Both tips are named."""
    repo = _repo(tmp_path)
    attested = _committed_attempt(repo, "gb/w-4")
    late = "gb/w-4--GRPH-1--late"
    _git(repo, "branch", late, "main")
    row = _row("gb/w-4", id="GRPH-1")
    choice = wt.prior_resume(repo, row, "main", item="GRPH-1")
    assert choice.branch == "gb/w-4"
    assert choice.why == ""
    assert len(choice.refused) == 1
    name, tip, recorded, detail = choice.refused[0]
    assert name == late
    assert tip == _git(repo, "rev-parse", "main")
    assert recorded == attested
    assert tip in detail and recorded in detail
    assert "does not descend" in detail


def test_a_sha_suffixed_divert_is_resumed_and_the_older_late_is_named(tmp_path):
    """`divert_branch` grows `-<sha>` when `--late` already points elsewhere.

    The suffixed ref is the salvage. The older `--late`, which does not descend,
    is refused by name and both tips.
    """
    repo = _repo(tmp_path)
    _git(repo, "checkout", "-q", "-b", "gb/w-4")
    (repo / "built.txt").write_text("the build\n")
    _git(repo, "add", "-A")
    _git(repo, *_CFG, "commit", "-qm", "GRPH-2632: the build")
    attested = _git(repo, "rev-parse", "HEAD")
    _git(repo, "branch", "gb/w-4--GRPH-2632--late", "main")
    (repo / "later.txt").write_text("the salvage\n")
    _git(repo, "add", "-A")
    _git(repo, *_CFG, "commit", "-qm", "WIP: salvaged by gbfleet items=GRPH-2632")
    target, reason = wt.salvage_push_target(
        repo, "gb/w-4", "main", [], item="GRPH-2632")
    assert "earlier work" in reason, reason
    assert target.startswith("gb/w-4--GRPH-2632--late-"), target
    _git(repo, "checkout", "-q", "main")
    _git(repo, "branch", "-f", "gb/w-4", attested)
    choice = wt.prior_resume(repo, _row("gb/w-4", id="GRPH-2632"), "main")
    assert choice.branch == target
    tree = wt.resume_bounced(repo, tmp_path / "wt", choice.branch, base="main")
    assert (tree.path / "later.txt").read_text() == "the salvage\n"
    older = [r for r in choice.refused if r[0] == "gb/w-4--GRPH-2632--late"]
    assert len(older) == 1
    assert older[0][1] in older[0][3] and older[0][2] == attested


def test_two_diverts_that_contain_neither_are_left(tmp_path):
    """Picking either descendant would drop the other. The recorded branch continues."""
    repo = _repo(tmp_path)
    attested = _committed_attempt(repo, "gb/w-4")
    _git(repo, "checkout", "-q", "-b", "gb/w-4--GRPH-1--late", "gb/w-4")
    (repo / "one.txt").write_text("a\n")
    _git(repo, "add", "-A")
    _git(repo, *_CFG, "commit", "-qm", "one")
    _git(repo, "checkout", "-q", "-b", "gb/w-4--GRPH-1--late-aaaaaaa1", "gb/w-4")
    (repo / "two.txt").write_text("b\n")
    _git(repo, "add", "-A")
    _git(repo, *_CFG, "commit", "-qm", "two")
    _git(repo, "checkout", "-q", "main")
    choice = wt.prior_resume(repo, _row("gb/w-4", id="GRPH-1"), "main")
    assert choice.branch == "gb/w-4"
    assert choice.why == ""
    assert {r[0] for r in choice.refused} == {
        "gb/w-4--GRPH-1--late", "gb/w-4--GRPH-1--late-aaaaaaa1",
    }
    assert all(r[2] == attested and "neither contains" in r[3] for r in choice.refused)


def test_an_already_fetched_remote_divert_is_resumed(tmp_path):
    """The divert can exist only as a remote-tracking ref. No extra fetch is made to
    discover it; the name is enough for resume to fetch that one branch."""
    repo = _repo(tmp_path)
    _attested, late = _diverted_salvage(repo)
    bare = tmp_path / "bare.git"
    _git(repo, "init", "--bare", "-q", str(bare))
    _git(repo, "remote", "add", "origin", str(bare))
    _git(repo, "push", "-q", "origin", "gb/w-4", late)
    _git(repo, "branch", "-D", late)
    assert wt.prior_branch_of(repo, _row("gb/w-4", id="GRPH-2632"), "main") == late
    tree = wt.resume_bounced(repo, tmp_path / "wt", late, base="main")
    assert (tree.path / "later.txt").read_text() == "the salvage\n"


def _capture_emit(monkeypatch):
    from gbfleet import observe

    events: list[tuple[str, dict]] = []
    real = observe.emit

    def capture(event, **fields):
        events.append((event, dict(fields)))
        return real(event, **fields)

    monkeypatch.setattr(observe, "emit", capture)
    return events


def test_up_resumes_the_late_divert_and_records_that_branch(
    git_repo: Path, tmp_path: Path, scripts, state: Path, monkeypatch,
):
    """The caller in `_start`. Sabotage: when `choice.why` is set, resume
    `row["branch"]` anyway. The child starts on the attested ref, later.txt is
    absent, and `continue_prior_branch` does not name the divert.
    """
    from gbfleet.seat import Seat
    from gbfleet.supervisor import Limits, WaveBase, up
    from test_supervisor import KEY, _factory, _server

    _attested, late = _diverted_salvage(git_repo)
    row = {"status": "next", "claimed_by": "", "branch": "gb/w-4",
           "bounce_reason": "", "id": "GRPH-2632"}
    events = _capture_emit(monkeypatch)
    workspace = tmp_path / "ws"
    bound = Seat(code="WORKER-7F3K-0", server_url="http://gb.invalid", api_key=KEY,
                 item="GRPH-2632")
    wave = up(
        git_repo, [bound], _factory(scripts, "works_then_exits"),
        _server(workspace), limits=Limits(max_workers=1),
        state=state, workspace=workspace,
        items={"GRPH-2632": row},
        wave_base=WaveBase(ref="main", source="flag", note="test base"),
    )
    assert wave.resumed == [late], wave.resume_misses
    assert wave.spawned[0].branch == late
    assert row["branch"] == late
    continued = [f for event, f in events if event == "continue_prior_branch"]
    assert any(
        f.get("branch") == late and late in str(f.get("detail") or "")
        and "not dropped" in str(f.get("detail") or "")
        for f in continued
    ), continued
    shown = _git(git_repo, "show", f"{late}:later.txt")
    assert shown == "the salvage"


def test_up_names_both_tips_when_the_divert_does_not_descend(
    git_repo: Path, tmp_path: Path, scripts, state: Path, monkeypatch,
):
    """A non-descendant is not checked out. The event carries both full tips."""
    from gbfleet.seat import Seat
    from gbfleet.supervisor import Limits, WaveBase, up
    from test_supervisor import KEY, _factory, _server

    attested = _committed_attempt(git_repo, "gb/w-4")
    late = "gb/w-4--GRPH-1--late"
    _git(git_repo, "branch", late, "main")
    main = _git(git_repo, "rev-parse", "main")
    row = {"status": "next", "claimed_by": "", "branch": "gb/w-4",
           "bounce_reason": "", "id": "GRPH-1"}
    events = _capture_emit(monkeypatch)
    workspace = tmp_path / "ws"
    bound = Seat(code="WORKER-7F3K-0", server_url="http://gb.invalid", api_key=KEY,
                 item="GRPH-1")
    wave = up(
        git_repo, [bound], _factory(scripts, "works_then_exits"),
        _server(workspace), limits=Limits(max_workers=1),
        state=state, workspace=workspace,
        items={"GRPH-1": row},
        wave_base=WaveBase(ref="main", source="flag", note="test base"),
    )
    assert wave.resumed == ["gb/w-4"], wave.resume_misses
    assert wave.spawned[0].branch == "gb/w-4"
    assert row["branch"] == "gb/w-4"
    named = [
        f for event, f in events
        if event == "continue_prior_branch" and f.get("divert") == late
    ]
    assert len(named) == 1, [f for event, f in events if event == "continue_prior_branch"]
    assert named[0]["divert_tip"] == main
    assert named[0]["recorded_tip"] == attested
    assert named[0]["branch"] == "gb/w-4"
    assert _git(git_repo, "merge-base", "--is-ancestor", attested, "gb/w-4") == ""


def test_resume_slot_is_the_branch_the_divert_was_cut_from():
    """A `--late` name's last segment is `late` for every item. The slot is not."""
    assert wt.resume_slot("gb/w-4") == "4"
    assert wt.resume_slot("gb/w-5") == "5"
    assert wt.resume_slot("gb/w-4--GRPH-1--late") == "4"
    assert wt.resume_slot("gb/w-5--GRPH-2--late") == "5"
    assert wt.resume_slot("gb/w-4--GRPH-2632--late-2b6cda0f") == "4"
    assert wt.resume_slot("gb/line-81b7ab9d21fb6412-51--GRPH-2735--late") == "51"
    # The ledger already records the divert, and a newer divert was cut from it.
    assert wt.resume_slot("gb/w-4--GRPH-1--late--GRPH-1--late") == "4"
    assert wt.resume_slot("gb/w-4--late--late") == "4"
    # A backport is not a divert. Its slot stays the last segment.
    assert wt.resume_slot("backport/GRPH-1") == "1"
    assert wt.resume_slot("") == ""


def _descending_divert(repo: Path, branch: str, item: str) -> str:
    """A commit on `branch`, then a `--late` divert that still holds the salvage.

    `branch` is moved back to the attested commit. The divert descends from it.
    """
    _git(repo, "checkout", "-q", "-b", branch, "main")
    (repo / f"{item}.txt").write_text("the build\n")
    _git(repo, "add", "-A")
    _git(repo, *_CFG, "commit", "-qm", f"{item}: the build")
    attested = _git(repo, "rev-parse", "HEAD")
    (repo / f"{item}-later.txt").write_text("the salvage\n")
    _git(repo, "add", "-A")
    _git(repo, *_CFG, "commit", "-qm", f"WIP: salvaged by gbfleet items={item}")
    late = wt.divert_branch(repo, branch, item)
    _git(repo, "checkout", "-q", "main")
    _git(repo, "branch", "-f", branch, attested)
    return late


def test_up_resumes_two_late_diverts_in_one_wave(
    git_repo: Path, tmp_path: Path, scripts, state: Path,
):
    """Two items, one wave. Each `--late` divert used to take the slot `late`.

    Sabotage: in `_start`, set `slot = bounced.rsplit("-", 1)[-1]`. GRPH-2 is
    ResumeBlocked: `wave-late-bounce` already exists, so it is not resumed.
    """
    from gbfleet.seat import Seat
    from gbfleet.supervisor import Limits, WaveBase, up
    from test_supervisor import KEY, _factory, _server

    late_1 = _descending_divert(git_repo, "gb/w-4", "GRPH-1")
    late_2 = _descending_divert(git_repo, "gb/w-5", "GRPH-2")
    assert late_1 == "gb/w-4--GRPH-1--late"
    assert late_2 == "gb/w-5--GRPH-2--late"
    rows = {
        "GRPH-1": {"status": "next", "claimed_by": "", "branch": "gb/w-4",
                   "bounce_reason": "", "id": "GRPH-1"},
        "GRPH-2": {"status": "next", "claimed_by": "", "branch": "gb/w-5",
                   "bounce_reason": "", "id": "GRPH-2"},
    }
    workspace = tmp_path / "ws"
    seats = [
        Seat(code=f"WORKER-7F3K-{i}", server_url="http://gb.invalid", api_key=KEY,
             item=item)
        for i, item in enumerate(("GRPH-1", "GRPH-2"))
    ]
    wave = up(
        git_repo, seats, _factory(scripts, "works_then_exits"),
        _server(workspace), limits=Limits(max_workers=2),
        state=state, workspace=workspace,
        items=rows,
        wave_base=WaveBase(ref="main", source="flag", note="test base"),
    )
    assert wave.resume_blocked == [], wave.resume_blocked
    assert wave.resume_misses == [], wave.resume_misses
    assert set(wave.resumed) == {late_1, late_2}
    assert {c.branch for c in wave.spawned} == {late_1, late_2}
    assert {c.worktree.name for c in wave.spawned} == {
        "wave-4-bounce", "wave-5-bounce",
    }
    assert rows["GRPH-1"]["branch"] == late_1
    assert rows["GRPH-2"]["branch"] == late_2
    assert _git(git_repo, "show", f"{late_1}:GRPH-1-later.txt") == "the salvage"
    assert _git(git_repo, "show", f"{late_2}:GRPH-2-later.txt") == "the salvage"


def test_a_drain_resumes_two_slot_mates_into_distinct_bounce_folders(
    git_repo: Path, tmp_path: Path, scripts, state: Path,
):
    """GRPH-3283. The drain's `_spawn_one` names a bounce folder
    `<wave>-<slot>-bounce`. Two bounced branches both end in `-1`, so the
    second resume found the first child's folder and was `resume_blocked`
    while that child was still building.

    The first folder, including a file the child has not committed, stays.
    After that child exits, the watch loop removes the folder it used and
    leaves the other item's.

    Sabotage: in `_start`, call `resume_bounced` on
    `workspace / f"{wave_name}-{slot}-bounce"`. The second item is
    `resume_blocked` and this fails.
    """
    from gbfleet.seat import Seat
    from gbfleet.spawn import Reason, stop
    from gbfleet.supervisor import Limits, Wave, watch_tick
    from gbfleet.until_delegate import _spawn_one
    from test_supervisor import KEY, _factory, _server

    branch_a = "gb/watch-747bcaaa747bcaaa-1"
    branch_b = "gb/watch-1544f9d91544f9d9-1"
    assert wt.resume_slot(branch_a) == "1"
    assert wt.resume_slot(branch_b) == "1"
    _git(git_repo, "checkout", "-q", "-b", branch_a, "main")
    (git_repo / "a.py").write_text("from-a\n")
    _git(git_repo, "add", "a.py")
    _git(git_repo, *_CFG, "commit", "-qm", "GRPH-3237: the build")
    _git(git_repo, "checkout", "-q", "-b", branch_b, "main")
    (git_repo / "b.py").write_text("from-b\n")
    _git(git_repo, "add", "b.py")
    _git(git_repo, *_CFG, "commit", "-qm", "GRPH-3257: the build")
    _git(git_repo, "checkout", "-q", "main")

    workspace = tmp_path / "ws"
    rows = [
        {"id": "GRPH-3237", "status": "next", "claimed_by": "",
         "branch": branch_a, "bounce_reason": "tests failed"},
        {"id": "GRPH-3257", "status": "next", "claimed_by": "",
         "branch": branch_b, "bounce_reason": "tests failed"},
    ]
    client = _server(workspace, items=rows)
    wave = Wave()
    children: list = []
    occupied: set[str] = set()
    limits = Limits(max_workers=2)

    def spawn(item: str, code: str) -> None:
        _spawn_one(
            wave, children, occupied, lambda: None,
            Seat(code=code, server_url="http://gb.invalid", api_key=KEY, item=item),
            _factory(scripts, "works_until_released"), git_repo, workspace, "watch",
            client, limits, client, False, base="main",
        )

    try:
        spawn("GRPH-3237", "WORKER-7F3K-1")
        assert wave.resume_blocked == [], wave.resume_blocked
        first = next(c for c in children if c.branch == branch_a)
        assert Path(first.worktree).name == "watch-1-bounce"
        (Path(first.worktree) / "notes.txt").write_text("uncommitted\n")

        spawn("GRPH-3257", "WORKER-7F3K-2")
        assert wave.resume_blocked == [], (wave.resume_blocked, wave.resume_misses, wave.failures)
        assert wave.resume_misses == [], wave.resume_misses
        second = next(c for c in children if c.branch == branch_b)
        assert Path(second.worktree).name == "watch-1-bounce-2"
        assert Path(second.worktree) != Path(first.worktree)
        assert (Path(second.worktree) / "b.py").read_text() == "from-b\n"
        assert (Path(first.worktree) / "notes.txt").read_text() == "uncommitted\n"
        assert (Path(first.worktree) / "a.py").read_text() == "from-a\n"

        stop(first, Reason.ASKED)
        watch_tick(wave, children, limits, client)
        assert not Path(first.worktree).exists(), wave.failures
        assert Path(second.worktree).is_dir()
        assert (Path(second.worktree) / "b.py").read_text() == "from-b\n"
        assert not (Path(second.worktree) / "notes.txt").exists()
    finally:
        for child in children:
            if getattr(child, "running", False):
                stop(child, Reason.ASKED)
