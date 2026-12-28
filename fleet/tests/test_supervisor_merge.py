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
from gbfleet.client import ToolFailed
from gbfleet.supervisor import Merger, Wave
from gbfleet.until import run

from tests.test_merge_after_sign_off import _Ledger, _done_item, _only_gh, _server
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


# ---- GRPH-3228: the done listing asks for unrecorded merges only ------------------------------

RECEIPT = {"kind": "url", "detail": "merged by gbfleet: squash of #1 landed as cccccccccccc",
           "url": "https://github.com/o/r/pull/1", "commit": MERGE_OID}
NEW_FILTERS = ("merge_unrecorded", "branch")


class _FilterServer(_Ledger):
    """A ledger whose done listing applies the two GRPH-3228 filters, as the server does
    (backend/tests/test_search_items_merge_filter.py), and keeps the ids it sent. `old=True`
    is a server that has not heard of them and refuses each by name."""

    def __init__(self, items, *, old=False):
        super().__init__(items)
        self.old = old
        self.sent: list[list[str]] = []

    def call(self, tool, **kw):
        if tool != "search_items" or kw.get("status") != "done":
            return super().call(tool, **kw)
        self.calls.append((tool, kw))
        unknown = [k for k in NEW_FILTERS if k in kw]
        if self.old and unknown:
            raise ToolFailed(tool, "validation", f"search_items does not take {unknown[0]}")
        rows = [r for r in self.items.values() if r["status"] == "done"]
        if kw.get("line_id"):
            rows = [r for r in rows if r.get("line_id") == kw["line_id"]]
        if kw.get("branch"):
            rows = [r for r in rows if r.get("branch") == kw["branch"]]
        if kw.get("merge_unrecorded"):
            rows = [r for r in rows if not propose_mod.merge_receipt(r)
                    or propose_mod.backport_outstanding(r)]
        self.sent.append([r["id"] for r in rows])
        return {"results": rows}

    def done_reads(self) -> list[dict]:
        return [kw for t, kw in self.calls if t == "search_items" and kw.get("status") == "done"]


def _merged(item_id: str) -> dict:
    item = _signed_off_draft(item_id)
    item["evidence"].append(dict(RECEIPT))
    return item


def _history(n: int = 40) -> dict[str, dict]:
    return {f"SA-{i}": _merged(f"SA-{i}") for i in range(n)}


def _line_merger(server) -> Merger:
    return Merger(Path("/tmp/does-not-matter"), server, enabled=True, line_id="GRPH-L1",
                  agent_id="GRPH-P")


def test_a_line_full_of_merged_items_is_asked_only_for_the_unmerged_one(forge):
    """Sabotage: drop `merge_unrecorded` from `Merger._done_search_args`; all 41 are sent."""
    forge(_Forge(draft=True, head=REVIEWED))
    server = _FilterServer({**_history(), "SA-2008": _signed_off_draft("SA-2008")})
    wave = Wave()

    assert _line_merger(server).tick(wave) is True
    assert server.sent[0] == ["SA-2008"]
    assert wave.merged["SA-2008"].ok and set(wave.merged) == {"SA-2008"}


def test_a_merged_item_with_a_backport_outstanding_is_still_advanced(forge, monkeypatch):
    forge(_Forge(draft=True, head=REVIEWED))
    advanced: list[str] = []
    monkeypatch.setattr(Merger, "_advance_backport",
                        lambda self, wave, item, main_commit="": advanced.append(item["id"]))
    due, landed = _merged("SA-2008"), _merged("SA-2009")
    due["tags"] = landed["tags"] = ["backport: stable"]
    landed["backport"] = {"state": "on_stable"}
    server = _FilterServer({**_history(), "SA-2008": due, "SA-2009": landed})

    _line_merger(server).tick(Wave())
    assert server.sent[0] == ["SA-2008"] and advanced == ["SA-2008"]


def test_a_pr_merged_at_an_unreviewed_head_is_found_noted_once_and_still_named(forge):
    gh = forge(_Forge(state="MERGED", draft=False, head="f" * 40))
    server = _FilterServer({**_history(), "SA-2008": _signed_off_draft("SA-2008")})
    wave = Wave()
    _line_merger(server).tick(wave)
    assert wave.merged["SA-2008"].uncovered and not wave.merged["SA-2008"].ok
    notes = [e for e in server.items["SA-2008"]["evidence"] if e["kind"] == "note"
             and e["detail"].startswith(propose_mod.UNCOVERED_MERGE_PREFIX)]
    assert len(notes) == 1

    # A fresh process: still listed (that note is not a merge receipt), named, not re-asked.
    asked, again = len(gh.calls), Wave()
    _line_merger(server).tick(again)
    assert server.sent[-1] == ["SA-2008"] and again.merged["SA-2008"].uncovered
    assert len(gh.calls) == asked and len(server.wrote("update_item")) == 1


def test_an_older_server_is_read_the_way_it_was(forge):
    """Refused by name, the listing keeps its line and drops only the filter.

    Sabotage: delete the `merge_unrecorded` branch in `_done_rows_in_scope`; the refusal then
    drops the line too and the whole project is read."""
    forge(_Forge(draft=True, head=REVIEWED))
    server = _FilterServer({**_history(3), "SA-2008": _signed_off_draft("SA-2008")}, old=True)
    wave = Wave()

    assert _line_merger(server).tick(wave) is True
    assert wave.merged["SA-2008"].ok
    first, second = server.done_reads()[:2]
    assert first["merge_unrecorded"] is True
    assert "merge_unrecorded" not in second and second["line_id"] == "GRPH-L1"
    assert sorted(server.sent[0]) == ["SA-0", "SA-1", "SA-2", "SA-2008"]


@pytest.mark.parametrize("old", [False, True])
def test_covering_reads_only_the_items_on_its_branch(old):
    """The other item on the branch covers its files whether or not its merge is recorded."""
    item, mate, stranger = (_signed_off_draft("SA-1"), _merged("SA-2"), _merged("SA-3"))
    item["branch"] = mate["branch"] = "gb/shared"
    mate["touchpoints"], stranger["touchpoints"] = ["mate.py"], ["stranger.py"]
    stranger["branch"] = "gb/other"
    server = _FilterServer({i["id"]: i for i in (item, mate, stranger)}, old=old)

    assert _line_merger(server)._covering("SA-1", item) == ["mate.py"]
    assert server.done_reads()[0]["branch"] == "gb/shared"
    assert server.sent == [["SA-1", "SA-2", "SA-3"] if old else ["SA-1", "SA-2"]]
