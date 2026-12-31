"""GRPH-3540: a multi-PRD drain counts failed reviewers per scope.

These tests drive `until.run` over a drain that names P1 and P2. They assert the
minted reviewer scope after a bounce, after three P1 failures, and the unsigned
rows named at exit. A bounce that lands between roster polls is included: the
roster never saw the holding, so `ever_claimed` and `review_items` are empty.
"""
from __future__ import annotations

import json
from pathlib import Path

import httpx
import pytest

from gbfleet.client import ALLOWED_TOOLS, Graphban
from gbfleet.supervisor import Limits
from gbfleet.until import PLANNER_TOOLS, REVIEWER_FAILS, run
from gbfleet.until_review import (
    ReviewerRun, _count_reviewer_exit, _note_review_holds, _reviewer_reviewed,
    _start_reviewer_run,
)

from tests.test_supervisor import KEY, _factory
from tests.test_until import _capture_emit, _mcp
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
         limits=None, sleep=lambda _: None, empty_ticks=3, factory=None, roster=None):
    workspace = tmp_path / "ws"
    board = Board(Ledger([_scope(P1), _scope(P2)]), {})
    planner, supervisor = _drain_clients(
        workspace, board, review=review, minted_args=minted_args,
        item_details=item_details, item_rows=item_rows, on_mint=on_mint)
    if roster is not None:
        planner = _with_roster(planner, PLANNER_TOOLS, roster)
        supervisor = _with_roster(supervisor, ALLOWED_TOOLS, roster)
    return run(
        git_repo, factory or _factory(scripts, script),
        planner, supervisor, api_key=KEY, server="http://gb.invalid", adapter="fake",
        state=state, workspace=workspace, poll=0, sleep=sleep, empty_ticks=empty_ticks,
        limits=limits or Limits(max_workers=1, max_children=20), drain="main",
    )


def _with_roster(client: Graphban, allowed, rewrite) -> Graphban:
    """`client`, with every `fleet_status` answer passed through `rewrite(payload)`."""
    inner = client.transport.handler

    def handler(request: httpx.Request) -> httpx.Response:
        response = inner(request)
        try:
            body = json.loads(request.content)
        except ValueError:
            return response
        if (isinstance(body, dict) and body.get("method") == "tools/call"
                and body["params"]["name"] == "fleet_status"):
            payload = response.json()["result"]["structuredContent"]
            rewrite(payload)
            return _mcp(payload, body["id"])
        return response

    return Graphban("http://gb.invalid", KEY, allowed=allowed,
                    transport=httpx.MockTransport(handler))


def _bounce(item_id: str, review: list, item_rows: list, item_details: dict,
            reason: str = "needs another pass") -> None:
    """The row leaves `review` on a bounce, as the server leaves it: `next`, the reason
    kept, and nothing on the item naming who bounced it."""
    review[:] = [r for r in review if r.get("id") != item_id]
    for row in item_rows:
        if row.get("id") == item_id:
            row["status"] = "next"
            row["bounce_reason"] = reason
    item_details[item_id] = {
        "id": item_id, "status": "next", "prd_id": item_details.get(item_id, {}).get("prd_id"),
        "bounce_reason": reason,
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


# ---- a review is credited to the reviewer that made it ----------------------------------------

@pytest.mark.parametrize("outcome", ["sign_off", "bounce"])
def test_an_empty_reviewer_is_not_credited_with_an_overlapping_reviewers_review(
    git_repo: Path, tmp_path: Path, scripts, state: Path, monkeypatch, outcome: str,
):
    """P1 has A-1, A-2 and A-3. GRPH-R1 claims A-1 and stays on it, so a second P1
    reviewer is started for the unheld rows while R1 still runs. R1 signs A-1 off (or
    bounces it) and takes A-3; every later P1 reviewer exits having reviewed nothing, and
    A-2 stays unheld. Each of those exits is a P1 failure: after REVIEWER_FAILS of them
    P1 stops getting reviewers and P2 gets the next one. R1 is then let go, and ITS exit
    is the review: P1's count returns to 0 and P1 gets reviewers again.

    Sabotage, sign_off: credit a reviewer with any name an item carries, as 39f32e2d
    did. Sabotage, bounce: offer a new reviewer the rows another reviewer holds. Either
    way the second reviewer's empty exit is not counted and P1 gets one reviewer more.
    Sabotage, bounce: stop recording who holds which claim. R1's bounce is then nobody's
    and P1 gets no reviewer after R1 exits.
    """
    events = _capture_emit(monkeypatch)
    review = [_row("A-1", P1), _row("A-2", P1), _row("A-3", P1), _row("B-1", P2)]
    item_rows = [dict(r) for r in review]
    item_details = {r["id"]: dict(r) for r in review}
    mints: list[dict] = []
    launched: list[Path] = []
    release = Path(scripts["works_until_released"]).parent / "release"
    stays = _factory(scripts, "works_until_released")
    exits = _factory(scripts, "works_then_exits")

    def factory(seat, tree, instruction_file, debug_file=None):
        launched.append(Path(tree.path).resolve())
        return (stays if len(launched) == 1 else exits)(
            seat, tree, instruction_file, debug_file)

    def roster(payload: dict) -> None:
        # R1 is the first child started. It holds A-1's review claim until A-1 is signed
        # off, and A-3's from then on. Nobody else ever holds anything.
        holding = "A-1" if any(r["id"] == "A-1" for r in review) else "A-3"
        for agent in payload.get("agents") or []:
            first = bool(launched) and Path(agent["worktree"]).resolve() == launched[0]
            agent["id"] = "GRPH-R1" if first else f"GRPH-E-{Path(agent['worktree']).name}"
            agent["holdings"] = [{"id": holding, "hold": "review"}] if first else []
            if first:
                next(r for r in review if r["id"] == holding)["review_claimed_by"] = "GRPH-R1"

    def on_mint(role: str) -> None:
        scopes = _scopes(mints)
        if scopes == [P1, P1]:
            # The second P1 reviewer is being seated: R1 decides A-1 now.
            if outcome == "bounce":
                _bounce("A-1", review, item_rows, item_details)
                return
            review[:] = [r for r in review if r["id"] != "A-1"]
            item_rows[0]["status"] = "done"
            item_details["A-1"] = {"id": "A-1", "status": "done", "prd_id": P1,
                                   "reviewed_by": "GRPH-R1"}
        if P2 in scopes:
            release.write_text("", encoding="utf-8")   # P1 is decided: R1 may go

    try:
        result = _run(git_repo, tmp_path, scripts, state, review=review,
                      item_details=item_details, item_rows=item_rows, minted_args=mints,
                      on_mint=on_mint, factory=factory, roster=roster)
    finally:
        release.write_text("", encoding="utf-8")
    scopes = _scopes(mints)
    # R1, then REVIEWER_FAILS empty reviewers, and only then P2.
    assert scopes[:REVIEWER_FAILS + 2] == [P1] * (REVIEWER_FAILS + 1) + [P2], (
        scopes, result.as_json())
    backoffs = [str(kw.get("detail")) for name, kw in events if name == "review_retry_backoff"]
    assert backoffs[0].startswith("1 reviewer(s) exited holding nothing"), backoffs
    assert backoffs[1].startswith("2 reviewer(s) exited holding nothing"), backoffs
    # R1's own exit is credited with its review, so P1 was staffed again after it.
    assert scopes.count(P1) > REVIEWER_FAILS + 1, (scopes, result.as_json())
    assert result.reason == "review-unsigned", result.as_json()
    assert "A-2" in (result.review or []), result.as_json()
    assert "A-1" not in (result.review or []), result.as_json()


def test_a_supervisor_ci_bounce_between_polls_is_not_the_reviewers_review(
    git_repo: Path, tmp_path: Path, scripts, state: Path,
):
    """A-1 leaves review between polls on gbfleet's own red-CI return, while the P1
    reviewer exits having reviewed nothing and A-2 is still unheld. A program bounced
    it, not the reviewer: that exit is a P1 failure like the ones after it.

    Sabotage: drop the program check from `_reviewer_bounce`. The CI return is credited
    to the reviewer and P1 gets REVIEWER_FAILS + 1 reviewers.
    """
    review = [_row("A-1", P1), _row("A-2", P1), _row("B-1", P2)]
    item_rows = [dict(r) for r in review]
    item_details = {r["id"]: dict(r) for r in review}
    mints: list[dict] = []
    bounced = {"done": False}

    def on_mint(role: str) -> None:
        if not bounced["done"] and _scopes(mints) == [P1]:
            _bounce("A-1", review, item_rows, item_details, reason=(
                "gbfleet CI red: suite_green failed at 0123456789ab, the head reviewers "
                "held for CI"))
            bounced["done"] = True

    result = _run(git_repo, tmp_path, scripts, state, review=review,
                  item_details=item_details, item_rows=item_rows,
                  minted_args=mints, on_mint=on_mint)
    scopes = _scopes(mints)
    assert bounced["done"]
    assert scopes[:REVIEWER_FAILS + 1] == [P1] * REVIEWER_FAILS + [P2], (scopes, result.as_json())
    assert scopes.count(P1) == REVIEWER_FAILS, (scopes, result.as_json())


class _Items:
    """A planner whose `get_item_details` answers from a dict; a missing id is unread."""

    def __init__(self, items: dict):
        self.items = items
        self.read: list[str] = []

    def call(self, tool: str, **args):
        assert tool == "get_item_details", tool
        self.read.append(args["id"])
        return self.items.get(args["id"]) or {}


class _Kid:
    def __init__(self, agent_id: str, review_items=()):
        self.agent_id = agent_id
        self.review_items = list(review_items)
        self.process = None


def _receipt(agent: str) -> dict:
    return {"kind": "attestation", "adapter": "fleet.sign_off", "predicates": [{
        "name": "independent_review", "passed": True,
        "detail": f"signed off by {agent} (tier s, vendor v, model m), independent of GRPH-B1",
    }]}


def test_the_reported_case_a1_signs_a1_off_and_a2_exits_empty():
    """The bounce's reproduction, through the caller's own bookkeeping: A-1 and A-2 in P1,
    GRPH-A1 holds A-1 when GRPH-A2 is started, A1 signs A-1 off, A2 exits empty with A-2
    still in review. A2 did not review; A1 did. The P1 count goes from 2 to 3, not to 0.
    """
    a1, a2 = _Kid("GRPH-A1"), _Kid("GRPH-A2")
    rows = [_row("A-1", P1), _row("A-2", P1)]
    runs: dict[int, ReviewerRun] = {}
    _start_reviewer_run(runs, a1, P1, rows, [a1])
    rows[0]["review_claimed_by"] = "GRPH-A1"
    a1.review_items = ["A-1"]
    _note_review_holds(runs, [a1], rows)
    _start_reviewer_run(runs, a2, P1, [rows[1]], [a1, a2])   # A-1 is held: not offered
    _note_review_holds(runs, [a1, a2], rows)
    planner = _Items({"A-1": {"id": "A-1", "status": "done", "reviewed_by": "GRPH-A1",
                              "evidence": [_receipt("GRPH-A1")]}})
    still = {"A-2": rows[1]}
    assert _reviewer_reviewed(planner, runs[id(a2)], "GRPH-A2", still) is False
    assert _reviewer_reviewed(planner, runs[id(a1)], "GRPH-A1", still) is True
    fails = {P1: 2}
    _count_reviewer_exit(fails, P1, reviewed=False, scope_unheld=True, held=False)
    assert fails == {P1: 3}


def test_a_sign_off_names_its_reviewer_even_when_both_were_offered_the_row():
    """Both reviewers were offered A-1 and nobody was seen holding it. `reviewed_by` and
    the sign-off receipt name GRPH-A1, so it is A1's and not A2's, whoever exits first."""
    run = ReviewerRun(scope=P1, offered={"A-1": "", "A-2": ""}, alone=False)
    planner = _Items({"A-1": {"id": "A-1", "status": "done", "reviewed_by": "GRPH-A1"}})
    still = {"A-2": _row("A-2", P1)}
    assert _reviewer_reviewed(planner, run, "GRPH-A2", still) is False
    assert _reviewer_reviewed(planner, run, "GRPH-A1", still) is True
    # The receipt still names A1 after the item is returned from `done` (a merge that did
    # not land clears `reviewed_by`); and that return is not A2's bounce.
    planner = _Items({"A-1": {"id": "A-1", "status": "next", "evidence": [_receipt("GRPH-A1")],
                              "bounce_reason": "merge did not land"}})
    assert _reviewer_reviewed(planner, run, "GRPH-A1", still) is True
    assert _reviewer_reviewed(planner, run, "GRPH-A2", still) is None
    alone = ReviewerRun(scope=P1, offered={"A-1": "", "A-2": ""})
    assert _reviewer_reviewed(planner, alone, "GRPH-A2", still) is None


def test_a_bounce_names_nobody_so_it_is_credited_from_who_held_the_row():
    bounced = {"A-1": {"id": "A-1", "status": "next", "bounce_reason": "tests missing"}}
    still = {"A-2": _row("A-2", P1)}
    # Seen holding it, and nobody else was: this reviewer's bounce.
    mine = ReviewerRun(scope=P1, offered={"A-2": ""}, held={"A-1": ""}, alone=False)
    assert _reviewer_reviewed(_Items(bounced), mine, "GRPH-A1", still) is True
    # Seen held by somebody else only: theirs, and this reviewer did not review.
    theirs = ReviewerRun(scope=P1, offered={"A-1": "", "A-2": ""}, others={"A-1"})
    assert _reviewer_reviewed(_Items(bounced), theirs, "GRPH-A2", still) is False
    # Nobody was seen with it (claimed and bounced between polls), and no other reviewer
    # that could take it ran: by elimination, this reviewer's.
    alone = ReviewerRun(scope=P1, offered={"A-1": "", "A-2": ""})
    assert _reviewer_reviewed(_Items(bounced), alone, "GRPH-A2", still) is True
    # The same with another P1 reviewer running: not known whose, so nothing is concluded
    # and the count is left where it was.
    overlapped = ReviewerRun(scope=P1, offered={"A-1": "", "A-2": ""}, alone=False)
    assert _reviewer_reviewed(_Items(bounced), overlapped, "GRPH-A2", still) is None
    fails = {P1: 2}
    _count_reviewer_exit(fails, P1, reviewed=None, scope_unheld=True, held=False)
    assert fails == {P1: 2}
    # Both were seen holding it, one after the other: not known either.
    both = ReviewerRun(scope=P1, held={"A-1": ""}, others={"A-1"})
    assert _reviewer_reviewed(_Items(bounced), both, "GRPH-A2", still) is None


def test_what_is_not_this_reviewers_review():
    still = {"A-2": _row("A-2", P1)}
    alone = ReviewerRun(scope=P1, offered={"A-1": "tests missing", "A-2": ""})
    # The bounce reason the row already carried when the reviewer started: an earlier
    # review's bounce, on an item that left review some other way.
    old = _Items({"A-1": {"id": "A-1", "status": "in_progress",
                          "bounce_reason": "tests missing"}})
    assert _reviewer_reviewed(old, alone, "GRPH-A2", still) is False
    # A delivery bounce, as the attempt records it, whatever its wording.
    fresh = ReviewerRun(scope=P1, offered={"A-1": "", "A-2": ""})
    delivery = _Items({"A-1": {
        "id": "A-1", "status": "next", "bounce_reason": "conflicts with the base",
        "brief": {"attempts": [{"outcome": "bounced", "failure_class": "delivery",
                                "bounce_reason": "conflicts with the base"}]}}})
    assert _reviewer_reviewed(delivery, fresh, "GRPH-A2", still) is False
    work = _Items({"A-1": {
        "id": "A-1", "status": "next", "bounce_reason": "tests missing",
        "brief": {"attempts": [{"outcome": "bounced", "failure_class": "work",
                                "bounce_reason": "tests missing"}]}}})
    assert _reviewer_reviewed(work, fresh, "GRPH-A2", still) is True
    # A row that is still in review and names nobody is not a disposition, held or not,
    # and is not read again: the row just listed is the reading.
    holding = ReviewerRun(scope=P1, offered={"A-2": ""}, held={"A-2": ""})
    unread = _Items({})
    assert _reviewer_reviewed(unread, holding, "GRPH-A2", still) is False
    assert unread.read == []
    # An item that left review and could not be read says nothing either way.
    assert _reviewer_reviewed(unread, fresh, "GRPH-A2", still) is None
    # A reviewer that never registered has no name for an item to carry.
    signed = _Items({"A-1": {"id": "A-1", "status": "done", "reviewed_by": "GRPH-A1"}})
    assert _reviewer_reviewed(signed, fresh, "", still) is False


def test_a_pass_names_its_reviewer_while_the_row_stays_in_review():
    """`release_item` on a review claim leaves the row in review and writes
    `NOT YET (<agent>): <reason>`. That reviewer passed the item; nobody else did."""
    row = {**_row("A-1", P1), "evidence": [
        {"kind": "note", "detail": "NOT YET (GRPH-A1): the branch is not on the remote"}]}
    run = ReviewerRun(scope=P1, offered={"A-1": ""}, alone=False)
    planner = _Items({})
    assert _reviewer_reviewed(planner, run, "GRPH-A1", {"A-1": row}) is True
    assert _reviewer_reviewed(planner, run, "GRPH-A12", {"A-1": row}) is False
    assert _reviewer_reviewed(planner, run, "GRPH-A2", {"A-1": row}) is False


def test_a_prior_ci_pass_does_not_credit_an_empty_reviewer():
    """A CI hold lifts with its old NOT YET notes still on the row. Even if the
    roster reports the same id, only a new pass counts for this run."""
    reviewer = _Kid("GRPH-A1")
    row = {**_row("A-1", P1), "evidence": [
        {"kind": "note", "detail": "NOT YET (GRPH-A1): waiting for CI"}]}
    run = _start_reviewer_run({}, reviewer, P1, [row], [reviewer])
    planner = _Items({})
    assert _reviewer_reviewed(planner, run, reviewer.agent_id, {"A-1": row}) is False
    row["evidence"].append({"kind": "note", "detail": "NOT YET (GRPH-A1): waiting for CI"})
    assert _reviewer_reviewed(planner, run, reviewer.agent_id, {"A-1": row}) is True


def test_overlap_is_marked_on_both_reviewers_of_one_scope_only():
    a1, a2, b1 = _Kid("GRPH-A1"), _Kid("GRPH-A2"), _Kid("GRPH-B1")
    runs: dict[int, ReviewerRun] = {}
    _start_reviewer_run(runs, a1, P1, [], [a1])
    _start_reviewer_run(runs, b1, P2, [], [a1, b1])
    assert runs[id(a1)].alone and runs[id(b1)].alone
    _start_reviewer_run(runs, a2, P1, [], [a1, b1, a2])
    assert not runs[id(a1)].alone and not runs[id(a2)].alone and runs[id(b1)].alone
    # Holds: each reviewer's own claims are its `held`, everybody else's its `others`.
    rows = [{**_row("A-1", P1), "review_claimed_by": "GRPH-A1", "bounce_reason": "was"},
            {**_row("A-2", P1), "review_claimed_by": "GRPH-X9"}]
    a2.review_items = ["A-3"]
    _note_review_holds(runs, [a1, a2, b1], rows)
    assert runs[id(a1)].held == {"A-1": "was"}
    assert runs[id(a1)].others == {"A-2", "A-3"}
    assert runs[id(a2)].held == {"A-3": None}
    assert runs[id(a2)].others == {"A-1", "A-2"}
