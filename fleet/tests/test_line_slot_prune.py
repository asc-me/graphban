"""GRPH-2234: a long-lived line drain prunes its own spent local branches.

A line wave never retires, and nothing deleted the local `gb/<wave>-N` branch a child
left behind, so the slot search ran out of names under 1000 and every spawn after that
failed with a ConfigError. These tests pin the three halves of the fix: what the prune
may delete, that the slot search then finds the freed name, and that a slot space that
is still full is said once as a stall with its counts.
"""

from __future__ import annotations

import subprocess
from pathlib import Path

import pytest

from gbfleet import github_budget
from gbfleet import observe
from gbfleet import supervisor as sup
from gbfleet import until as until_mod
from gbfleet import until_delegate
from gbfleet import worktree as wt_mod
from gbfleet.seat import Seat
from gbfleet.supervisor import Limits, Wave, _start


def _git(repo: Path, *args: str) -> str:
    return subprocess.run(
        ["git", *args], cwd=str(repo), check=True, capture_output=True, text=True,
    ).stdout.strip()


def _commit_on(repo: Path, branch: str, name: str, start: str = "main") -> str:
    """A commit on `branch` (created from `start`) that no other ref has."""
    _git(repo, "checkout", "-q", "-B", branch, start)
    (repo / name).write_text(name + "\n", encoding="utf-8")
    _git(repo, "add", name)
    _git(repo, "commit", "-qm", name)
    sha = _git(repo, "rev-parse", "HEAD")
    _git(repo, "checkout", "-q", "main")
    return sha


def _kinds(repo: Path, tmp_path: Path) -> dict[str, str]:
    """One local `gb/line-N` of each kind the acceptance names. Returns name -> tip."""
    main = _git(repo, "rev-parse", "main")
    tips: dict[str, str] = {}
    # 1. Reviewer tree / squash-merged-then-rebased: no commits beyond trunk.
    _git(repo, "branch", "gb/line-1", "main")
    tips["gb/line-1"] = main
    # 2. Squash-merged: its own commit, and a MERGED PR's head is exactly that commit.
    tips["gb/line-2"] = _commit_on(repo, "gb/line-2", "merged.txt")
    # 3. Closed without merging: same, with a CLOSED PR.
    tips["gb/line-3"] = _commit_on(repo, "gb/line-3", "closed.txt")
    # 4. Unique: a merged PR on this NAME, but its head is an earlier commit. The tip
    #    carries work found nowhere else.
    earlier = _commit_on(repo, "gb/line-4", "first.txt")
    tips["gb/line-4"] = _commit_on(repo, "gb/line-4", "later.txt", start="gb/line-4")
    tips["earlier-4"] = earlier
    # 5. Open PR, tip already in trunk.
    _git(repo, "branch", "gb/line-5", "main")
    tips["gb/line-5"] = main
    # 6. Held by a worktree, tip already in trunk.
    _git(repo, "branch", "gb/line-6", "main")
    _git(repo, "worktree", "add", "-q", str(tmp_path / "held"), "gb/line-6")
    tips["gb/line-6"] = main
    # 7. Another wave whose name starts the same way: never this wave's to touch.
    _git(repo, "branch", "gb/line-foo-1", "main")
    return tips


def _prs(tips: dict[str, str]) -> list[dict]:
    return [
        {"state": "MERGED", "headRefName": "gb/line-2", "headRefOid": tips["gb/line-2"]},
        {"state": "CLOSED", "headRefName": "gb/line-3", "headRefOid": tips["gb/line-3"]},
        {"state": "MERGED", "headRefName": "gb/line-4", "headRefOid": tips["earlier-4"]},
        {"state": "OPEN", "headRefName": "gb/line-5", "headRefOid": tips["gb/line-5"]},
    ]


def _local(repo: Path) -> set[str]:
    out = _git(repo, "for-each-ref", "--format=%(refname:short)", "refs/heads/gb/")
    return set(out.split())


def test_prune_deletes_only_the_safe_kinds(git_repo: Path, tmp_path: Path):
    """Sabotage: match a merged PR by branch NAME instead of head commit, and
    `gb/line-4` — whose tip is in no PR and no trunk — is deleted. This fails."""
    tips = _kinds(git_repo, tmp_path)
    remote_before = _git(git_repo, "remote")

    pruned = wt_mod.prune_wave_branches(git_repo, "line", "main", _prs(tips))

    assert sorted(pruned.removed) == ["gb/line-1", "gb/line-2", "gb/line-3"]
    assert pruned.kept == {
        "gb/line-4": wt_mod.KEPT_UNIQUE,
        "gb/line-5": wt_mod.KEPT_OPEN_PR,
        "gb/line-6": wt_mod.KEPT_WORKTREE,
    }
    assert _local(git_repo) == {"gb/line-4", "gb/line-5", "gb/line-6", "gb/line-foo-1"}
    # The unique commit is still reachable from its branch.
    assert _git(git_repo, "rev-parse", "gb/line-4") == tips["gb/line-4"]
    assert _git(git_repo, "remote") == remote_before
    assert pruned.kept_unique() == 1


def test_prune_never_deletes_on_an_unread_pr_listing(git_repo: Path, tmp_path: Path):
    _kinds(git_repo, tmp_path)
    before = _local(git_repo)
    pruned = wt_mod.prune_wave_branches(git_repo, "line", "main", None,
                                        gh_auth=lambda _repo: None)
    assert pruned.removed == [] and pruned.skipped
    assert _local(git_repo) == before
    pruned = wt_mod.prune_wave_branches(git_repo, "line", "", [])
    assert pruned.removed == [] and pruned.skipped
    assert _local(git_repo) == before


# GRPH-2559. Sabotage: drop the `logged_in is False` branch in prune_wave_branches; the
# first test goes red. Make it fire on None; the second goes red.
def test_an_unread_listing_because_gh_is_not_logged_in_says_so(git_repo: Path,
                                                               tmp_path: Path):
    _kinds(git_repo, tmp_path)
    before = _local(git_repo)
    pruned = wt_mod.prune_wave_branches(git_repo, "line", "main", None,
                                        gh_auth=lambda _repo: False)
    assert pruned.removed == []
    assert _local(git_repo) == before
    assert "not logged in" in pruned.skipped
    assert "deploy key only pushes" in pruned.skipped
    assert "could not be read" not in pruned.skipped


def test_a_listing_that_failed_with_gh_logged_in_stays_could_not_be_read(
        git_repo: Path, tmp_path: Path):
    _kinds(git_repo, tmp_path)
    before = _local(git_repo)
    for answer in (True, None):
        pruned = wt_mod.prune_wave_branches(git_repo, "line", "main", None,
                                            gh_auth=lambda _repo, a=answer: a)
        assert pruned.skipped == "the PR listing could not be read"
        assert pruned.removed == [] and _local(git_repo) == before


def test_gh_logged_in_reads_the_exit_code_and_never_the_token(monkeypatch, tmp_path: Path):
    import subprocess as sp

    def run(code, out="", err=""):
        return lambda *a, **k: sp.CompletedProcess([], code, out, err)

    monkeypatch.setattr(wt_mod.subprocess, "run", run(0, err="Token: gho_****"))
    assert wt_mod.gh_logged_in(tmp_path) is True
    # The answer is cached for the run. Each scenario is a fresh probe.
    github_budget.reset()
    monkeypatch.setattr(wt_mod.subprocess, "run", run(
        1, err="You are not logged into any GitHub hosts. To log in, run: gh auth login"))
    assert wt_mod.gh_logged_in(tmp_path) is False
    github_budget.reset()
    monkeypatch.setattr(wt_mod.subprocess, "run", run(1, err="HTTP 502"))
    assert wt_mod.gh_logged_in(tmp_path) is None

    def missing(*a, **k):
        raise FileNotFoundError("gh")
    github_budget.reset()
    monkeypatch.setattr(wt_mod.subprocess, "run", missing)
    assert wt_mod.gh_logged_in(tmp_path) is None
    assert "gho_" not in wt_mod.GH_NOT_LOGGED_IN


def test_prune_never_touches_a_remote_branch(git_repo: Path, tmp_path: Path):
    origin = tmp_path / "origin.git"
    _git(tmp_path, "init", "-q", "--bare", str(origin))
    _git(git_repo, "remote", "add", "origin", str(origin))
    _git(git_repo, "branch", "gb/line-1", "main")
    _git(git_repo, "push", "-q", "origin", "main", "gb/line-1")

    pruned = wt_mod.prune_wave_branches(git_repo, "line", "main", [])

    assert pruned.removed == ["gb/line-1"]
    assert "refs/heads/gb/line-1" in _git(origin, "for-each-ref", "refs/heads/")


def _fill(repo: Path, n: int) -> None:
    """`n` stale local slot branches, all at trunk — merged leftovers."""
    main = _git(repo, "rev-parse", "main")
    lines = "".join(f"create refs/heads/gb/line-{i} {main}\n" for i in range(1, n + 1))
    # Bytes: text mode on Windows would send `\r\n` and git refuses the `\r`.
    subprocess.run(["git", "update-ref", "--stdin"], cwd=str(repo),
                   input=lines.encode("utf-8"), check=True)


@pytest.fixture
def no_launch(monkeypatch):
    """`_start` up to the launch, with the launch recorded instead of run."""
    launched: list = []

    def fake_start_one(tree, *args, **kwargs):
        launched.append(tree)

    monkeypatch.setattr(sup, "start_one", fake_start_one)
    return launched


def _run_start(repo: Path, workspace: Path, wave: Wave) -> None:
    list(_start(
        wave, [Seat(code="WORKER-1", server_url="http://gb.invalid", api_key="k")],
        lambda *a, **k: None, repo, workspace, "line", None, Limits(max_workers=1),
        base="main",
    ))


def test_slot_search_finds_the_name_the_prune_freed(git_repo, tmp_path, no_launch):
    """1000 stale merged branches, a cycle's prune, then a spawn on a freed slot."""
    _fill(git_repo, 1000)
    wave = Wave()
    state: dict = {}

    pruned = until_mod._prune_wave_slots(wave, git_repo, "line", "main", state,
                                         prs=lambda _repo: [])

    assert pruned is not None and len(pruned.removed) == 1000
    _run_start(git_repo, tmp_path / "ws", wave)
    assert wave.slots_exhausted == {}, wave.failures
    assert [t.branch for t in no_launch] == ["gb/line-1"]


def test_without_the_prune_the_same_repo_stalls_with_counts(
    git_repo, tmp_path, no_launch, monkeypatch,
):
    _fill(git_repo, 1000)
    # GRPH-2462: the slot search asks `branch_exists` once per name, and each ask is a `git
    # rev-parse` process: 1000 of them took 10s alone and 43s beside the rest of the suite.
    # The same answers come from one listing of the refs `_fill` just wrote. The search, its
    # counts and its message are still the real ones, and `asked` holds it to one ask a slot.
    heads = set(_git(git_repo, "for-each-ref", "--format=%(refname:short)", "refs/heads").split())
    assert len(heads) == 1001, sorted(heads)[:5]
    asked: list[str] = []

    def listed(repo, branch: str) -> bool:
        assert Path(repo) == git_repo
        asked.append(branch)
        return branch in heads

    monkeypatch.setattr(wt_mod, "branch_exists", listed)
    wave = Wave()
    _run_start(git_repo, tmp_path / "ws", wave)
    assert asked == [f"gb/line-{i}" for i in range(1, 1001)]
    assert no_launch == []
    assert wave.slots_exhausted["local"] == 1000
    assert wave.slots_exhausted["remote"] == 0
    assert "no free gb/line-* slot under 1000" in wave.slots_exhausted["detail"]


def test_prune_is_not_asked_again_for_an_unchanged_set(git_repo, tmp_path):
    tips = _kinds(git_repo, tmp_path)
    asked: list = []

    def prs(_repo):
        asked.append(1)
        return _prs(tips)

    now = [0.0]
    state: dict = {}
    wave = Wave()
    events: list = []
    real = observe.emit
    try:
        observe.emit = lambda name, **kw: events.append((name, kw))
        until_mod._prune_wave_slots(wave, git_repo, "line", "main", state,
                                    prs=prs, clock=lambda: now[0])
        until_mod._prune_wave_slots(wave, git_repo, "line", "main", state,
                                    prs=prs, clock=lambda: now[0])
        assert len(asked) == 1
        now[0] += until_mod.PRUNE_RECHECK_SECONDS + 1
        until_mod._prune_wave_slots(wave, git_repo, "line", "main", state,
                                    prs=prs, clock=lambda: now[0])
        assert len(asked) == 2
    finally:
        observe.emit = real
    first = [kw for name, kw in events if name == "branch_prune"][0]
    assert first["removed"] == 3
    assert first["kept"] == {
        "gb/line-4": wt_mod.KEPT_UNIQUE,
        "gb/line-5": wt_mod.KEPT_OPEN_PR,
        "gb/line-6": wt_mod.KEPT_WORKTREE,
    }


def test_a_full_slot_space_is_one_stall_not_a_config_error(monkeypatch):
    """`_spawn_one` raises SlotStall, and the stall is said once per process."""
    wave = Wave()
    wave.last_prune = wt_mod.Pruned(kept={"gb/line-9": wt_mod.KEPT_UNIQUE})

    def full(wave, *args, **kwargs):
        wave.failures.append("line-1000: no free gb/line-* slot under 1000")
        wave.slots_exhausted = {"wave": "line", "local": 990, "remote": 10,
                                "detail": "no free gb/line-* slot under 1000"}
        return []

    monkeypatch.setattr(until_delegate, "_start", full)
    monkeypatch.setattr(until_delegate, "item_status", lambda planner: {})
    events: list = []
    monkeypatch.setattr(observe, "emit", lambda name, **kw: events.append((name, kw)))

    for _ in range(3):
        with pytest.raises(until_mod.SlotStall) as caught:
            until_mod._spawn_one(
                wave, [], set(), lambda: None,
                Seat(code="WORKER-1", server_url="http://gb.invalid", api_key="k"),
                lambda *a, **k: None, Path("."), Path("."), "line", None,
                Limits(max_workers=1), None, False,
            )
        assert not isinstance(caught.value, until_mod.ConfigError)
        until_mod._note_slot_stall(wave, caught.value)

    stalls = [kw for name, kw in events if name == "slot_stall"]
    assert len(stalls) == 1
    assert (stalls[0]["local"], stalls[0]["remote"], stalls[0]["kept_unique"]) == (990, 10, 1)
    assert len([s for s in wave.spawn_failed if s.startswith("slot_stall")]) == 1


def test_the_drain_prunes_at_the_start_of_each_cycle():
    """The loop calls the prune before anything in the cycle can spawn."""
    import inspect

    src = inspect.getsource(until_mod)
    loop = src.index("    prune_state: dict = {}\n    while True:")
    call = src.index(
        "_prune_wave_slots(\n"
        "            wave, repo, wave_name, base, prune_state,\n"
        "            leases=drain.leases if drain is not None else None,\n"
        "            children=children,\n"
        "            done_of=lambda: _done_for_prune(planner),",
        loop)
    assert call < src.index("watch_tick(wave, children", loop)


def test_the_batch_delete_reaches_git_as_bytes(git_repo, monkeypatch):
    """Text mode on Windows writes `\\r\\n` into the pipe, and `git update-ref --stdin`
    refuses the `\\r` on every line. The batch must go to git as bytes, not text."""
    _fill(git_repo, 3)
    real = wt_mod.subprocess.run
    sent: list = []

    def spy(cmd, *args, **kwargs):
        if cmd[:3] == ["git", "update-ref", "--stdin"]:
            sent.append(kwargs.get("input"))
            assert not kwargs.get("text") and not kwargs.get("universal_newlines")
        return real(cmd, *args, **kwargs)

    monkeypatch.setattr(wt_mod.subprocess, "run", spy)
    pruned = wt_mod.prune_wave_branches(git_repo, "line", "main", [])
    assert sorted(pruned.removed) == ["gb/line-1", "gb/line-2", "gb/line-3"]
    assert len(sent) == 1 and isinstance(sent[0], bytes) and b"\r" not in sent[0]
