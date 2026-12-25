"""GRPH-2993: a drain a standing watcher starts has no total of children.

`--max-children` defaults to 8 items for a whole `until` run. A watcher-started drain
inherited it, so a long queue stopped at the eighth item and every seat stayed empty until the
last child exited. Each run here takes its limits from the argv the watcher really builds.
"""
from __future__ import annotations

import itertools
import time
from types import SimpleNamespace

import pytest

from gbfleet import observe, supervisor, until, watcher
from gbfleet.cli import build_parser, until_limits
from gbfleet.supervisor import Limits, up
from gbfleet.until import CapError, run
from gbfleet.until_delegate import STANDING_FRUITLESS_CHILDREN as FRUITLESS

from tests.test_supervisor import KEY, _factory, _seats, _server
from tests.test_until_drain_record import P1, Board, Ledger, _drain_clients, _scope

INSTALLED = ["--on", "prd-approved", "--repo", "/r", "--server", "http://s", "--adapter", "claude"]


def _limits(*extra: str) -> Limits:
    child = watcher.child_argv([*INSTALLED, *extra], "main")
    return until_limits(build_parser().parse_args(["until", *child]))


def _board(n: int) -> Board:
    return Board(Ledger([_scope(P1)]), {f"GRPH-{i}": {"prd_id": P1} for i in range(1, n + 1)})


def _drain(git_repo, tmp_path, state, board, factory, limits, **kw):
    events: list[tuple[str, dict]] = []
    planner, supervisor = _drain_clients(tmp_path / "ws", board, **kw)
    with observe.listening(lambda event, fields: events.append((event, dict(fields)))):
        result = run(
            git_repo, factory, planner, supervisor, api_key=KEY, server="http://gb.invalid",
            adapter="fake", state=state, workspace=tmp_path / "ws", poll=0,
            sleep=lambda _: time.sleep(0.01), empty_ticks=3, limits=limits, drain="main")
    return result, events


class _OwnItem:
    """Roster holdings no two children share. `_clients` gives every child the same list, and
    the total cap counts children of one item once, so a shared id would hide that cap."""

    def __init__(self):
        self.ids = itertools.count(1)

    def __iter__(self):
        yield {"id": f"HELD-{next(self.ids)}"}


def _first_child_waits(scripts, tmp_path, gate):
    """A launch factory whose first child runs until `gate` exists; the rest exit at once."""
    slow = tmp_path / "slow.py"
    slow.write_text(
        "import pathlib, time\n"
        "end = time.monotonic() + 20\n"
        f"while time.monotonic() < end and not pathlib.Path({str(gate)!r}).exists():\n"
        "    time.sleep(0.02)\n", encoding="utf-8")
    first = _factory({**scripts, "slow": slow}, "slow")
    rest = _factory(scripts, "works_then_exits")
    launched: list[int] = []

    def factory(*a, **kw):
        launched.append(1)
        return (first if len(launched) == 1 else rest)(*a, **kw)

    return factory


# ---- what the watcher passes -------------------------------------------------------------------

def test_the_watcher_starts_a_standing_drain_unless_its_argv_names_a_number():
    assert _limits().standing is True
    for given in (["--max-children", "3"], ["--max-children=3"], ["--max-ch", "3"]):
        got = _limits(*given)
        assert (got.standing, got.max_children) == (False, 3), given


def test_a_one_off_until_keeps_the_default_total():
    got = until_limits(build_parser().parse_args(
        ["until", "--server", "s", "--adapter", "claude", "--repo", "/r"]))
    assert (got.standing, got.max_children) == (False, 8)


def test_a_max_children_that_is_neither_is_refused(capsys):
    with pytest.raises(SystemExit):
        build_parser().parse_args(["until", "--max-children", "lots"])
    assert "neither a number nor `standing`" in capsys.readouterr().err


# ---- the run -----------------------------------------------------------------------------------

def test_the_ninth_item_is_delegated_while_an_earlier_child_still_runs(
    git_repo, tmp_path, scripts, state,
):
    """Sabotage: drop `--max-children standing` from `child_argv` and the run ends `cap` at 8."""
    gate = tmp_path / "gate"
    board = _board(11)
    # The first child cannot end before the gate opens, and only the ninth delegation opens it.
    board.on_delegate = lambda _a: gate.touch() if len(board.taken) == 9 else None
    result, events = _drain(
        git_repo, tmp_path, state, board, _first_child_waits(scripts, tmp_path, gate),
        _limits("--max-workers", "2"), agent_holdings=_OwnItem())
    assert gate.exists(), (result.reason, result.detail, board.taken)
    assert len(board.taken) == 11 and result.spawned == 11
    assert result.reason != "cap", result.detail
    assert "spawning_stopped" not in [e for e, _ in events]


def test_children_that_claim_nothing_end_a_standing_run_at_a_bounded_count(
    git_repo, tmp_path, scripts, state,
):
    """Sabotage: return from `_cap_standing` at once and all 30 items are spawned for."""
    board = _board(30)
    result, events = _drain(
        git_repo, tmp_path, state, board, _factory(scripts, "works_then_exits"),
        _limits("--max-workers", "2"))
    assert result.reason == "cap" and result.exit == 1
    assert FRUITLESS <= result.spawned <= FRUITLESS + 2
    assert "delivered nothing" in result.detail


def test_an_explicit_max_children_still_ends_a_watcher_started_run_at_that_number(
    git_repo, tmp_path, scripts, state,
):
    result, _ = _drain(
        git_repo, tmp_path, state, _board(9), _factory(scripts, "works_then_exits"),
        _limits("--max-workers", "2", "--max-children", "3"))
    assert result.reason == "cap" and result.spawned == 3
    assert "max_children 3" in result.detail


def test_a_cap_with_a_child_live_is_said_before_the_wait_and_closes_the_delegation(
    git_repo, tmp_path, scripts, state, monkeypatch,
):
    """Sabotage: emit after `_drain_live` and nothing was said when the wait begins."""
    gate = tmp_path / "gate"
    said: list[dict] = []
    at_wait: list[int] = []
    real = until._drain_live

    def drain_live(wave, children, *a, **kw):
        at_wait.append(len(said))
        assert any(c.running for c in children), "no child was live at the cap"
        gate.touch()
        return real(wave, children, *a, **kw)

    monkeypatch.setattr(until, "_drain_live", drain_live)
    board = _board(5)
    asked: list[dict] = []
    board.on_delegate = asked.append
    with observe.listening(
            lambda e, f: said.append(dict(f)) if e == "spawning_stopped" else None):
        result, _ = _drain(
            git_repo, tmp_path, state, board, _first_child_waits(scripts, tmp_path, gate),
            _limits("--max-workers", "2", "--max-children", "2"))
    assert result.reason == "cap" and at_wait == [1]
    assert said[0]["reason"] == "cap" and said[0]["live"] == 1
    assert "max_children 2" in said[0]["detail"]
    # The third item was delegated before the cap refused its child. Left open, that
    # delegation refuses the next run until it expires.
    assert [a["id"] for a in asked if a.get("withdraw")] == [board.taken[2]]


def test_up_says_its_cap_when_it_is_reached(git_repo, tmp_path, scripts, state):
    said: list[dict] = []
    with observe.listening(
            lambda e, f: said.append(dict(f)) if e == "spawning_stopped" else None):
        wave = up(git_repo, _seats(2), _factory(scripts, "works_then_exits"),
                  _server(tmp_path / "ws"), limits=Limits(max_workers=2, max_children=1),
                  state=state, workspace=tmp_path / "ws")
    assert len(wave.spawned) == 1 and wave.unused_seats == 1
    assert len(said) == 1 and "--max-children 1" in said[0]["detail"]


# ---- what counts as delivering nothing -----------------------------------------------------------

def _child(*held, running=False, claimed=None, back=(), attached=False):
    return SimpleNamespace(running=running, held_items=list(held), ever_held=list(held),
                           ever_claimed=bool(held) if claimed is None else claimed,
                           gave_back=list(back), attached=attached)


def _cap(children, item=None):
    until._cap_children(SimpleNamespace(spawned=children), Limits(standing=True), item=item)


def test_a_delivery_resets_the_row_and_a_running_child_is_not_counted():
    nothing = [_child() for _ in range(FRUITLESS - 1)]
    _cap([*nothing, _child("A"), *nothing])
    _cap([*nothing, _child(running=True)])
    with pytest.raises(CapError):
        _cap([*nothing, _child(running=True), _child()])


def test_finished_reviewers_delivered():
    """A reviewer holds no build item, and its review claim is gone once it signed off."""
    _cap([_child(claimed=True) for _ in range(FRUITLESS * 2)])


def test_children_that_die_holding_their_item_delivered_nothing():
    dead = [_child(f"I{i}", back=[f"I{i}"]) for i in range(FRUITLESS)]
    _cap(dead[1:])
    with pytest.raises(CapError, match="delivered nothing"):
        _cap(dead)
    # One that built A, handed it over and then died on B did deliver.
    _cap([*dead[1:], _child("A", "B", back=["B"])])


def test_one_item_that_takes_every_child_is_bounded_while_others_deliver():
    mixed = [c for i in range(FRUITLESS) for c in (_child("BAD", back=["BAD"]), _child(f"I{i}"))]
    _cap(mixed, item="NEW")
    with pytest.raises(CapError, match="BAD"):
        _cap(mixed, item="BAD")


def test_an_adopted_child_with_no_known_claim_is_not_counted():
    _cap([_child(attached=True) for _ in range(FRUITLESS)])


def test_the_roster_and_the_reap_record_what_the_guard_reads():
    child = _child()
    child.agent_id, child.branch = "A1", "gb/x-1"
    supervisor._remember_holdings([child], supervisor.Partition(reviewing={"A1": ["GRPH-7"]}))
    supervisor._remember_holdings([child], supervisor.Partition())  # signed off, claim gone
    assert child.review_items == [] and child.ever_claimed is True

    builder = _child("GRPH-1", "GRPH-2")
    builder.agent_id, builder.branch = "A2", "gb/x-2"
    holders = {"GRPH-1": "", "GRPH-2": "A2"}  # GRPH-1 went to review, GRPH-2 is still held

    class Client:
        allowed = frozenset({"release_item", "get_item_details"})

        def call(self, tool, **kw):
            return {"claimed_by": holders[kw["id"]]} if tool == "get_item_details" else {}

    supervisor._release_held_items(supervisor.Wave(), builder, Client())
    assert builder.gave_back == ["GRPH-2"]
