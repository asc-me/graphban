"""GRPH-2260 — a refused build row does not keep a line drain from reviewing.

The box line drain had one ready item the server refused on reach (GRPH-2220) and one
green, unheld review row (GRPH-2258). The refused item still counted toward `need`, the
review branch only spawns at `need <= 0`, and every cycle exited `review-unsigned` with
nothing spawned.
"""
from __future__ import annotations

from pathlib import Path

from gbfleet.supervisor import Limits
from gbfleet.until import run
from tests.test_until import KEY, _capture_emit, _clients, _factory

_REACH = (
    "GRPH-7 is declared `reach=repo`, and reads like work on a deployed system:\n"
    "  · rotate the credential   [platform-command: a hosted secret]\n"
    "If this work really is confined to the worktree, pass `acknowledge_reach=true`"
)
_REVIEW = {"id": "GRPH-9", "status": "review", "claimed_by": "GRPH-A1",
           "review_claimed_by": "", "evidence": [{"kind": "test", "engine": "suite_green"}]}


def test_a_reach_refused_build_row_gives_its_seat_to_an_unheld_review_row(
    git_repo: Path, tmp_path: Path, scripts, state: Path, monkeypatch,
):
    """GRPH-2260. The only buildable row is refused for reach and GRPH-9 waits in review
    with nobody on it. The same poll mints a review-only seat and spawns a reviewer; it
    does not exit `review-unsigned` with nothing spawned.

    Sabotage: drop `flags.get("refused")` from the `need = 0` hand-over in `run`, so the
    refused row counts toward `need` again. No review seat is minted, nothing spawns,
    and the run exits `review-unsigned`.
    """
    workspace = tmp_path / "ws"
    events = _capture_emit(monkeypatch)
    mints: list[dict] = []
    planner, supervisor = _clients(
        workspace, clusters=1, cluster_items=[["GRPH-7"]],
        bound_seats=True, bound_refused=_REACH,
        review=[dict(_REVIEW)], minted_args=mints,
    )
    result = run(
        git_repo, _factory(scripts, "works_then_exits"),
        planner, supervisor, api_key=KEY, server="http://gb.invalid", adapter="fake",
        state=state, workspace=workspace, poll=0, sleep=lambda _: None, empty_ticks=1,
        limits=Limits(max_workers=1, max_children=1),
    )
    payload = result.as_json()
    assert any(name == "bound_seat_refused" for name, _ in events), events
    review_mints = [m for m in mints if m.get("review_only") is True]
    # The fake child exits without claiming, so a later poll may mint another reviewer;
    # what matters is that the first poll spawned one instead of exiting.
    assert review_mints, (mints, payload)
    assert result.spawned >= 1, payload
    # Nothing was minted for the refused build row.
    assert all(m.get("review_only") is True for m in mints), mints
