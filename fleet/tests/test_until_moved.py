"""GRPH-3546 — `moved` is not a refusal: the next pass offers the item again.

A planner bounced an item between the drain's listing and its `delegate` call. The client
raised `Moved` (nothing sent), the drain read it as a server refusal, and no later pass
offered the item while it sat `next` and free.

Sabotage: drop the `except Moved` branch in `_delegate_next`. The first test fails with one
`delegate` call, a refused item and a "delegation refused" note.
"""
from __future__ import annotations

from pathlib import Path

from gbfleet import until_delegate
from gbfleet.client import Moved, ToolFailed
from gbfleet.supervisor import Limits
from gbfleet.until import run
from tests.test_until import KEY, _capture_emit, _clients, _factory, _repo_with_remote

ITEM = "GRPH-3517"


def _moved() -> Moved:
    return Moved("delegate", code="moved", message=f"{ITEM} changed on the server")


def _run(tmp_path: Path, scripts, state: Path, monkeypatch, *, fail):
    """A drain over one ready item. `fail(n)` is raised by the n-th `delegate`, if any."""
    repo = _repo_with_remote(tmp_path)
    (repo / "README.md").exists() or (repo / "README.md").write_text("x\n")
    workspace = tmp_path / "ws"
    monkeypatch.setattr(until_delegate, "_outside", {})
    monkeypatch.setattr(until_delegate, "_no_file", {})
    events = _capture_emit(monkeypatch)
    delegations: list[dict] = []
    planner, supervisor = _clients(
        workspace, clusters=1, cluster_items=[[ITEM]],
        item_details={ITEM: {
            "id": ITEM, "status": "next", "touchpoints": ["README.md"],
            "brief": {"lane": {"value": "backend"}, "tier": {"value": "cheap"},
                      "blocked_by": [], "text": "a ready build"},
        }},
        delegations=delegations,
    )
    log: list[tuple[str, dict]] = []
    real = planner.call

    def call(tool, **kw):
        log.append((tool, kw))
        if tool == "delegate":
            exc = fail(sum(1 for t, _ in log if t == "delegate"))
            if exc is not None:
                raise exc
        return real(tool, **kw)

    monkeypatch.setattr(planner, "call", call)
    result = run(
        repo, _factory(scripts, "works_then_exits"),
        planner, supervisor, api_key=KEY, server="http://gb.invalid", adapter="fake",
        state=state, workspace=workspace, poll=0, sleep=lambda _: None, empty_ticks=1,
        limits=Limits(max_workers=1, max_children=1),
        base_branch="main",
    )
    return result, events, log, delegations


def _notes(log) -> list[str]:
    return [str(row.get("detail") or "")
            for tool, kw in log if tool == "update_item"
            for row in kw.get("evidence") or []]


def test_an_item_that_moved_is_delegated_by_a_later_pass(
    tmp_path: Path, scripts, state: Path, monkeypatch,
):
    """It moves on several passes, more than `empty_ticks`, then holds still. The drain
    neither exits nor remembers a refusal, and asks once per pass."""
    result, events, log, delegations = _run(
        tmp_path, scripts, state, monkeypatch,
        fail=lambda n: _moved() if n <= 4 else None)

    assert [d.get("id") for d in delegations][:1] == [ITEM], (delegations, result.as_json())
    assert result.spawned >= 1, result.as_json()
    names = [name for name, _ in events]
    assert names.count("delegate_moved") == 4, names
    assert "bound_seat_refused" not in names, names
    assert not any("delegation refused" in note for note in _notes(log)), _notes(log)
    assert not result.as_json().get("refused"), result.as_json()
    # One `delegate` per listing of the clusters: never twice in one pass.
    asked = [t for t, _ in log if t in ("delegate", "collision_clusters")]
    assert asked.count("delegate") == 5, asked
    assert all(not (a == b == "delegate") for a, b in zip(asked, asked[1:])), asked


def test_a_server_refusal_is_still_not_offered_again(
    tmp_path: Path, scripts, state: Path, monkeypatch,
):
    result, events, log, delegations = _run(
        tmp_path, scripts, state, monkeypatch,
        fail=lambda n: ToolFailed("delegate", code="refused", message="reaches a live system"))

    assert delegations == [], delegations
    assert [t for t, _ in log].count("delegate") == 1, result.as_json()
    assert [name for name, _ in events].count("bound_seat_refused") == 1, events
    assert any("delegation refused" in note for note in _notes(log)), _notes(log)


class _MovedWrites:
    """A held item whose next `update_item` was decided from an outdated listing."""

    def __init__(self) -> None:
        self.moves = 1

    def call(self, tool, **kw):
        if tool == "get_item_details":
            return {"id": ITEM, "status": "blocked",
                    "blocker": until_delegate.deps.hold_text(ITEM, [{"id": "GRPH-1"}], "main")}
        if tool == "update_item" and self.moves:
            self.moves -= 1
            raise Moved("update_item", code="moved", message="moved")
        return {}


def test_a_lift_that_moved_keeps_the_hold_for_the_next_recheck(monkeypatch, tmp_path: Path):
    """Popped from `held`, the blocker would stay on the item with nothing left to lift it."""
    monkeypatch.setattr(until_delegate, "_dependencies_not_done", lambda *a: [])
    monkeypatch.setattr(until_delegate.deps, "check", lambda *a: ([], []))
    monkeypatch.setattr(until_delegate.wt_mod, "remote_for", lambda repo: "")
    planner = _MovedWrites()
    held, delegated = {ITEM: ["GRPH-1"]}, {ITEM}

    until_delegate._recheck_holds(planner, held, delegated, tmp_path, "main")
    assert ITEM in held and ITEM in delegated

    until_delegate._recheck_holds(planner, held, delegated, tmp_path, "main")
    assert ITEM not in held and ITEM not in delegated
