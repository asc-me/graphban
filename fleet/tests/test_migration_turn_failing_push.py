"""A renumber that keeps failing gives up the turn (GRPH-3573).

Sabotage: raise `MIGRATION_GIVE_UP_AFTER` to 99 and
``test_three_failed_pushes_give_up_the_turn`` fails — GRPH-2 is never renumbered.
"""
from __future__ import annotations

from gbfleet import migration_renumber, until_merge

from tests.test_migration_renumber import _git
from tests.test_review_migration_clash import (  # noqa: F401
    ITEMS, _Planner, _heads, _moved, _pass, _rows, clashing, forge)
from gbfleet.until_merge import MigrationTurns


def _fail_first(monkeypatch, fails: dict[str, int]):
    real = migration_renumber.renumber_for_merge
    calls: list[str] = []

    def fake(repo, base, sha, branch):
        calls.append(branch)
        if fails.get(branch, 0) > 0:
            fails[branch] -= 1
            return migration_renumber.Attempt("held", reason="migration renumber was not pushed: rejected")
        return real(repo, base, sha, branch)

    monkeypatch.setattr(migration_renumber, "renumber_for_merge", fake)
    return calls


def test_three_failed_pushes_give_up_the_turn(clashing, forge, monkeypatch):
    repo, _ = clashing
    forge.ci = {f"gb/w-{n}": "pending" for n in (1, 2, 3)}
    calls = _fail_first(monkeypatch, {"gb/w-1": 99})
    before, turns, rows = _heads(repo), MigrationTurns(), _rows()
    _pass(clashing, forge, rows, turns=turns)
    _pass(clashing, forge, rows, turns=turns)
    assert _moved(repo, before) == [] and "gb/w-2" not in calls
    _pass(clashing, forge, rows, turns=turns)  # the third failure gives the turn up
    assert calls.count("gb/w-1") == 3
    _pass(clashing, forge, rows, turns=turns)
    assert calls.count("gb/w-1") == 3          # not retried
    assert _moved(repo, before) == ["gb/w-2"]


def test_a_failure_that_then_succeeds_is_as_before(clashing, forge, monkeypatch):
    repo, _ = clashing
    forge.ci = {f"gb/w-{n}": "pending" for n in (1, 2, 3)}
    _fail_first(monkeypatch, {"gb/w-1": 1})
    before, turns, rows = _heads(repo), MigrationTurns(), _rows()
    _pass(clashing, forge, rows, turns=turns)
    assert _moved(repo, before) == []
    _pass(clashing, forge, rows, turns=turns)
    assert _moved(repo, before) == ["gb/w-1"]
    assert not turns.gave_up and not turns.failures


def test_giving_up_is_reported_once_and_a_new_main_head_retries(clashing, forge, monkeypatch):
    repo, versions = clashing
    forge.ci = {f"gb/w-{n}": "pending" for n in (1, 2, 3)}
    calls = _fail_first(monkeypatch, {"gb/w-1": 99, "gb/w-2": 99, "gb/w-3": 99})
    events: list[str] = []
    monkeypatch.setattr(until_merge.observe, "emit",
                        lambda name, **kw: events.append(name))
    turns, rows = MigrationTurns(), _rows()
    for _ in range(12):
        _pass(clashing, forge, rows, turns=turns)
    assert events.count("review_migration_gave_up") == 3
    assert turns.poll == []                      # nothing to wait on: the drain can stall
    n = len(calls)
    _git(repo, "checkout", "-q", "main")
    (versions / "0003_next.py").write_text(
        'revision = "0003"\ndown_revision = "0002"\n\ndef upgrade():\n    pass\n\ndef downgrade():\n    pass\n')
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", "next")
    _git(repo, "push", "-q", "origin", "main")
    _pass(clashing, forge, rows, turns=turns)
    assert len(calls) > n
