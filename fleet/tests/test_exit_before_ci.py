"""GRPH-3581: a builder that exits before CI answers does not get a second builder.

The server half (the claim outlives the lease) is `backend/tests/test_exit_before_ci_claim.py`.

Sabotage: drop the `_wait_for_ci` call in `_exit_to_review` — the reap releases the item and
the first test fails. Drop `_adopt_ci_waits` in `_loop` — a restarted drain never moves the
green item to review. Drop the holder comparison in `_adopt_ci_waits` and a row another
builder holds is adopted.
"""
from __future__ import annotations

import json
import subprocess
import time
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock

import httpx
import pytest

import gbfleet.supervisor as sup
from gbfleet import until_merge
from gbfleet.client import ALLOWED_TOOLS, Graphban, ToolFailed
from gbfleet.cli import make_launch_factory
from gbfleet.until import PLANNER_TOOLS, run

from tests.test_merge_after_sign_off import _server
from tests.test_supervisor import KEY, _factory
from tests.test_until import _mcp
from tests.test_until_drain_record import Board, Ledger, _drain_clients, _scope

from conftest import telemetry_ack  # noqa: E402

HEAD = "deadbeefcafe1234"
MIGRATION = "backend/alembic/versions/x.py"
URL = "https://github.com/o/r/pull/4418"


def _note(head: str, until: int, holder: str = "GRPH-A1") -> dict:
    return {"kind": "note", "detail": f"{sup.CI_WAIT_MARKER}{head} until {until}, held by "
                                      f"{holder}; its child exited"}


def _ci(commit: str, passed: bool, detail: str = "") -> dict:
    return {"kind": "attestation", "commit": commit,
            "predicates": [{"name": "suite_green", "passed": passed, "detail": detail}]}


def _reap(monkeypatch, row: dict, *, salvaged: bool = False, green: bool = False,
          rollup: tuple[str, str, str] | None = None,
          review_error: ToolFailed | None = None, verdict_arrived: bool = False):
    monkeypatch.setattr(sup.wt_mod, "commits_beyond_base", lambda *a: True)
    monkeypatch.setattr(sup, "_branch_head", lambda *a: HEAD)
    checks = rollup or ("green" if green else "unknown", HEAD, "")
    monkeypatch.setattr(sup.propose_mod, "ci_rollup", lambda *a: checks)
    monkeypatch.setattr(sup, "block_unfinished", lambda *a: "")
    client = MagicMock(spec=Graphban)
    client.allowed = frozenset({"update_item", "get_item_details", "release_item"})

    def call(tool, **kw):
        if tool == "get_item_details":
            return row
        if tool == "update_item" and kw.get("status") == "review" and review_error:
            if verdict_arrived:
                row["evidence"].append(_ci(HEAD, True))
            raise review_error
        return {}

    client.call = MagicMock(side_effect=call)
    child = SimpleNamespace(held_items=["GRPH-1"], agent_id="GRPH-A1", branch="gb/x",
                            base="abc", worktree=Path("/tmp/x"))
    wave = sup.Wave()
    skip = sup._exit_to_review(wave, child, SimpleNamespace(repo=Path("/tmp/r")), client,
                               salvaged=salvaged)
    sup._release_held_items(wave, child, client, skip=skip)
    return {t: [c.kwargs for c in client.call.call_args_list if c.args[0] == t]
            for t in ("update_item", "release_item")}


def _row(**over) -> dict:
    return {"id": "GRPH-1", "status": "in_progress", "claimed_by": "GRPH-A1",
            "touchpoints": [MIGRATION], "evidence": [], **over}


def test_a_builder_that_exits_before_ci_keeps_its_item_and_says_so_once(monkeypatch):
    seen: list = []
    monkeypatch.setattr(sup.observe, "emit", lambda event, **kw: seen.append((event, kw)))

    calls = _reap(monkeypatch, _row())

    assert calls["release_item"] == []
    note = calls["update_item"][0]["evidence"][0]["detail"]
    wait = sup.ci_wait({"evidence": [{"kind": "note", "detail": note}]})
    assert wait["head"] == HEAD and wait["holder"] == "GRPH-A1"
    assert wait["until"] > time.time() + sup.CI_WAIT_LIMIT_S - 60
    waits = [kw for event, kw in seen if event == "ci_wait"]
    assert [(w["item"], w["commit"]) for w in waits] == [("GRPH-1", HEAD)]


@pytest.mark.parametrize("verdict_arrived", [False, True])
def test_green_checks_before_suite_green_keep_the_claim_after_review_is_refused(
    monkeypatch, verdict_arrived,
):
    refusal = ToolFailed(
        "update_item", "conflict",
        f"GRPH-1 cannot move to review while build.engine_evidence is on: it touches {MIGRATION}. "
        f"The project's test scope is agent_targeted, so this item is waiting for CI's postgres "
        f"run: suite_green must be attested at its current head {HEAD[:12]}. Keep the claim",
        hint="keep the claim and wait for suite_green at the named head")

    calls = _reap(monkeypatch, _row(), green=True, review_error=refusal,
                  verdict_arrived=verdict_arrived)

    assert calls["release_item"] == []
    review, note = calls["update_item"]
    assert review["status"] == "review"
    assert "status" not in note
    wait = sup.ci_wait(note)
    assert wait["head"] == HEAD and wait["holder"] == "GRPH-A1"
    assert wait["until"] > time.time()


def test_an_unrelated_review_refusal_does_not_start_a_ci_wait(monkeypatch):
    refusal = ToolFailed("update_item", "conflict", "missing review evidence")
    calls = _reap(monkeypatch, _row(), green=True, review_error=refusal)
    assert calls["release_item"]
    assert len(calls["update_item"]) == 1


def test_no_ci_to_wait_for_or_unfinished_work_is_released_as_before(monkeypatch):
    assert _reap(monkeypatch, _row(touchpoints=["a.py"]))["release_item"]
    assert _reap(monkeypatch, _row(), salvaged=True)["release_item"]


@pytest.mark.parametrize("state, at, keep", [
    ("pending", HEAD, True),
    ("pending", "abcdef0123456789", False),
    ("unknown", HEAD, False),
])
def test_first_push_waits_only_for_pending_checks_at_its_head(monkeypatch, state, at, keep):
    row = _row(touchpoints=["app.py"], evidence=[
        {"kind": "url", "url": URL, "detail": "draft PR"},
        {"kind": "note", "detail": f"gbfleet: head is {HEAD}"}])
    calls = _reap(monkeypatch, row, rollup=(state, at, "postgres"))
    if keep:
        assert calls["release_item"] == []
        note, = calls["update_item"]
        assert sup.ci_wait(note)["head"] == HEAD
    else:
        assert calls["release_item"]
        assert calls["update_item"] == []


def test_the_wait_follows_a_later_push_but_not_the_cut_from_base():
    row = {"evidence": [{"kind": "note", "detail": "gbfleet: branch cut from 1111111 (`x`)"},
                        _note("aaaaaaa", 5),
                        {"kind": "note", "detail": "gbfleet: head is bbbbbbb"},
                        {"kind": "note", "detail": "gbfleet: head is 1111111"}]}
    assert sup.ci_wait(row)["head"] == "bbbbbbb"


def _settle(row: dict, monkeypatch, tip: str = HEAD):
    monkeypatch.setattr(until_merge, "_tip", lambda *a: tip)
    monkeypatch.setattr(until_merge, "ci_verdict", lambda *a: ("none", "", ""))
    calls: list = []
    planner = MagicMock(spec=Graphban)
    planner.call = MagicMock(side_effect=lambda tool, **kw: (
        calls.append((tool, kw)) or (row if tool == "get_item_details" else {})))
    exited = {"GRPH-1": {"child": "c", "branch": "gb/x"}}
    lines, pending = until_merge._settle_exited(planner, exited, sup.Wave(), Path("/tmp/r"),
                                                "GRPH-P1")
    return exited, lines, pending, [c for c in calls if c[0] != "get_item_details"]


@pytest.mark.parametrize("passed", [True, False])
@pytest.mark.parametrize("arrived_at_reap", [True, False])
def test_the_drain_settles_ci_on_either_side_of_the_wait_note(
    monkeypatch, passed, arrived_at_reap,
):
    row = _row(evidence=[{"kind": "url", "url": URL, "detail": "draft PR"}])
    verdict = _ci(HEAD, passed, "postgres shard 2")
    if arrived_at_reap:
        row["evidence"].append(verdict)
    calls = _reap(monkeypatch, row, rollup=("pending", HEAD, "postgres"))
    assert calls["release_item"] == []
    note, = calls["update_item"]
    row["evidence"].extend(note["evidence"])
    if not arrived_at_reap:
        row["evidence"].append(verdict)

    exited, _, _, writes = _settle(row, monkeypatch)
    assert exited == {}
    (tool, args), = writes
    if passed:
        assert tool == "update_item" and args["status"] == "review"
        assert HEAD[:12] in args["evidence"][0]["detail"]
    else:
        assert tool == "release_item" and "postgres shard 2" in args["reason"]


def test_red_ci_offers_the_item_again_with_the_failing_jobs(monkeypatch):
    row = _row(evidence=[_note(HEAD, int(time.time()) + 600),
                         _ci(HEAD, False, "failed: postgres shard 2")])
    exited, _, _, writes = _settle(row, monkeypatch)
    assert exited == {}
    tool, args = writes[0]
    assert tool == "release_item" and args["agent_id"] == "GRPH-A1"
    assert "postgres shard 2" in args["reason"]


def test_sweep_first_red_is_still_named(monkeypatch):
    """The claim is already `next` when the drain settles. The job is still written."""
    row = _row(status="next", claimed_by=None, bounce_reason="",
               evidence=[_note(HEAD, int(time.time()) + 600),
                         _ci(HEAD, False, "failed: postgres shard 2")])
    exited, lines, _, writes = _settle(row, monkeypatch)
    assert exited == {}
    assert writes and writes[0][0] == "update_item"
    assert "postgres shard 2" in writes[0][1]["evidence"][0]["detail"]
    assert "postgres shard 2" in lines[0]


def test_sweep_first_timeout_is_still_named(monkeypatch):
    row = _row(status="next", claimed_by=None, bounce_reason="",
               evidence=[_note(HEAD, int(time.time()) - 1)])
    exited, lines, _, writes = _settle(row, monkeypatch)
    assert exited == {} and writes and writes[0][0] == "update_item"
    detail = writes[0][1]["evidence"][0]["detail"]
    assert "passed its limit" in detail and "waiting on CI" in detail
    assert "passed its limit" in lines[0]


def test_sweep_first_keeps_a_reason_already_recorded(monkeypatch):
    row = _row(status="next", claimed_by=None,
               bounce_reason="gbfleet: CI red: suite_green failed at deadbeefcafe: "
                             "failed: postgres shard 2",
               evidence=[_note(HEAD, int(time.time()) + 600),
                         _ci(HEAD, False, "failed: postgres shard 2")])
    exited, _, _, writes = _settle(row, monkeypatch)
    assert exited == {} and writes == []


def test_a_row_already_in_review_is_not_offered_again(monkeypatch):
    row = _row(status="review", evidence=[_note(HEAD, int(time.time()) + 600),
                                          _ci(HEAD, False, "failed: postgres shard 2")])
    exited, _, _, writes = _settle(row, monkeypatch)
    assert exited == {} and writes == []


def test_a_head_ci_never_reports_is_named_and_offered_after_the_limit(monkeypatch):
    open_row = _row(evidence=[_note(HEAD, int(time.time()) + 600)])
    exited, lines, pending, writes = _settle(open_row, monkeypatch)
    assert exited and pending and writes == [] and "waits on CI" in lines[0]

    over = _row(evidence=[_note(HEAD, int(time.time()) - 1)])
    exited, lines, _, writes = _settle(over, monkeypatch)
    assert exited == {} and writes[0][0] == "release_item"
    assert "waiting on CI" in lines[0]


def test_a_restarted_drain_waits_then_moves_the_green_item_without_a_second_builder(
    git_repo: Path, tmp_path: Path, scripts, state: Path, monkeypatch,
):
    subprocess.run(["git", "branch", "gb/line-407"], cwd=git_repo, check=True)
    head = subprocess.run(["git", "rev-parse", "gb/line-407"], cwd=git_repo, check=True,
                          capture_output=True, text=True).stdout.strip()
    items = {"GRPH-1": _row(branch="gb/line-407", evidence=[
        {"kind": "url", "url": URL, "detail": "draft PR"},
        _note(head, int(time.time()) + 3600)])}
    monkeypatch.setattr(until_merge, "ci_verdict", lambda *a: ("none", "", ""))
    polls = {"n": 0}

    def sleep(_poll):
        polls["n"] += 1
        assert polls["n"] < 50, "the drain never settled the green item"
        if polls["n"] == 3:  # CI answers long after the builder is gone
            items["GRPH-1"]["evidence"].append(_ci(head, True))

    calls: list = []
    workspace = tmp_path / "ws"
    planner, supervisor = _server(workspace, items=items, calls=calls)
    # The shared mock lists no `in_progress` rows; answer that one read from the ledger.
    real = planner.call
    monkeypatch.setattr(planner, "call", lambda tool, **kw: (
        {"results": [r for r in items.values() if r["status"] == "in_progress"]}
        if tool == "search_items" and kw.get("status") == "in_progress" else real(tool, **kw)))

    run(git_repo, _factory(scripts, "works_then_exits"), planner, supervisor, api_key="k",
        server="http://gb.invalid", adapter="fake", state=state, workspace=workspace,
        poll=0, sleep=sleep, empty_ticks=1)

    assert polls["n"] >= 3, "it did not wait for CI"
    moved = [a for t, a in calls if t == "update_item" and a.get("status") == "review"]
    assert moved and head[:12] in moved[0]["evidence"][0]["detail"]
    assert not [t for t, _ in calls if t in ("delegate", "release_item")]


@pytest.mark.parametrize("scopes", [[], [_scope("GRPH-P1"), _scope("GRPH-L1", "line")]])
def test_named_drain_restart_settles_only_its_own_waits(
    git_repo, tmp_path, scripts, state, monkeypatch, scopes,
):
    """Even a server returning the whole project must not cause a foreign read or write."""
    workspace = tmp_path / "ws"
    planner, supervisor = _drain_clients(workspace, Board(Ledger(scopes)))
    monkeypatch.setattr(until_merge, "_tip", lambda *a: HEAD)
    note = _note(HEAD, int(time.time()) + 600)
    rows = {}
    for item, scope, passed in [
        ("GRPH-1", {"prd_id": "GRPH-P1"}, True),
        ("GRPH-2", {"line_id": "GRPH-L1"}, False),
        ("GRPH-3", {"prd_id": "GRPH-P99"}, True),
        ("GRPH-4", {"line_id": "GRPH-L99"}, False),
    ]:
        rows[item] = _row(id=item, branch=f"gb/{item}", **scope, evidence=[
            {"kind": "url", "url": URL}, note, _ci(HEAD, passed, "postgres shard 2")])

    searches, reads, writes = [], [], []
    real = planner.call

    def call(tool, **kw):
        if tool == "search_items" and kw.get("status") == "in_progress":
            searches.append(kw)
            return {"results": list(rows.values())}
        if tool == "get_item_details" and kw.get("id") in rows:
            reads.append(kw["id"])
            return rows[kw["id"]]
        if tool in ("update_item", "release_item") and kw.get("id") in rows:
            writes.append((kw["id"], tool, kw.get("status")))
            return {}
        return real(tool, **kw)

    monkeypatch.setattr(planner, "call", call)
    run(git_repo, _factory(scripts, "works_then_exits"), planner, supervisor,
        api_key=KEY, server="http://gb.invalid", adapter="fake", state=state,
        workspace=workspace, poll=0, sleep=lambda _: None, empty_ticks=1, drain="main")

    expected = [("GRPH-1", "update_item", "review"), ("GRPH-2", "release_item", None)]
    assert writes == (expected if scopes else [])
    assert set(reads) == ({"GRPH-1", "GRPH-2"} if scopes else set())
    # Restart recovery runs before the scheduler's project-wide collision check.
    assert searches[0]["scopes"] == [{"kind": s["kind"], "scope": s["scope"]} for s in scopes]


def test_a_restart_adopts_only_the_wait_of_the_claim_it_names():
    """A builder who took the item since is at work. Its row is not an exited child's:
    adopting it would hand the old green head to review under a live builder."""
    note = _note(HEAD, int(time.time()) + 600, holder="GRPH-A1")
    rows = [_row(id="GRPH-1", evidence=[note]),
            _row(id="GRPH-2", claimed_by="GRPH-A2", evidence=[note, _ci(HEAD, True)]),
            _row(id="GRPH-3", evidence=[])]
    planner = MagicMock(spec=Graphban)
    planner.call = MagicMock(return_value={"results": rows})
    exited: dict = {}

    until_merge._adopt_ci_waits(planner, exited)

    assert list(exited) == ["GRPH-1"]


# ---- one child, through the whole thing --------------------------------------------------

UNREGISTERED = "(seat not registered yet)"
LEASE_TICKS = 3   # polls after the child is gone before its claim counts as lapsed
CI_TICKS = 12     # polls after the child is gone before CI answers: four leases later


def _ledger_server(workspace: Path, items: dict, state: dict):
    """A mock Graphban that keeps a ledger and sweeps lapsed claims as the server does.

    The sweep runs on every roster read once the child's lease has lapsed. It requeues an
    `in_progress` item whose holder is gone unless the item's CI wait is open, by the rule
    `items.ci_wait_open` holds on the server (`backend/tests/test_exit_before_ci_claim.py`
    pins that rule on both engines). An item back in `next` is offered in a cluster again,
    which is how the second builder used to be started.
    """
    def wait_open(row: dict) -> bool:
        wait = sup.ci_wait(row)
        if not wait or wait["holder"] != row.get("claimed_by"):
            return False
        flags = [p["passed"] for e in row["evidence"] if e.get("kind") == "attestation"
                 and e.get("commit") == wait["head"] for p in e["predicates"]]
        if True in flags:
            return True
        return not flags and time.time() < wait["until"]

    def sweep() -> None:
        if state["gone_at"] is None or state["ticks"] - state["gone_at"] < LEASE_TICKS:
            return
        state["swept_at"].append(state["ticks"])
        for row in items.values():
            if row["status"] == "in_progress" and not wait_open(row):
                row.update(status="next", claimed_by="")
                state["requeued"].append(row["id"])

    def handler(request: httpx.Request) -> httpx.Response:
        ack = telemetry_ack(request)
        if ack is not None:
            return ack
        body = json.loads(request.content)
        tool = body["params"]["name"]
        args = body["params"].get("arguments") or {}
        rid = body["id"]
        state["calls"].append((tool, args))
        row = items.get(args.get("id"))
        if tool == "register_agent":
            return _mcp({"agent_id": "GRPH-P1", "active_role": "planner",
                         "eligible_roles": ["planner"], "tools_off_limits": []}, rid)
        if tool == "get_item_details":
            return _mcp({**row, "brief": {"lane": {"value": "backend"},
                                          "tier": {"value": "cheap"}, "text": "seed"}}, rid)
        if tool == "update_item":
            row["evidence"].extend(args.get("evidence") or [])
            if args.get("status"):
                row.update(status=args["status"], claimed_by="")
            return _mcp({"id": row["id"], "status": row["status"]}, rid)
        if tool == "release_item":
            row.update(status="next", claimed_by="")
            return _mcp({"id": row["id"], "status": "next"}, rid)
        if tool == "delegate":
            # A bound seat: registering on it claims the item. Who registered is known on
            # the next roster read, when the child's worktree is there.
            row.update(status="in_progress", claimed_by=UNREGISTERED)
            return _mcp({"delegation_id": "d1", "state": "open", "brief": {},
                         "enrolment_code": "WORKER-BOUND1" if args.get("seat") else None}, rid)
        if tool == "collision_clusters":
            rows = [{"items": [r["id"]]} for r in items.values() if r["status"] == "next"]
            return _mcp({"clusters": rows, "total": len(rows)}, rid)
        if tool == "search_items":
            wanted = args.get("status")
            return _mcp({"results": [dict(r) for r in items.values()
                                     if wanted and r["status"] == wanted]}, rid)
        if tool == "propose_allocation":
            return _mcp({"workers": 1, "reviewers": 0, "mapping": [], "rationale": "fixture"},
                        rid)
        if tool == "mint_enrolment":
            return _mcp({"enrolment_code": "WORKER-MINTED", "role": "worker", "seat_id": "s1"},
                        rid)
        if tool == "retire_wave":
            return _mcp({"seats_revoked": 0, "agents": 0}, rid)
        sweep()
        trees = sorted(p for p in workspace.glob("*") if p.is_dir() and p.name != "logs")
        for i, p in enumerate(trees):
            if p.name not in state["trees"] and p.name != "shim":
                state["trees"].append(p.name)
                for r in items.values():
                    if r["claimed_by"] == UNREGISTERED:
                        r["claimed_by"] = f"GRPH-A{i + 1}"
        return _mcp({"agents": [
            {"id": f"GRPH-A{i + 1}", "worktree": str(p), "state": "idle", "enrolled": True,
             "enrolment_id": f"seat-{i + 1}",
             "holdings": [{"id": r["id"], "status": "in_progress"} for r in items.values()
                          if r["status"] == "in_progress"
                          and r["claimed_by"] == f"GRPH-A{i + 1}"]}
            for i, p in enumerate(trees)]}, rid)

    transport = httpx.MockTransport(handler)
    return (Graphban("http://gb.invalid", KEY, allowed=PLANNER_TOOLS, transport=transport),
            Graphban("http://gb.invalid", KEY, allowed=ALLOWED_TOOLS, transport=transport))


def test_a_builder_that_exits_0_before_ci_is_not_started_again_while_ci_outlasts_its_lease(
    git_repo: Path, tmp_path: Path, scripts, state: Path, monkeypatch,
):
    """The acceptance in one run: a child commits and exits 0, CI answers four leases
    later, the claim lapses in between, and no second child is started.

    Nothing is prewritten. The drain delegates the item, the child commits and exits, the
    reap writes the wait note, the mock server sweeps the lapsed claim on every roster read,
    and CI turns green long after. The item must go to review once, with one delegation.
    """
    script = tmp_path / "commits_then_exits.py"
    script.write_text(
        "import pathlib, subprocess\n"
        "pathlib.Path('feature.py').write_text('print(1)\\n', encoding='utf-8')\n"
        "subprocess.run(['git', 'add', 'feature.py'], check=True)\n"
        "subprocess.run(['git', 'commit', '-qm', 'GRPH-1: the work'], check=True)\n",
        encoding="utf-8")
    # The migration path is why the item waits on CI. feature.py is the file the child
    # commits; the exit draft is withheld when that file is outside the declaration.
    items = {"GRPH-1": {"id": "GRPH-1", "status": "next", "claimed_by": "", "branch": "",
                        "touchpoints": [MIGRATION, "feature.py"], "evidence": []}}
    seen = {"ticks": 0, "gone_at": None, "requeued": [], "calls": [], "trees": [],
            "swept_at": []}
    events: list = []
    real_emit = sup.observe.emit
    monkeypatch.setattr(sup.observe, "emit",
                        lambda event, **kw: (events.append((event, kw)), real_emit(event, **kw))[1])
    monkeypatch.setattr(sup.propose_mod, "ci_rollup", lambda *a: ("unknown", "", ""))
    monkeypatch.setattr(until_merge, "ci_verdict", lambda *a: ("pending", "", ""))
    real_release = sup._release_held_items

    def release(wave, child, client, **kw):  # the reap: the child is gone from here on
        if seen["gone_at"] is None:
            seen["gone_at"] = seen["ticks"]
        return real_release(wave, child, client, **kw)

    monkeypatch.setattr(sup, "_release_held_items", release)

    started = time.monotonic()

    def sleep(_poll):
        seen["ticks"] += 1
        gone = seen["gone_at"]
        if gone is None:  # the child is still running: wall clock, not polls, bounds this
            assert time.monotonic() - started < 120, "the child was never reaped"
            return
        assert seen["ticks"] - gone < 200, "the drain never settled the item"
        row = items["GRPH-1"]
        if seen["ticks"] == gone + CI_TICKS:
            wait = sup.ci_wait(row)
            if wait:
                row["evidence"] += [{"kind": "url", "url": URL, "detail": "draft PR"},
                                    _ci(wait["head"], True)]

    workspace = tmp_path / "ws"
    planner, supervisor = _ledger_server(workspace, items, seen)
    factory = make_launch_factory("fake", [str(scripts["python"]), str(script)])

    result = run(git_repo, factory, planner, supervisor, api_key="k",
                 server="http://gb.invalid", adapter="fake", state=state, workspace=workspace,
                 poll=0, sleep=sleep, empty_ticks=1)

    calls = seen["calls"]
    assert seen["gone_at"] is not None, "the child was never reaped"
    assert seen["ticks"] >= seen["gone_at"] + CI_TICKS > seen["gone_at"] + LEASE_TICKS
    lapsed = seen["gone_at"] + LEASE_TICKS
    assert [t for t in seen["swept_at"] if lapsed <= t < seen["gone_at"] + CI_TICKS], (
        "no sweep ran between the lapse and CI's answer, so nothing was put to the test")
    assert seen["requeued"] == [], "the lapsed claim was requeued while CI was out"
    assert len([1 for t, _ in calls if t == "delegate"]) == 1, "a second child was started"
    assert len(result.wave.spawned) == 1
    assert not [a for t, a in calls if t == "release_item"]
    waits = [kw for event, kw in events if event == "ci_wait"]
    assert [w["item"] for w in waits] == ["GRPH-1"]
    moved = [a for t, a in calls if t == "update_item" and a.get("status") == "review"]
    assert len(moved) == 1 and waits[0]["commit"][:12] in moved[0]["evidence"][0]["detail"]
    assert items["GRPH-1"]["status"] == "review"
