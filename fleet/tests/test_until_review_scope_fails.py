"""GRPH-3540: a multi-PRD drain counts failed reviewers per scope.

These tests drive `until.run` over a drain that names P1 and P2. They assert the
minted reviewer scope after a bounce, after three P1 failures, and the unsigned
rows named at exit. A bounce that lands between roster polls is included: the
roster never saw the holding, so `ever_claimed` and `review_items` are empty.
"""
from __future__ import annotations

from pathlib import Path

from gbfleet.supervisor import Limits
from gbfleet.until import REVIEWER_FAILS, run

from tests.test_supervisor import KEY, _factory
from tests.test_until import _capture_emit
from tests.test_until_drain_record import (
    P1, P2, Board, Ledger, _drain_clients, _scope,
)


def _row(item_id: str, prd: str) -> dict:
    return {"id": item_id, "status": "review", "claimed_by": "GRPH-B1",
            "review_claimed_by": "", "prd_id": prd}


def _scopes(mints: list[dict]) -> list[str | None]:
    return [m.get("scope") for m in mints if m.get("review_only") is True]


def _run(git_repo, tmp_path, scripts, state, *, review, item_details, item_rows,
         minted_args, on_mint=None, script="works_then_exits", events=None,
         limits=None, sleep=lambda _: None, empty_ticks=3):
    workspace = tmp_path / "ws"
    board = Board(Ledger([_scope(P1), _scope(P2)]), {})
    planner, supervisor = _drain_clients(
        workspace, board, review=review, minted_args=minted_args,
        item_details=item_details, item_rows=item_rows, on_mint=on_mint)
    return run(
        git_repo, _factory(scripts, script),
        planner, supervisor, api_key=KEY, server="http://gb.invalid", adapter="fake",
        state=state, workspace=workspace, poll=0, sleep=sleep, empty_ticks=empty_ticks,
        limits=limits or Limits(max_workers=1, max_children=20), drain="main",
    )


def _bounce(item_id: str, review: list, item_rows: list, item_details: dict) -> None:
    """The reviewer claimed and bounced between roster polls: the row leaves `review`."""
    review[:] = [r for r in review if r.get("id") != item_id]
    for row in item_rows:
        if row.get("id") == item_id:
            row["status"] = "next"
            row["bounce_reason"] = "needs another pass"
    item_details[item_id] = {
        "id": item_id, "status": "next", "prd_id": item_details.get(item_id, {}).get("prd_id"),
        "bounce_reason": "needs another pass",
        "evidence": [{"kind": "bounce", "adapter": "fleet.bounce"}],
    }


def test_a_bounce_in_p1_mints_the_next_reviewer_for_p2(
    git_repo: Path, tmp_path: Path, scripts, state: Path,
):
    """Acceptance: a P1 reviewer bounces its only item and exits; P2 is still unheld.
    The failure count does not rise, and the next reviewer is scoped to P2.

    Sabotage: force `reviewed=False` at the reap call, or mint the reviewer with no
    scope. The next seat is P1 again, or carries no scope.
    """
    review = [_row("A-1", P1), _row("B-1", P2)]
    item_rows = [dict(r) for r in review]
    item_details = {r["id"]: dict(r) for r in review}
    mints: list[dict] = []
    bounced = {"done": False}

    def on_mint(role: str) -> None:
        if bounced["done"] or not mints or mints[-1].get("review_only") is not True:
            return
        if mints[-1].get("scope") == P1:
            _bounce("A-1", review, item_rows, item_details)
            bounced["done"] = True

    result = _run(git_repo, tmp_path, scripts, state, review=review,
                  item_details=item_details, item_rows=item_rows,
                  minted_args=mints, on_mint=on_mint)
    scopes = _scopes(mints)
    assert scopes[0] == P1, (scopes, result.as_json())
    assert P2 in scopes, (scopes, result.as_json())
    assert scopes[1] == P2, (scopes, result.as_json())
    assert "A-1" not in (result.review or []), result.as_json()
    assert "B-1" in (result.review or []), result.as_json()


def test_a_bounce_between_roster_polls_is_not_a_p1_failure(
    git_repo: Path, tmp_path: Path, scripts, state: Path, monkeypatch,
):
    """A-1 is claimed and bounced between roster reads, so reap sees neither
    `ever_claimed` nor `review_items`. A-2 is still unheld in P1. That exit is a
    review, not a failure: the next seat stays on P1 and no retry backoff is logged.

    Sabotage: treat `ever_claimed` as the disposition, or force `reviewed=False`.
    The bounce counts as a failure and the drain backs off before the next P1 seat.
    """
    events = _capture_emit(monkeypatch)
    review = [_row("A-1", P1), _row("A-2", P1), _row("B-1", P2)]
    item_rows = [dict(r) for r in review]
    item_details = {r["id"]: dict(r) for r in review}
    mints: list[dict] = []
    bounced = {"done": False}

    def on_mint(role: str) -> None:
        if bounced["done"] or not mints or mints[-1].get("review_only") is not True:
            return
        if mints[-1].get("scope") == P1:
            _bounce("A-1", review, item_rows, item_details)
            bounced["done"] = True

    result = _run(git_repo, tmp_path, scripts, state, review=review,
                  item_details=item_details, item_rows=item_rows,
                  minted_args=mints, on_mint=on_mint)
    scopes = _scopes(mints)
    # The bounce is not a failure, so P1 still gets REVIEWER_FAILS empty reviewers
    # for A-2. Counting the bounce would exhaust P1 after REVIEWER_FAILS seats.
    assert scopes[0] == P1, (scopes, result.as_json())
    assert scopes.count(P1) == REVIEWER_FAILS + 1, (scopes, result.as_json())
    backoffs = [kw.get("detail") for name, kw in events if name == "review_retry_backoff"]
    assert backoffs, (backoffs, scopes)
    # First backoff is A-2's empty reviewer, after the bounce already took a seat.
    assert scopes[:2] == [P1, P1], (scopes, backoffs)


def test_three_p1_failures_still_mint_a_reviewer_for_p2(
    git_repo: Path, tmp_path: Path, scripts, state: Path,
):
    """Acceptance: three failed reviewers in P1 do not stop a reviewer for P2.
    After P2 also uses its attempts, the exit names both scopes' unsigned rows.

    Sabotage: count failures globally, or drop the per-scope mint. P2 never gets a
    seat, or the exit names only one row.
    """
    review = [_row("A-1", P1), _row("B-1", P2)]
    item_rows = [dict(r) for r in review]
    item_details = {r["id"]: dict(r) for r in review}
    mints: list[dict] = []
    result = _run(git_repo, tmp_path, scripts, state, review=review,
                  item_details=item_details, item_rows=item_rows, minted_args=mints)
    scopes = _scopes(mints)
    assert scopes[:REVIEWER_FAILS] == [P1] * REVIEWER_FAILS, (scopes, result.as_json())
    assert P2 in scopes, (scopes, result.as_json())
    assert scopes[REVIEWER_FAILS] == P2, (scopes, result.as_json())
    assert result.reason == "review-unsigned", result.as_json()
    assert set(result.review or []) >= {"A-1", "B-1"}, result.as_json()


def test_three_empty_p1_reviewers_end_p1_and_the_exit_names_its_rows(
    git_repo: Path, tmp_path: Path, scripts, state: Path,
):
    """Acceptance: three P1 reviewers that exit without reviewing still end reviewing
    for P1, and the exit names A-1. P2 is staffed on its own attempts.

    Sabotage: never increment the P1 count. A fourth P1 reviewer is minted.
    """
    review = [_row("A-1", P1), _row("B-1", P2)]
    item_rows = [dict(r) for r in review]
    item_details = {r["id"]: dict(r) for r in review}
    mints: list[dict] = []
    result = _run(git_repo, tmp_path, scripts, state, review=review,
                  item_details=item_details, item_rows=item_rows, minted_args=mints)
    scopes = _scopes(mints)
    assert scopes.count(P1) == REVIEWER_FAILS, (scopes, result.as_json())
    assert "A-1" in (result.review or []), result.as_json()
    assert result.reason == "review-unsigned", result.as_json()


def test_a_p2_row_does_not_wait_on_a_live_p1_reviewer(
    git_repo: Path, tmp_path: Path, scripts, state: Path, monkeypatch,
):
    """Acceptance: a row is not reported as waiting on a reviewer scoped to another PRD.

    Sabotage: make `can_take` always true. B-1 is named as waiting on the P1 pid.
    """
    events = _capture_emit(monkeypatch)
    review = [_row("A-1", P1), _row("B-1", P2)]
    item_rows = [dict(r) for r in review]
    item_details = {r["id"]: dict(r) for r in review}
    mints: list[dict] = []
    result = _run(git_repo, tmp_path, scripts, state, review=review,
                  item_details=item_details, item_rows=item_rows, minted_args=mints,
                  script="works_then_waits", empty_ticks=3)
    waits = [(kw.get("review"), kw.get("pid"))
             for name, kw in events if name == "review_waits_on_live_child"]
    p1_pids = {pid for item, pid in waits if item == "A-1"}
    assert p1_pids, (waits, result.as_json())
    assert _scopes(mints)[0] == P1, (_scopes(mints), result.as_json())
    # While those P1 reviewers were live, B-1 must not have been named as waiting on them.
    assert not any(item == "B-1" and pid in p1_pids for item, pid in waits), waits
