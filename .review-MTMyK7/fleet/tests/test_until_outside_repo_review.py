"""GRPH-2589 — an outside-repo ready item does not keep a drain from reviewing.

GBC-566's only touchpoint lives in another repo, so every cycle logs `outside_repo`
and does not delegate it. The cluster stayed free, `_wanted_workers` counted it, and
`need` stayed 1. The review branch spawns only at `need <= 0`, so GBC-565 sat in
review while the drain exited `review-unsigned` with nothing spawned.

Sabotage: drop `flags.get("outside_repo")` from the `need = 0` hand-over in `run`,
so the outside-repo cluster counts toward `need` again. No review seat is minted
and the run exits `review-unsigned`.
"""
from __future__ import annotations

from pathlib import Path

from gbfleet import until_delegate
from gbfleet.supervisor import Limits
from gbfleet.until import run
from tests.test_until import KEY, _capture_emit, _clients, _factory, _repo_with_remote

_OUTSIDE = ["src/pages/privacy.astro"]
_REVIEW = {"id": "GBC-565", "status": "review", "claimed_by": "GRPH-A1",
           "review_claimed_by": "", "evidence": [{"kind": "test", "engine": "suite_green"}]}


def test_an_outside_repo_ready_item_gives_its_seat_to_an_unheld_review_row(
    tmp_path: Path, scripts, state: Path, monkeypatch,
):
    """GRPH-2589. The only ready build row belongs to another repo, and GBC-565 waits
    in review with nobody on it. Nothing is live. The same poll mints a review-only
    seat and spawns a reviewer; it does not exit `review-unsigned` with nothing spawned.

    The outside-repo item is still never delegated, and the `outside_repo` event still
    names it and its missing touchpoints.
    """
    repo = _repo_with_remote(tmp_path)
    workspace = tmp_path / "ws"
    monkeypatch.setattr(until_delegate, "_outside", {})
    monkeypatch.setattr(until_delegate, "_no_file", {})
    events = _capture_emit(monkeypatch)
    delegations: list[dict] = []
    mints: list[dict] = []
    planner, supervisor = _clients(
        workspace, clusters=1, cluster_items=[["GBC-566"]],
        item_details={"GBC-566": {
            "id": "GBC-566", "status": "next", "touchpoints": list(_OUTSIDE),
            "brief": {"lane": {"value": "frontend"}, "tier": {"value": "cheap"},
                      "blocked_by": [], "text": "privacy page in the site repo"},
        }},
        review=[dict(_REVIEW)],
        delegations=delegations, minted_args=mints,
    )
    result = run(
        repo, _factory(scripts, "works_then_exits"),
        planner, supervisor, api_key=KEY, server="http://gb.invalid", adapter="fake",
        state=state, workspace=workspace, poll=0, sleep=lambda _: None, empty_ticks=1,
        limits=Limits(max_workers=1, max_children=1),
        base_branch="main",
    )
    payload = result.as_json()
    outside = [kw for name, kw in events if name == "outside_repo"]
    assert len(outside) == 1, events
    assert outside[0]["item"] == "GBC-566"
    assert "not delegated" in outside[0]["detail"]
    for path in _OUTSIDE:
        assert path in outside[0]["detail"]
    assert delegations == [], delegations
    review_mints = [m for m in mints if m.get("review_only") is True]
    assert review_mints, (mints, payload)
    assert result.spawned >= 1, payload
    assert all(m.get("review_only") is True for m in mints), mints
