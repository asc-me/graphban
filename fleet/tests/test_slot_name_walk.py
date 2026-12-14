"""GRPH-2498: a slot-name walk past hundreds of taken names is one read and one claim.

Fleet 0.18.71 claimed every candidate name on the remote (a push), read it (an
`ls-remote`) and, on finding it taken, released the claim (another push): three GitHub
round trips per taken name. The line wave had about 260 old `gb/line-N` heads on origin,
so one spawn cost about eight minutes and every drain stalled past its watchdog.

Now one `ls-remote` lists the wave's heads AND its slot claims, a name it shows taken gets
neither a claim push nor a release push, and a fresh listing stands in for the per-name
read after the claim. The claim stays the compare-and-swap that arbitrates.

All against one real bare remote and real git.

Sabotage, each run against this file (what failed is in the item's evidence):

(a) drop the slot pattern from the `ls-remote` in `taken_wave_names`: the live-claims test
    pushes a claim for each claimed name and releases nothing it could.
(b) make `_listing_answers` return False: the 260-name test makes 3 calls, not 2.
(c) make `_abandoned_claims` return set(): an abandoned claim is skipped for good and the
    takeover test cuts gb/w-2.
(d) drop `reserve_remote_name` from `worktree.create`: the two-cuts race takes one name twice.
(e) drop the `read_at` age check from `_listing_answers`: the stale-listing test makes no
    per-name read.
"""
from __future__ import annotations

import subprocess
import time
from pathlib import Path

import pytest

from gbfleet import supervisor as sup
from gbfleet import worktree as wt
from gbfleet.seat import Seat
from gbfleet.supervisor import Limits, Wave, _start


def _git(cwd: Path, *args: str) -> str:
    return subprocess.run(["git", "-C", str(cwd), *args], capture_output=True, text=True,
                          check=True).stdout.strip()


def _clone(origin: Path, path: Path) -> Path:
    subprocess.run(["git", "clone", "-q", str(origin), str(path)], check=True,
                   capture_output=True)
    _git(path, "config", "user.email", "test@example.invalid")
    _git(path, "config", "user.name", "Test")
    return path


def _remote_refs(bare: Path, prefix: str = "refs/") -> dict[str, str]:
    out = _git(bare, "for-each-ref", "--format=%(refname) %(objectname)", prefix)
    return dict(line.split() for line in out.splitlines())


class World:
    def __init__(self, origin: Path, a: Path, b: Path, tmp: Path):
        self.origin, self.a, self.b, self.tmp = origin, a, b, tmp
        self.main = _git(a, "rev-parse", "main")


@pytest.fixture
def world(git_repo: Path, tmp_path: Path) -> World:
    """One bare remote and two separate clones of it: two drains on two machines."""
    origin = tmp_path / "origin.git"
    subprocess.run(["git", "init", "-q", "--bare", "-b", "main", str(origin)], check=True)
    _git(git_repo, "remote", "add", "origin", str(origin))
    _git(git_repo, "push", "-q", "origin", "main:main")
    return World(origin, _clone(origin, tmp_path / "clone-a"),
                 _clone(origin, tmp_path / "clone-b"), tmp_path)


@pytest.fixture
def no_launch(monkeypatch):
    launched: list = []
    monkeypatch.setattr(sup, "start_one", lambda tree, *a, **k: launched.append(tree))
    return launched


@pytest.fixture
def remote_calls(monkeypatch) -> list[list[str]]:
    """Every git call that talks to the remote, by argv (ls-remote, push, fetch)."""
    calls: list[list[str]] = []
    real = wt._bounded_git

    def counting(cmd, *args, **kwargs):
        if len(cmd) > 1 and cmd[1] in ("ls-remote", "push", "fetch") and "--get-url" not in cmd:
            calls.append(list(cmd))
        return real(cmd, *args, **kwargs)

    monkeypatch.setattr(wt, "_bounded_git", counting)
    return calls


def _heads(origin: Path, first: int, last: int, sha: str) -> None:
    # Bytes, not text: in text mode Python writes "\n" to the pipe as os.linesep, and on
    # Windows `git update-ref --stdin` dies on the "\r" ("create ...: extra input").
    lines = "".join(f"create refs/heads/gb/w-{n} {sha}\n" for n in range(first, last + 1))
    done = subprocess.run(["git", "-C", str(origin), "update-ref", "--stdin"],
                          input=lines.encode("ascii"), capture_output=True)
    assert done.returncode == 0, f"update-ref --stdin failed: {done.stderr!r}"


def _cut(repo: Path, workspace: Path, wave_name: str = "w") -> Wave:
    wave = Wave()
    list(_start(
        wave, [Seat(code="WORKER-1", server_url="http://gb.invalid", api_key="k")],
        lambda *a, **k: None, repo, workspace, wave_name, None, Limits(max_workers=1),
        base="main",
    ))
    return wave


def _pushes_naming(calls: list[list[str]], names: set[str]) -> list[list[str]]:
    return [c for c in calls if c[1] == "push"
            and any(c[-1].endswith(f"refs/gbfleet/slots/{n}") for n in names)]


def test_a_walk_past_260_taken_names_is_one_read_and_one_claim(world, no_launch, remote_calls):
    _heads(world.origin, 1, 260, world.main)

    wave = _cut(world.a, world.tmp / "ws-a")

    assert not wave.failures, wave.failures
    assert [t.branch for t in no_launch] == ["gb/w-261"]
    assert len(remote_calls) <= 2, remote_calls
    [read] = [c for c in remote_calls if c[1] == "ls-remote"]
    assert read[-2:] == ["refs/gbfleet/slots/gb/w-*", "refs/heads/gb/w-*"]
    # No claim and no release for any name the read showed taken.
    assert _pushes_naming(remote_calls, {f"gb/w-{n}" for n in range(1, 261)}) == []
    assert [c for c in remote_calls if c[1] == "push"][0][-1].endswith("slots/gb/w-261")
    # The tracking for the skips is still said once per name.
    assert len(wave.remote_taken) == 260


def test_names_another_clone_holds_a_claim_on_get_no_push(world, no_launch, remote_calls):
    """Clone B holds live claims on gb/w-1..5 and heads gb/w-6..10 exist. A's walk claims
    none of them and releases none of them: gb/w-11 is the only push."""
    for n in range(1, 6):
        wt.reserve_remote_name(world.b, f"gb/w-{n}", world.main)
    _heads(world.origin, 6, 10, world.main)
    before = _remote_refs(world.origin, "refs/gbfleet/")
    remote_calls.clear()

    wave = _cut(world.a, world.tmp / "ws-a")

    assert not wave.failures, wave.failures
    assert [t.branch for t in no_launch] == ["gb/w-11"]
    assert _pushes_naming(remote_calls, {f"gb/w-{n}" for n in range(1, 11)}) == []
    assert len([c for c in remote_calls if c[1] == "push"]) == 1, remote_calls
    assert len([c for c in remote_calls if c[1] == "ls-remote"]) == 1, remote_calls
    after = _remote_refs(world.origin, "refs/gbfleet/")
    assert {k: v for k, v in after.items() if k in before} == before
    assert any("claimed on origin by another clone" in s for s in wave.remote_taken)
    # Clone A stored none of B's claims as its own.
    assert _git(world.a, "for-each-ref", "refs/gbfleet/slots/gb/w-1") == ""


def test_an_abandoned_claim_is_still_taken_over_by_the_walk(world, no_launch, monkeypatch):
    monkeypatch.setenv("GIT_COMMITTER_DATE", f"@{int(time.time() - wt.SLOT_CLAIM_TTL - 3600)} +0000")
    wt.reserve_remote_name(world.b, "gb/w-1", world.main)
    monkeypatch.delenv("GIT_COMMITTER_DATE")
    old = _remote_refs(world.origin)["refs/gbfleet/slots/gb/w-1"]

    named = wt.taken_wave_names(world.a, "w")
    assert named.read and "gb/w-1" not in named.names

    wave = _cut(world.a, world.tmp / "ws-a")

    assert not wave.failures, wave.failures
    assert [t.branch for t in no_launch] == ["gb/w-1"]
    assert _remote_refs(world.origin)["refs/gbfleet/slots/gb/w-1"] != old


def test_a_claim_whose_age_cannot_be_read_is_skipped_as_live(world, monkeypatch):
    monkeypatch.setenv("GIT_COMMITTER_DATE", f"@{int(time.time() - wt.SLOT_CLAIM_TTL - 3600)} +0000")
    wt.reserve_remote_name(world.b, "gb/w-1", world.main)
    monkeypatch.delenv("GIT_COMMITTER_DATE")
    real = wt._bounded_git

    def no_fetch(cmd, *args, **kwargs):
        if cmd[1:2] == ["fetch"]:
            return subprocess.CompletedProcess(cmd, 128, stdout="", stderr="fatal: timed out")
        return real(cmd, *args, **kwargs)

    monkeypatch.setattr(wt, "_bounded_git", no_fetch)

    assert "gb/w-1" in wt.taken_wave_names(world.a, "w").names


def test_two_cuts_against_one_remote_at_once_get_different_names(world, monkeypatch):
    """Both clones read gb/w-1..50 taken and gb/w-51 free. B's claim lands between A's read
    and A's claim; A's claim is refused and its walk moves on to gb/w-52."""
    _heads(world.origin, 1, 50, world.main)
    launched: list = []
    monkeypatch.setattr(sup, "start_one", lambda tree, *a, **k: launched.append(tree))
    real = wt.reserve_remote_name
    raced: list[str] = []

    def racing(repo, branch, sha):
        if Path(repo) == world.a and not raced:
            raced.append(branch)
            assert not _cut(world.b, world.tmp / "ws-b").failures
        return real(repo, branch, sha)

    monkeypatch.setattr(wt, "reserve_remote_name", racing)

    wave = _cut(world.a, world.tmp / "ws-a")

    assert raced == ["gb/w-51"]
    assert not wave.failures, wave.failures
    assert sorted(t.branch for t in launched) == ["gb/w-51", "gb/w-52"]
    assert [t.branch for t in launched if t.repo == world.a] == ["gb/w-52"]


def test_a_stale_listing_does_not_stand_in_for_the_read(world, remote_calls):
    """A listing older than `LISTING_FRESH_SECONDS` is not trusted: `create` reads the name
    after claiming it, as it did before."""
    listed = wt.taken_wave_names(world.a, "w")
    stale = wt.TakenNames(listed.names, heads=listed.heads, read=True,
                          read_at=listed.read_at - wt.LISTING_FRESH_SECONDS - 1)
    remote_calls.clear()

    wt.create(world.a, world.tmp / "kid", wave="w", agent_id="1", listed=stale)

    assert [c[-1] for c in remote_calls if c[1] == "ls-remote"] == ["refs/heads/gb/w-1"]


def test_a_fresh_listing_stands_in_for_the_read(world, remote_calls):
    listed = wt.taken_wave_names(world.a, "w")
    remote_calls.clear()

    wt.create(world.a, world.tmp / "kid", wave="w", agent_id="1", listed=listed)

    assert [c[1] for c in remote_calls] == ["push"], remote_calls


def test_this_clones_own_leftover_claim_is_not_skipped(world, no_launch):
    """A's own claim, recorded here and still on the remote (its release went unanswered),
    is not another clone's: the walk claims gb/w-1 again and `reserve_remote_name` drops
    the leftover first."""
    wt.reserve_remote_name(world.a, "gb/w-1", world.main)

    assert "gb/w-1" not in wt.taken_wave_names(world.a, "w").names
    wave = _cut(world.a, world.tmp / "ws-a")

    assert not wave.failures, wave.failures
    assert [t.branch for t in no_launch] == ["gb/w-1"]
