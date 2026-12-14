"""A signed-off draft PR is merged in the cycle that finds it, under contention (GRPH-2008).

The report: a drain on a line with `--merge` logged only `contention` and `resume_miss`
between an item's sign-off and its merge. One `until` cycle here has every other cluster
held, and the one item on the line is signed off at its PR's head with CI green and the PR
still a draft. Before that cycle's first poll sleep, the merge pass has marked the PR ready
and merged it pinned to the signed head, and the `merge` event names the item.

Sabotage: delete the `merger.tick(wave)` call in `until._loop` (the GRPH-846 block). The
cycle then emits `contention` and no merge event, and `gh pr merge` is never called.
Delete the `--match-head-commit` pin in `propose._merge` and the pin assertion fails.
"""
from __future__ import annotations

from pathlib import Path

import pytest

from gbfleet import observe
from gbfleet import propose as propose_mod
from gbfleet import until as until_mod
from gbfleet import until_delegate
from gbfleet.until import run

from tests.test_merge_after_sign_off import _done_item, _only_gh, _server
from tests.test_propose import MERGE_OID, REVIEWED, _Forge, _opened
from tests.test_supervisor import _factory

KEY = "gb_test_key"


@pytest.fixture()
def forge(monkeypatch):
    def _wire(fake):
        monkeypatch.setattr(propose_mod, "find", lambda: "/usr/bin/gh")
        monkeypatch.setattr(propose_mod.subprocess, "run", _only_gh(fake))
        return fake
    return _wire


@pytest.fixture()
def events(monkeypatch):
    """Every `observe.emit` in order, with a `sleep` marker per poll so a cycle is visible."""
    seen: list[tuple[str, dict]] = []
    real = observe.emit

    def emit(event, **kw):
        seen.append((event, kw))
        return real(event, **kw)
    monkeypatch.setattr(observe, "emit", emit)
    return seen


def _held_elsewhere(*_a, **_kw) -> dict:
    """Every cluster is reserved by another agent: the `contention` cycle of the report."""
    return {"clusters": [{"items": ["SA-OTHER"], "held_by": ["GRPH-A48151"], "free_in": 591}],
            "total": 1}


def _signed_off_draft(item_id: str) -> dict:
    """Done, `fleet.sign_off` at REVIEWED, `suite_green` at REVIEWED, PR open as a draft."""
    item = _done_item(item_id, status="done")
    item["line_id"] = "GRPH-L1"
    item["evidence"].insert(0, _opened(9, item["branch"]))
    item["pr"] = "https://github.com/o/r/pull/9"
    return item


def _first_cycle(seen: list[tuple[str, dict]]) -> list[tuple[str, dict]]:
    for i, (event, _) in enumerate(seen):
        if event == "__sleep__":
            return seen[:i]
    return list(seen)


def test_a_signed_off_draft_is_merged_in_the_contention_cycle_that_finds_it(
    git_repo: Path, tmp_path: Path, scripts, state: Path, forge, events, monkeypatch,
):
    monkeypatch.setattr(until_delegate, "_clusters", _held_elsewhere)
    gh = forge(_Forge(draft=True, head=REVIEWED))
    items = {"SA-2008": _signed_off_draft("SA-2008")}
    workspace = tmp_path / "ws"
    planner, supervisor = _server(workspace, items=items)

    result = run(
        git_repo, _factory(scripts, "works_then_exits"),
        planner, supervisor, api_key=KEY, server="http://gb.invalid", adapter="fake",
        state=state, workspace=workspace, poll=0, empty_ticks=1, merge=True,
        sleep=lambda _poll: events.append(("__sleep__", {})),
    )

    cycle = _first_cycle(events)
    names = [e for e, _ in cycle]
    assert "contention" in names, names
    merges = [kw for e, kw in cycle if e == "merge" and kw.get("item") == "SA-2008"]
    assert merges, f"no merge attempt for SA-2008 in the contention cycle: {names}"
    assert merges[0]["ok"] is True and merges[0]["commit"] == MERGE_OID, merges[0]
    verbs = gh.verbs()
    assert verbs.index("pr ready") < verbs.index("pr merge"), verbs
    merge_argv = gh.calls[verbs.index("pr merge")]
    pin = merge_argv.index("--match-head-commit")
    assert merge_argv[pin + 1] == REVIEWED, merge_argv
    assert result.wave.merged["SA-2008"].ok


def test_a_signed_off_item_that_does_not_merge_says_why_in_its_merge_event(
    git_repo: Path, tmp_path: Path, scripts, state: Path, forge, events, monkeypatch,
):
    """Never silent: a merge the forge will not do yet is a `merge` event naming the item
    and the reason, in the same contention cycle."""
    monkeypatch.setattr(until_delegate, "_clusters", _held_elsewhere)
    gh = forge(_Forge(draft=True, head=REVIEWED, status="BLOCKED"))
    items = {"SA-2008": _signed_off_draft("SA-2008")}
    workspace = tmp_path / "ws"
    planner, supervisor = _server(workspace, items=items)

    run(
        git_repo, _factory(scripts, "works_then_exits"),
        planner, supervisor, api_key=KEY, server="http://gb.invalid", adapter="fake",
        state=state, workspace=workspace, poll=0, empty_ticks=1, merge=True,
        sleep=lambda _poll: events.append(("__sleep__", {})),
    )

    cycle = _first_cycle(events)
    merges = [kw for e, kw in cycle if e == "merge" and kw.get("item") == "SA-2008"]
    assert merges and merges[0]["ok"] is False, [e for e, _ in cycle]
    assert "branch protection" in merges[0]["detail"], merges[0]
    assert "pr merge" not in gh.verbs()


def test_a_head_that_moves_while_marked_ready_is_not_merged(forge):
    """The pin's other half: a push between the sign-off check and `pr ready` is re-read
    next tick, not merged under a sign-off that does not cover it."""
    gh = forge(_Forge(draft=True, head=REVIEWED))
    real = gh.__call__

    def moving(argv, **kw):
        done = real(argv, **kw)
        if " ".join(argv[1:3]) == "pr ready":
            gh.pr["headRefOid"] = "f" * 40
        return done
    propose_mod.subprocess.run = _only_gh(moving)

    got = propose_mod.merge(Path("/tmp/does-not-matter"), "SA-2008", "gb/w-1",
                            reviewed=REVIEWED, green={REVIEWED})

    assert not got.ok and not got.skipped, got
    assert "moved" in got.reason
    assert "pr merge" not in [" ".join(c[1:3]) for c in gh.calls]
