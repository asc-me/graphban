"""GRPH-2959: a rework is resumed on the branch that holds the item's work, or told where it is.

GRPH-2916 was sent back for red CI on `...-14`. Three delegations closed with no child, and
the fourth child was cut from the trunk on `...-16` with none of the item's commits, while
-14 was on origin and in the clone. These go through the drain's own `_spawn_one`.

Sabotage, each against this file:

(a) `_spawn_one` drops its `warm.seat_rows` call: the unread-board, blank-branch, empty-branch
    and foreign-branch tests are cut from the base and fail.
(b) `factory` passes no `earlier`: both unreadable-head tests fail.
(c) `seat_rows` drops its "start over" test: the fresh branch is thrown away and cut again.
"""
from __future__ import annotations

from pathlib import Path

import pytest

from gbfleet import observe, until_delegate, warm
from gbfleet.seat import Seat
from gbfleet.supervisor import Limits, Wave
from tests.test_bounced_retry_base import (  # noqa: F401 - `bounced` is a fixture
    BRANCH, ITEM, _brief, _commit, _contains, _git, bounced,
)
from tests.test_supervisor import KEY, _factory, _server
from tests.test_warm_rework import NOW, SESSION, _session, fake  # noqa: F401 - a fixture

RED = "gbfleet CI red: failing check: Fleet tests (Windows) (1/3)"


def _details(head: str, *, branch: str = BRANCH, reason: str = RED, at: str = BRANCH) -> dict:
    """The item after a bounce and a delegation that closed with no claim."""
    return {
        "id": ITEM, "status": "next", "claimed_by": "", "branch": branch,
        "bounce_reason": reason, "touchpoints": ["built.py"],
        "evidence": [{"kind": "note", "detail": (
            f"gbfleet: build outcome: committed — the child committed its work onto `{at}` "
            f"`{head[:12]}`; gbfleet: head is {head}")}],
        "brief": {"session": None, "attempts": [
            {"state": "finished", "outcome": "bounced", "declared_model": "opus"},
            {"state": "closed", "outcome": None, "declared_model": None}]},
    }


@pytest.fixture
def drain(tmp_path: Path, scripts, monkeypatch):
    """Spawns in one drain: `spawn(repo, details, rows)`. `rows` is what the board read gave."""
    workspace = tmp_path / "ws"
    children: list = []
    occupied: set[str] = set()
    events: list[tuple[str, dict]] = []
    emit = observe.emit
    monkeypatch.setattr(observe, "emit",
                        lambda name, **kw: (events.append((name, kw)), emit(name, **kw))[1])

    def spawn(repo: Path, details: dict, rows: dict, *, registers: bool = True):
        monkeypatch.setattr(until_delegate, "item_status", lambda _planner: dict(rows))
        client = _server(workspace, blind=not registers,
                         items=[{"id": k, **v} for k, v in rows.items()])
        script = "works_then_exits" if registers else "exits_badly"
        wave = Wave()
        children[:] = [c for c in children if c.running]
        until_delegate._spawn_one(
            wave, children, occupied, lambda: None,
            Seat(code="WORKER-7F3K", server_url="http://gb.invalid", api_key=KEY, item=ITEM),
            _factory(scripts, script), repo, workspace, "w", client,
            Limits(max_workers=1), client, False, base="origin/main",
            rework=warm.read(ITEM, details),
        )
        (child,) = wave.spawned
        child.process.wait(timeout=30)
        return child, wave

    spawn.events = events
    return spawn


def _row(details: dict) -> dict:
    return {ITEM: {k: details[k] for k in ("status", "claimed_by", "branch", "bounce_reason")}}


def test_a_bounce_then_a_delegation_with_no_claim_then_an_unread_board_resumes_the_branch(
    bounced, drain,  # noqa: F811
):
    """The incident's shape. The middle spawn starts a child that never registers; the last
    one's board read fails, which `item_status` answers with `{}`."""
    repo, head, move = bounced
    trunk = move({"later.py": "y = 1\n"})
    details = _details(head)
    dead, wave = drain(repo, details, _row(details), registers=False)
    assert "before registering" in wave.failures[0], "the middle spawn must claim nothing"
    _git(repo, "worktree", "remove", "--force", str(dead.worktree))  # what the drain's reap does

    child, wave = drain(repo, details, {})
    tree = Path(child.worktree)
    assert child.branch == BRANCH and wave.resumed == [BRANCH]
    assert _contains(tree, head, "HEAD"), "the bounced work is not in the rework's branch"
    assert _contains(tree, trunk, "HEAD")
    assert "does NOT hold the earlier work" not in _brief(child)
    assert any(n == "rework_row_from_details" and kw["item"] == ITEM for n, kw in drain.events)
    assert wave.declared[ITEM] == ["built.py"], "the declaration came from the details too"


@pytest.mark.parametrize("recorded", ["", "gb/w-7", "gb/w-8"], ids=["blank", "empty", "foreign"])
def test_a_recorded_branch_without_the_items_work_gives_way_to_the_earlier_head(
    bounced, drain, recorded,  # noqa: F811
):
    """`branch` is whatever the last child registered: an empty cut, or another item's slot."""
    repo, head, _move = bounced
    _git(repo, "branch", "gb/w-7", "main")
    _git(repo, "checkout", "-q", "-b", "gb/w-8", "main")
    _commit(repo, "GRPH-5: another item", {"other.py": "z = 1\n"})
    _git(repo, "checkout", "-q", "main")
    details = _details(head, branch=recorded)
    child, _wave = drain(repo, details, _row(details))
    assert child.branch == BRANCH
    assert _contains(Path(child.worktree), head, "HEAD")
    assert not (Path(child.worktree) / "other.py").exists()


def test_the_earlier_branch_is_fetched_when_only_the_remote_has_it(bounced, drain):  # noqa: F811
    repo, head, _move = bounced
    _git(repo, "branch", "-D", BRANCH)
    child, _wave = drain(repo, _details(head, branch=""), {})
    assert child.branch == BRANCH and _contains(Path(child.worktree), head, "HEAD")


def test_a_recorded_branch_with_its_own_commits_is_kept(bounced, drain):  # noqa: F811
    """A rework that moved on: an older head on another branch does not take it back."""
    repo, head, _move = bounced
    _git(repo, "checkout", "-q", "-b", "gb/w-7", "main")
    newer = _commit(repo, f"{ITEM}: the second attempt", {"second.py": "z = 1\n"})
    _git(repo, "checkout", "-q", "main")
    details = _details(head, branch="gb/w-7")
    child, _wave = drain(repo, details, _row(details))
    assert child.branch == "gb/w-7" and _contains(Path(child.worktree), newer, "HEAD")
    assert "does NOT hold the earlier work" not in _brief(child)


GONE = "0e7c71bb2b2e722155aa9a67f5af4bebdb3127fc"


def test_an_unreadable_earlier_head_is_named_to_a_fresh_child(bounced, drain):  # noqa: F811
    repo, _head, _move = bounced
    child, _wave = drain(repo, _details(GONE, branch="", at="gb/w-14"), {})
    text = _brief(child)
    assert child.branch not in (BRANCH, "gb/w-14")
    assert f"`{child.branch}` does NOT hold the earlier work on {ITEM}" in text
    assert f"on `gb/w-14` at `{GONE}`" in text
    assert "committed on the item's branch" not in text
    assert any(n == "rework_without_earlier_work" for n, _kw in drain.events)


def test_an_earlier_head_its_branch_no_longer_holds_is_not_resumed(bounced, drain):  # noqa: F811
    """The branch was reset after the attempt: the commit object is still here, but resuming
    that branch would hand the child none of the item's work."""
    repo, head, _move = bounced
    _git(repo, "branch", "-f", BRANCH, "main")
    _git(repo, "push", "-q", "--force", "origin", BRANCH)
    _git(repo, "fetch", "-q", "origin")
    child, _wave = drain(repo, _details(head, branch=""), {})
    assert child.branch != BRANCH
    assert f"on `{BRANCH}` at `{head}`" in _brief(child)
    assert not any(n == "rework_earlier_branch" for n, _kw in drain.events)


def test_an_unreadable_earlier_head_is_named_to_a_resumed_session(
    bounced, drain, fake, monkeypatch,  # noqa: F811
):
    """The incident's child was the builder's own session, resumed on an empty branch."""
    repo, _head, _move = bounced
    monkeypatch.setattr(warm, "_now", lambda: NOW.timestamp())
    details = _details(GONE, branch="", at="gb/w-14")
    details["brief"]["session"] = _session()
    child, _wave = drain(repo, details, {})
    turn = _brief(child)
    assert [sid for sid, _cwd in fake.calls] == [SESSION]
    assert turn.index("You are being resumed") < turn.index(f"on `gb/w-14` at `{GONE}`")
    assert turn.index(GONE) < turn.index(RED), "where the work is comes before the rework"


def test_a_start_over_bounce_does_not_go_back_to_the_earlier_head(bounced, drain):  # noqa: F811
    """Even once the fresh branch has been cut, registered, and left empty."""
    repo, head, _move = bounced
    reason = "Wrong approach. Start over from main."
    first, _ = drain(repo, _details(head, reason=reason), {})
    assert first.branch != BRANCH
    _git(repo, "worktree", "remove", "--force", str(first.worktree))
    details = _details(head, reason=reason, branch=first.branch)
    second, _ = drain(repo, details, _row(details))
    assert second.branch == first.branch, "the fresh branch is continued, not cut again"
    assert not _contains(Path(second.worktree), head, "HEAD")
    assert "does NOT hold the earlier work" not in _brief(second)


def test_heads_are_read_newest_first_and_only_from_notes_that_name_a_commit():
    a, b, c, d = ("a" * 40, "b" * 40, "c" * 12, "d" * 40)
    assert warm.heads_in((
        f"gbfleet: branch cut from {'e' * 40} (`gb/w-1`) — the base, which carries none",
        f"gbfleet: committed {a} on `gb/w-1` by GRPH-A1",
        "gbfleet: build outcome: nothing — `gb/w-2` carries no commit beyond its base",
        f"gbfleet: build outcome: committed — the child committed its work onto `gb/w-3` "
        f"`{b[:12]}`; gbfleet: head is {b}",
        f"gbfleet: build outcome: stranded — the child exited on a dirty tree; its "
        f"uncommitted work is on `gb/w-4` `{c}` and is not proposed as a PR",
        f"gbfleet: branch moved to `gb/w-5` — refused; gbfleet: head is {d}",
        f"I merged {a} from `gb/w-9`",
    )) == (("gb/w-5", d), ("gb/w-4", c), ("gb/w-3", b), ("gb/w-1", a))
