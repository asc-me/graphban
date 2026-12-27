"""One reach refusal per item per run, and a drain of only those is finished (GRPH-2727).

A child's exit used to drop a refused item out of `delegated`, so the next pass sent
it to the server again and the drain logged `bound_seat_refused` once a cycle. The
loop keeps reach-refused ids, emits one notice, and classifies the exit as
`reach_refused` so the watcher starts the next opted-in PRD.

Sabotage: drop the `keep=` argument on `_release_delegated` inside `_loop`.
`test_the_loop_keeps_reach_refused_items_when_a_child_exits` goes red. Drop the
`if item_id in keep` continue inside `_release_delegated` and
`test_a_sibling_exit_does_not_offer_a_reach_refused_item_again` goes red: the second
pass calls delegate again. In `classify`, count parked items in the reach-refused
remainder and `test_a_parked_sibling_does_not_read_as_working` goes red.
"""
from __future__ import annotations

import inspect
from pathlib import Path

from gbfleet import observe
from gbfleet.drain_outcome import (
    REACH_REFUSED, REACH_REFUSED_EXIT, STALLED, WORKING, OpenItem, classify,
    only_reach_refused, reach_refused_ids, scope_state,
)
from gbfleet.supervisor import Wave
from gbfleet.until import _loop, _notice_reach_refusal
from gbfleet.until_delegate import _delegate_next, _release_delegated, _remember_refused
from gbfleet import watcher


OLD = "Rotate the production credential on the hosted platform."
WHY = (f"GBC-398 is declared `reach=repo`, and reads like work on a deployed system:\n"
       f"  · {OLD}   [platform-command]\n"
       "If this work really is confined to the worktree, pass `acknowledge_reach=true`")


class _Planner:
    def __init__(self, details: dict[str, dict]):
        self.details = details
        self.delegate_calls: list[str] = []

    def call(self, tool, **kw):
        from gbfleet.client import ToolFailed

        if tool == "collision_clusters":
            return {"clusters": [{"items": [i]} for i in self.details]}
        if tool == "get_item_details":
            return dict(self.details[kw["id"]])
        if tool == "related_work":
            return {"results": []}
        if tool == "delegate":
            item = kw["id"]
            self.delegate_calls.append(item)
            raise ToolFailed("delegate", "refused", WHY)
        if tool == "update_item":
            return {"id": kw["id"]}
        raise AssertionError(tool)


def _item(item_id: str) -> dict:
    return {
        "id": item_id, "status": "next", "blocker": "", "title": f"{item_id} title",
        "description": OLD,
        "brief": {"lane": {"value": "backend"}, "tier": {"value": "cheap"}, "blocked_by": [],
                  "reach": {"value": "repo", "signals": ["platform-command"]}},
    }


def _pass(planner, delegated, tmp_path: Path):
    flags: dict = {}
    seed, code, _want = _delegate_next(
        planner, "GRPH-A1", "w", delegated, None, repo=tmp_path, base="",
        bound_out=flags, refused_text={},
    )
    return seed, code, flags


def test_one_reach_notice_per_item_per_run(monkeypatch):
    events = []
    monkeypatch.setattr(observe, "emit", lambda event, **kw: events.append((event, kw)))
    wave = Wave()
    _notice_reach_refusal(wave, "GBC-398", WHY)
    _notice_reach_refusal(wave, "GBC-398", WHY)
    assert [e for e, _ in events] == ["reach_refused"]
    detail = events[0][1]["detail"]
    assert "GBC-398" in detail
    assert "ack_reach" in detail and "deploy" in detail
    _notice_reach_refusal(wave, "GBC-399", "conflict: areas are reserved")
    assert [e for e, _ in events] == ["reach_refused"]


def test_a_sibling_exit_does_not_offer_a_reach_refused_item_again(tmp_path: Path):
    """The item stays delegated when another child's exit releases the set, so the
    next pass does not call delegate.

    Sabotage: drop `if item_id in keep: continue` from `_release_delegated`. The
    second pass appends a second delegate call.
    """
    planner = _Planner({"GBC-398": _item("GBC-398")})
    delegated: set[str] = set()
    seed, _code, flags = _pass(planner, delegated, tmp_path)
    assert seed is None and "GBC-398" in delegated
    wave = Wave()
    _remember_refused(wave, "GBC-398", flags["refused"][0][1], "bound_seat_refused")
    assert reach_refused_ids(wave.delegate_refused) == {"GBC-398"}

    _release_delegated(delegated, {}, [object()], {},
                       keep=reach_refused_ids(wave.delegate_refused))
    assert "GBC-398" in delegated
    _pass(planner, delegated, tmp_path)
    assert planner.delegate_calls == ["GBC-398"]


def test_without_keep_a_sibling_exit_offers_the_item_again(tmp_path: Path):
    """The keep set is what stops the retry. Releasing with nothing kept is the
    loop before this fix: the next pass calls delegate again."""
    planner = _Planner({"GBC-398": _item("GBC-398")})
    delegated: set[str] = set()
    _pass(planner, delegated, tmp_path)
    _release_delegated(delegated, {}, [object()], {})
    assert "GBC-398" not in delegated
    _pass(planner, delegated, tmp_path)
    assert planner.delegate_calls == ["GBC-398", "GBC-398"]


def test_the_loop_keeps_reach_refused_items_when_a_child_exits():
    """The call, not only the callee. Sabotage: delete the `keep=` argument on
    `_release_delegated` inside `_loop`. This fails while every direct call that
    passes `keep=` itself stays green."""
    src = inspect.getsource(_loop)
    assert "keep=outcome_mod.reach_refused_ids(wave.delegate_refused)" in src


def test_a_reach_refused_exit_beats_spawned_and_ignores_a_parked_sibling():
    """`spawned` counts the whole run. A parked wait is not remaining build work.
    Counting it made this exit `working`, and that notice clears the alert.

    Sabotage: drop `if not i.parked` from the reach-refused remainder in `classify`.
    The parked-sibling assertion goes red (state is working).
    """
    refused = [{"item": "A", "reason": "bound_seat_refused (reach)"}]
    out = classify(REACH_REFUSED_EXIT, [OpenItem("A")], spawned=3,
                   delegate_refused=refused)
    assert out.state == REACH_REFUSED and set(out.reasons) == {"A"}

    parked = classify(
        REACH_REFUSED_EXIT,
        [OpenItem("A"), OpenItem("W", status="blocked", parked=True)],
        spawned=3, delegate_refused=refused)
    assert parked.state == REACH_REFUSED and set(parked.reasons) == {"A"}

    live = classify(
        REACH_REFUSED_EXIT,
        [OpenItem("A"), OpenItem("B", live=True)],
        spawned=1, delegate_refused=refused)
    assert live.state == WORKING


def test_a_stall_of_only_reach_refused_work_is_not_a_stall():
    refused = [{"item": "A", "reason": "bound_seat_refused (reach)"}]
    assert only_reach_refused(set(), refused) is False
    assert only_reach_refused({}, refused) is False

    mixed = classify("stalled", [OpenItem("A"), OpenItem("B", ready=True)],
                     delegate_refused=refused)
    assert mixed.state == STALLED

    parked = classify(
        "idle",
        [OpenItem("A"), OpenItem("W", status="blocked", parked=True)],
        delegate_refused=refused)
    assert parked.state == REACH_REFUSED and set(parked.reasons) == {"A"}


def _prd(pid="GRPH-P1", **extra) -> dict:
    row = {"id": pid, "status": "approved", "watcher_opt_in": True, "task_count": 1}
    row.update(extra)
    return row


class _Record:
    """The watcher's one shared drain record, in memory."""

    name = "watch-prd-approved"

    def __init__(self, *prds: str) -> None:
        self._prds = list(prds)
        self.removed: list[str] = []

    def prds(self) -> list[str]:
        return list(self._prds)

    def rows(self):
        return [], []

    def add(self, prd: str, **_kw) -> None:
        self._prds.append(prd)

    def remove(self, prd: str, **_kw) -> None:
        self.removed.append(prd)


def _cycle(tmp_path, record, *prds):
    started, logs = [], []
    added = watcher.cycle(_View(*prds), directory=tmp_path, start=started.append,
                          record=record, log=logs.append)
    return added, started, logs


def test_a_reach_refused_prd_is_skipped_and_the_next_one_starts(tmp_path: Path):
    record = _Record()
    added, started, logs = _cycle(
        tmp_path, record, _prd("A", drain_outcome="reach_refused"), _prd("B"))
    assert added == ["B"] and started == [record.name]
    assert record.prds() == ["B"]
    assert any("A skipped: only reach-refused items remain" in line for line in logs)


def test_a_record_of_only_reach_refused_prds_starts_no_drain(tmp_path: Path):
    """The PRD stays on the shared record, so an acknowledgement needs no re-add, but a
    drain for it alone would re-read the same prose to the same refusal every cycle."""
    record = _Record("A")
    added, started, _logs = _cycle(tmp_path, record, _prd("A", drain_outcome="reach_refused"))
    assert added == [] and started == [] and record.removed == []

    _added, started, _logs = _cycle(tmp_path, record, _prd("A", drain_outcome=None))
    assert started == [record.name]


def test_a_prd_with_no_drain_notice_still_starts(tmp_path: Path):
    """Null is looked-and-nothing. A missing key is an older server and also starts.
    Skipping either one would hold every PRD a server has no notice for."""
    for prd in (_prd("A", drain_outcome=None), _prd("B")):
        record = _Record()
        added, started, _logs = _cycle(tmp_path, record, prd)
        assert added == [prd["id"]] and started == [record.name]


def test_a_shared_drains_scope_reads_reach_refused():
    """A watcher's PRDs share one drain, whose scopes are read by `scope_state`, not by
    `classify`. Reading `stalled` there would never tell the watcher the PRD is finished."""
    refused = [{"item": "A", "reason": "bound_seat_refused (reach)"}]
    only = scope_state([OpenItem("A", ready=True)], delegate_refused=refused)
    assert only.state == REACH_REFUSED and set(only.reasons) == {"A"}

    parked = scope_state(
        [OpenItem("A", ready=True), OpenItem("W", status="blocked", parked=True)],
        delegate_refused=refused)
    assert parked.state == REACH_REFUSED and set(parked.reasons) == {"A"}

    mixed = scope_state([OpenItem("A", ready=True), OpenItem("B", status="backlog")],
                        delegate_refused=refused)
    assert mixed.state == STALLED
    busy = scope_state([OpenItem("A", ready=True), OpenItem("B", ready=True)],
                       delegate_refused=refused)
    assert busy.state == WORKING


class _View:
    def __init__(self, *prds: dict) -> None:
        self._prds = list(prds)

    def prds(self) -> list[dict]:
        return self._prds


def test_server_view_copies_drain_outcome_only_when_the_reply_carries_it():
    class Client:
        def __init__(self, reply: dict) -> None:
            self.reply = reply

        def call(self, name, **kw):
            if name == "search_items":
                return {"results": [{"id": "X", "prd_id": "P"}] if kw["status"] == "next" else []}
            return dict(self.reply)

    [present] = watcher.ServerView(Client({
        "status": "approved", "watcher_opt_in": True, "drain_outcome": "reach_refused",
    })).prds()
    assert present["drain_outcome"] == "reach_refused"

    [absent] = watcher.ServerView(Client({
        "status": "approved", "watcher_opt_in": True,
    })).prds()
    assert "drain_outcome" not in absent

    [looked] = watcher.ServerView(Client({
        "status": "approved", "watcher_opt_in": True, "drain_outcome": None,
    })).prds()
    assert "drain_outcome" in looked and looked["drain_outcome"] is None
