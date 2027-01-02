"""A renumber that keeps failing gives up the turn (GRPH-3573).

Sabotage: raise `MIGRATION_GIVE_UP_AFTER` to 99 and
``test_three_failed_pushes_give_up_the_turn`` fails — GRPH-2 is never renumbered.
Put the holder check back above `gave_up` and the same test fails — GRPH-1 is held
behind GRPH-2 on the fourth pass. Drop the `gave_up` filter before `_ci_attested`
in `until.py` and ``test_a_drain_with_only_the_failing_renumber_stalls`` bounces
GRPH-1 instead of exiting `review-unsigned`.
"""
from __future__ import annotations

from gbfleet import migration_renumber, propose as propose_mod, until, until_merge

from tests.test_migration_renumber import _commit, _git, _push
from tests.test_review_migration_clash import (  # noqa: F401
    ITEMS, OTHER_FAILURES, _Planner, _heads, _moved, _pass, _rows, clashing, forge)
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
    # The holder check used to run first, so GRPH-1 went back into the queue
    # behind GRPH-2 on this pass.
    assert "GRPH-1" not in {r["id"] for r in turns.held}
    assert not any(w.startswith("GRPH-1:") and "has it" in w for w in turns.waits)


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


def _run_drain(repo, tmp_path, scripts, state, monkeypatch, items, sleep=None):
    from gbfleet.supervisor import WaveBase
    from tests.test_supervisor import KEY, _factory
    from tests.test_until import _clients

    monkeypatch.setattr(until, "resolve_wave_base", lambda repo, client=None, *, base_branch="":
                        WaveBase(ref="origin/main", source="head", note="test base"))
    monkeypatch.setattr(propose_mod, "find", lambda: None)
    rows = [{**r, "line_id": "GRPH-L1", "claimed_by": "GRPH-A1", "review_claimed_by": ""}
            for r in _rows(*items)]
    workspace = tmp_path / "ws"
    ledger: list[str] = []
    planner, supervisor = _clients(
        workspace, review=rows, calls=ledger,
        item_details={r["id"]: r for r in rows})
    polls = 0

    def _sleep(_seconds: float) -> None:
        nonlocal polls
        polls += 1
        if polls > 12:
            raise AssertionError("drain kept polling after CI settled")
        if sleep:
            sleep()

    result = until.run(
        repo, _factory(scripts, "works_then_exits"), planner, supervisor, api_key=KEY,
        server="http://gb.invalid", adapter="fake", state=state, workspace=workspace,
        poll=0, sleep=_sleep, empty_ticks=1,
        limits=until.Limits(max_workers=1, max_children=1))
    return result, ledger


def test_a_drain_with_only_the_failing_renumber_stalls(
        clashing, forge, tmp_path, scripts, state, monkeypatch):
    """Three failed pushes leave the red clash in review and the drain exits unsigned."""
    repo, _ = clashing
    forge.repo = repo
    forge.ci = {"gb/w-1": "red"}  # job log is the default CLASH_LOG
    pushes = _fail_first(monkeypatch, {"gb/w-1": 99})
    events: list[str] = []
    monkeypatch.setattr(until_merge.observe, "emit",
                        lambda name, **kw: events.append(name))
    result, ledger = _run_drain(
        repo, tmp_path, scripts, state, monkeypatch, ["GRPH-1"])

    assert pushes.count("gb/w-1") == 3
    assert events.count("review_migration_gave_up") == 1
    assert "bounce" not in ledger
    assert result.reason == "review-unsigned", result.as_json()
    assert result.review == ["GRPH-1"]
    assert any("migration renumber failed 3 times" in w for w in result.waits)


def test_drain_waits_for_ci_on_a_new_head_after_giving_up(
        clashing, forge, tmp_path, scripts, state, monkeypatch):
    repo, versions = clashing
    forge.repo = repo
    forge.ci = {"gb/w-1": "red", "gb/w-2": "pending"}
    pushes = _fail_first(monkeypatch, {"gb/w-1": 99})
    events = []
    monkeypatch.setattr(until_merge.observe, "emit",
                        lambda name, **kw: events.append((name, kw.get("item"), kw.get("commit"))))

    def advance_ci():
        if pushes.count("gb/w-1") < 3:
            return
        if forge.ci["gb/w-2"] == "pending":
            _git(repo, "checkout", "-q", "gb/w-1")
            _git(repo, "rm", "-r", str(versions))
            _commit(repo, "remove migrations")
            _push(repo, "gb/w-1")
            forge.ci.update({"gb/w-1": "pending", "gb/w-2": "red"})
            forge.logs["gb/w-2"] = OTHER_FAILURES[0]
        else:
            forge.ci["gb/w-1"] = "red"
            forge.logs["gb/w-1"] = OTHER_FAILURES[0]

    result, _ = _run_drain(
        repo, tmp_path, scripts, state, monkeypatch, ITEMS[:2], advance_ci)
    head = _heads(repo)["gb/w-1"]
    assert ("review_waits_on_ci", "GRPH-1", head) in events
    assert ("review_ci_red_bounced", "GRPH-1", head) in events
    assert result.reason == "idle", result.as_json()
