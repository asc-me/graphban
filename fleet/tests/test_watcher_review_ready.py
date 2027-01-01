"""`gbfleet until --on review-ready` (GRPH-P115 D1)."""
from __future__ import annotations

import os
from typing import ClassVar

import pytest

from gbfleet import watcher
from gbfleet.client import NotPermitted, ObservationRefused, ToolFailed


class FakeView:
    def __init__(self, rows, scopes=()):
        self.rows, self.scopes = rows, set(scopes)

    def reviews(self):
        return self.rows

    def drain_scopes(self):
        return self.scopes


def _row(iid="GRPH-1", **kw):
    return {"id": iid, "prd_id": "GRPH-P1", "built_by": "A", "builder_vendor": "xai",
            "builder_model": "", **kw}


def _run(view, tmp_path, minted, started, logs, adapter="claude", model="sonnet"):
    def mint(row):
        minted.append(row["id"])
        return "CODE"

    def start(item, code):
        started.append((item, code))
        (tmp_path / f"review-{item}.pid").write_text(str(os.getpid()))

    return watcher.review_cycle(view, adapter=adapter, model=model, directory=tmp_path,
                                mint=mint, start=start, log=logs.append)


def test_one_review_item_mints_one_seat_and_spawns_one_child(tmp_path):
    minted, started, logs = [], [], []
    assert _run(FakeView([_row()]), tmp_path, minted, started, logs) == ["GRPH-1"]
    assert minted == ["GRPH-1"] and started == [("GRPH-1", "CODE")]
    assert _run(FakeView([_row()]), tmp_path, minted, started, logs) == []
    assert len(minted) == 1


def test_live_drain_for_the_prd_is_skipped_and_logged(tmp_path):
    minted, started, logs = [], [], []
    assert _run(FakeView([_row()], scopes={"GRPH-P1"}), tmp_path, minted, started, logs) == []
    assert minted == [] and any("has a live drain" in line for line in logs)


def test_item_built_by_own_adapter_and_model_is_skipped_and_logged(tmp_path):
    minted, started, logs = [], [], []
    row = _row(builder_vendor="anthropic", builder_model="sonnet")
    assert _run(FakeView([row]), tmp_path, minted, started, logs) == []
    assert minted == [] and any("own adapter and model" in line for line in logs)


def test_held_item_is_skipped_and_longest_in_review_goes_first(tmp_path):
    minted, started, logs = [], [], []
    rows = [_row("B", in_review_since=20), _row("A", in_review_since=10),
            _row("H", review_claimed_by="X")]
    assert _run(FakeView(rows), tmp_path, minted, started, logs) == ["A"]
    assert any("H skipped: a reviewer holds it" in line for line in logs)


# ---- against the real reply shapes (the GRPH-2284 bounce) ---------------------------------------
#
# `ServerItem` is what `items.item_dict` renders for a review row; `RosterAgent` is a
# `list_agents` row as `fleet_status(view="full")` returns it. No hand-built builder_* keys.

def _item(iid, *, prd="GRPH-P1", line=None, built_by="ag-builder", **extra):
    return {"id": iid, "project_id": "p", "title": iid, "status": "review", "tags": [],
            "touchpoints": [], "effort": 0, "assignee": built_by, "claimed_by": built_by,
            "claimed_at": 1, "review_claimed_by": None, "prd_id": prd, "line_id": line,
            "prd_section": None, "fidelity": "low", "kind": "feature", "evidence": [],
            "built_by": built_by, "reviewed_by": None, **extra}


def _agent(aid, *, state="active", retired=False, **caps):
    return {"id": aid, "key": f"K-{aid}", "label": aid, "active_role": "worker",
            "state": state, "capabilities": caps, "credential": "gb_sk_x",
            "enrolled": True, "enrolment_id": "e", **({"retired": True} if retired else {})}


class FakeClient:
    def __init__(self, items, agents):
        self.items, self.agents, self.calls = items, agents, []

    def call(self, tool, **kw):
        self.calls.append((tool, kw))
        if tool == "search_items":
            assert kw.get("status") == "review"
            return {"results": self.items, "total": len(self.items), "fields": "full"}
        if tool == "fleet_status":
            view = kw.get("view", "lean")
            # The server drops `capabilities` from lean and live; only full carries them.
            agents = [a if view == "full" else {k: v for k, v in a.items() if k != "capabilities"}
                      for a in self.agents]
            if view == "live":
                agents = [a for a in agents if a["state"] not in ("offline", "quarantined")]
            return {"agents": agents, "view": view}
        raise AssertionError(tool)


def _real(items, agents, tmp_path, adapter="claude", model="sonnet"):
    minted, started, logs = [], [], []
    view = watcher.ReviewServerView(FakeClient(items, agents))
    got = _run(view, tmp_path, minted, started, logs, adapter=adapter, model=model)
    return got, logs


def test_real_shape_builder_on_own_vendor_and_model_is_skipped(tmp_path):
    # The builder is offline by the time its item is in review; it registered `anthropic`.
    agents = [_agent("ag-builder", state="offline", vendor="anthropic", model="sonnet")]
    got, logs = _real([_item("GRPH-1")], agents, tmp_path, adapter="claude", model="sonnet")
    assert got == [] and any("own adapter and model" in line for line in logs)


def test_real_shape_builder_on_another_vendor_or_model_is_reviewed(tmp_path):
    agents = [_agent("ag-builder", state="offline", vendor="xai", model="grok-4.7")]
    assert _real([_item("GRPH-1")], agents, tmp_path)[0] == ["GRPH-1"]
    agents = [_agent("ag-builder", vendor="anthropic", model="opus")]
    (tmp_path / "b").mkdir()
    assert _real([_item("GRPH-1")], agents, tmp_path / "b")[0] == ["GRPH-1"]


def test_real_shape_model_aliases_count_as_same_and_unknown_models_do_not(tmp_path):
    agents = [_agent("ag-builder", vendor="anthropic", model="claude-sonnet-5-5")]
    assert _real([_item("GRPH-1")], agents, tmp_path)[0] == []
    # An unknown model is not the same model (GRPH-2360): started, and the gap is logged.
    agents = [_agent("ag-builder", vendor="anthropic")]  # builder declared no model
    (tmp_path / "b").mkdir()
    got, logs = _real([_item("GRPH-1")], agents, tmp_path / "b")
    assert got == ["GRPH-1"] and any("the builder named no model" in line for line in logs)
    agents = [_agent("ag-builder", vendor="anthropic", model="opus")]  # watcher names none
    (tmp_path / "c").mkdir()
    got, logs = _real([_item("GRPH-1")], agents, tmp_path / "c", model="")
    assert got == ["GRPH-1"] and any("this watcher named no model" in line for line in logs)


def test_real_shape_service_prd_drain_is_skipped(tmp_path):
    agents = [_agent("ag-builder", vendor="xai"),
              _agent("ag-svc", drain={"service": "s", "every": 60, "prd": "GRPH-P1"})]
    got, logs = _real([_item("GRPH-1")], agents, tmp_path)
    assert got == [] and any("PRD GRPH-P1 has a live drain" in line for line in logs)


def test_real_shape_one_off_prd_drain_declares_scope_and_is_skipped(tmp_path):
    from gbfleet.until import registration_capabilities, run_scope

    caps = registration_capabilities(None, host="box", scope=run_scope("GRPH-P1", None))
    assert "drain" not in caps  # a one-off still promises no restart
    agents = [_agent("ag-builder", vendor="xai"), _agent("ag-oneoff", **caps)]
    got, logs = _real([_item("GRPH-1")], agents, tmp_path)
    assert got == [] and any("has a live drain" in line for line in logs)


def test_real_shape_line_drain_skips_line_items_only(tmp_path):
    from gbfleet.until import registration_capabilities, run_scope

    caps = registration_capabilities(None, host="box", scope=run_scope(None, ""))
    agents = [_agent("ag-builder", vendor="xai"), _agent("ag-line", **caps)]
    items = [_item("GRPH-1", prd=None, line="GRPH-L1"), _item("GRPH-2")]
    got, logs = _real(items, agents, tmp_path)
    assert got == ["GRPH-2"]
    assert any("GRPH-1 skipped: line GRPH-L1 has a live drain" in line for line in logs)


def test_real_shape_dead_drain_leaves_its_items_to_the_watcher(tmp_path):
    agents = [_agent("ag-builder", vendor="xai"),
              _agent("ag-dead", state="offline", scope={"prd": "GRPH-P1"}),
              _agent("ag-gone", retired=True, scope={"prd": "GRPH-P1"})]
    assert _real([_item("GRPH-1")], agents, tmp_path)[0] == ["GRPH-1"]


# ---- a drain between its service runs (GRPH-2378) ------------------------------------------------

_NOW = 1_800_000_000.0


def _iso(epoch: float) -> str:
    from datetime import UTC, datetime

    return datetime.fromtimestamp(epoch, tz=UTC).isoformat()


def _gap(items, agents, tmp_path):
    minted, started, logs = [], [], []
    view = watcher.ReviewServerView(FakeClient(items, agents), now=lambda: _NOW)
    return _run(view, tmp_path, minted, started, logs), logs


def _line_drain(aid, ago, **extra):
    from gbfleet.until import registration_capabilities, run_scope

    caps = registration_capabilities({"service": "drain", "every": 300, "prd": None},
                                     host="box", scope=run_scope(None, ""))
    return {**_agent(aid, state="offline", **caps), "last_seen_at": _iso(_NOW - ago), **extra}


def test_line_drain_between_service_runs_still_covers_its_line(tmp_path):
    # The drain service's run exited idle 200s ago; launchd starts the next at 300s.
    agents = [_agent("ag-builder", vendor="xai"), _line_drain("ag-line", 200)]
    items = [_item("GRPH-1", prd=None, line="GRPH-L1"), _item("GRPH-2")]
    got, logs = _gap(items, agents, tmp_path)
    assert got == ["GRPH-2"]
    assert any("GRPH-1 skipped: line GRPH-L1 has a live drain" in line for line in logs)


def test_line_drain_absent_past_the_grace_window_no_longer_covers(tmp_path):
    ago = watcher.drain_grace({"drain": {"every": 300}}) + 1
    agents = [_agent("ag-builder", vendor="xai"), _line_drain("ag-line", ago)]
    got, _ = _gap([_item("GRPH-1", prd=None, line="GRPH-L1")], agents, tmp_path)
    assert got == ["GRPH-1"]


def test_dismissed_drain_covers_nothing_even_inside_the_window(tmp_path):
    agents = [_agent("ag-builder", vendor="xai"),
              _line_drain("ag-line", 10, retired=True, dismissed=True)]
    got, _ = _gap([_item("GRPH-1", prd=None, line="GRPH-L1")], agents, tmp_path)
    assert got == ["GRPH-1"]


def test_prd_drain_between_runs_covers_then_lapses(tmp_path):
    def prd_drain(ago):
        return {**_agent("ag-svc", state="offline",
                         drain={"service": "s", "every": 60, "prd": "GRPH-P1"},
                         scope={"prd": "GRPH-P1"}),
                "last_seen_at": _iso(_NOW - ago)}

    grace = watcher.drain_grace({"drain": {"every": 60}})
    assert grace == 60 + watcher.DRAIN_GAP_SLACK
    got, logs = _gap([_item("GRPH-1")], [_agent("ag-builder", vendor="xai"),
                                         prd_drain(grace - 5)], tmp_path)
    assert got == [] and any("PRD GRPH-P1 has a live drain" in line for line in logs)
    (tmp_path / "b").mkdir()
    got, _ = _gap([_item("GRPH-1")], [_agent("ag-builder", vendor="xai"),
                                      prd_drain(grace + 5)], tmp_path / "b")
    assert got == ["GRPH-1"]


def test_drain_with_no_recorded_interval_uses_the_service_default():
    from gbfleet.service import RESTART_SEC

    assert watcher.drain_grace({"scope": {"prd": "GRPH-P1"}}) == RESTART_SEC + \
        watcher.DRAIN_GAP_SLACK
    assert watcher.drain_grace({"drain": {"every": "x"}}) == RESTART_SEC + \
        watcher.DRAIN_GAP_SLACK


def test_real_shape_needs_person_is_skipped(tmp_path):
    agents = [_agent("ag-builder", vendor="xai")]
    items = [_item("GRPH-1", review_needs_person="two reviewers said NOT YET")]
    got, logs = _real(items, agents, tmp_path)
    assert got == [] and any("waiting on a person" in line for line in logs)


def test_a_saved_review_pass_waits_for_ci_then_the_original_reviewer(tmp_path):
    from gbfleet import until_review

    agents = [_agent("ag-builder", vendor="xai")]
    wait = {"state": "waiting", "reviewer": "ag-review", "head": "f" * 40}
    items = [_item("GRPH-1", review_wait=wait)]
    got, logs = _real(items, agents, tmp_path)
    assert got == [] and any("ag-review" in line and "suite_green" in line for line in logs)
    assert not any("waiting on a person" in line or "NOT YET" in line for line in logs)
    assert until_review.review_hold_withheld(items[0])
    line = until_review.ci_held_line(items[0])
    assert until_review.CI_HELD_MARK in line and "suite_green" in line and "NOT YET" not in line
    wait["state"] = "resume"
    got, logs = _real(items, agents, tmp_path)
    assert got == [] and any("original reviewer" in line for line in logs)
    wait["state"] = "ready"  # original unavailable, server will accept a replacement
    assert not until_review.review_hold_withheld(items[0])
    assert _real(items, agents, tmp_path)[0] == ["GRPH-1"]


def test_real_shape_lapsed_review_hold_is_taken(tmp_path):
    agents = [_agent("ag-builder", vendor="xai")]
    items = [_item("GRPH-1", review_claimed_by=None, review_claim_lapse="holder offline")]
    assert _real(items, agents, tmp_path)[0] == ["GRPH-1"]


def test_view_reads_the_full_roster_once_per_cycle(tmp_path):
    client = FakeClient([_item("GRPH-1")], [_agent("ag-builder", vendor="xai")])
    view = watcher.ReviewServerView(client)
    _run(view, tmp_path, [], [], [])
    rosters = [kw for tool, kw in client.calls if tool == "fleet_status"]
    assert rosters == [{"view": "full"}]


def test_run_scope():
    from gbfleet.until import run_scope

    assert run_scope("GRPH-P1", None) == {"prd": "GRPH-P1"}
    assert run_scope(None, "GRPH-L1") == {"line": "GRPH-L1"}
    assert run_scope(None, "") == {"line": "*"}
    assert run_scope(None, None) is None


# ---- the minter and the seat's reach (the second GRPH-2284 bounce) ------------------------------

class MintServer(FakeClient):
    """FakeClient plus `register_agent` and a `mint_enrolment` that refuses an unregistered
    minter the way backend/app/mcp_server.py does (GRPH-1039)."""

    def __init__(self, items=(), agents=(), off=()):
        super().__init__(list(items), list(agents))
        self.registered: set[str] = set()
        self.off = list(off)

    def call(self, tool, **kw):
        if tool == "register_agent":
            self.calls.append((tool, kw))
            aid = f"GRPH-W{len(self.registered) + 1}"
            self.registered.add(aid)
            return {"agent_id": aid, "active_role": "planner", "tools_off_limits": self.off}
        if tool == "mint_enrolment":
            self.calls.append((tool, kw))
            if kw.get("agent_id") not in self.registered:
                from gbfleet.client import ToolFailed
                raise ToolFailed("mint_enrolment", "validation", "unregistered planner")
            return {"enrolment_code": f"WORKER-{len(self.calls)}", "review_only": True}
        return super().call(tool, **kw)


def test_minter_registers_once_as_a_planner_then_mints_through_that_agent():
    server = MintServer()
    mint = watcher.Minter(server, label="gbfleet until --on review-ready (claude)",
                          worktree="/repo")
    assert mint(_item("GRPH-1")).startswith("WORKER-")
    assert mint(_item("GRPH-2", prd=None, line="GRPH-L1")).startswith("WORKER-")
    regs = [kw for tool, kw in server.calls if tool == "register_agent"]
    assert len(regs) == 1
    assert regs[0]["label"] == "gbfleet until --on review-ready (claude)"
    assert regs[0]["role_hint"] == "planner"
    assert regs[0]["worktree"] == "/repo"
    assert regs[0]["capabilities"]["review_keys"] is True
    mints = [kw for tool, kw in server.calls if tool == "mint_enrolment"]
    assert mints == [
        {"agent_id": "GRPH-W1", "role": "worker", "review_only": True,
         "wave": "watch-review-ready-GRPH-1", "scope": "GRPH-P1"},
        {"agent_id": "GRPH-W1", "role": "worker", "review_only": True,
         "wave": "watch-review-ready-GRPH-2", "line": "GRPH-L1"},
    ]


def test_minter_refuses_a_key_that_cannot_mint():
    import pytest
    from gbfleet.client import ToolFailed

    with pytest.raises(ToolFailed, match="planner credential"):
        watcher.Minter(MintServer(off=["mint_enrolment"]), label="w")(_item("GRPH-1"))


def test_real_cycle_through_the_real_minter_starts_a_scoped_child(tmp_path):
    server = MintServer([_item("GRPH-1")], [_agent("ag-builder", vendor="xai")])
    started, logs = [], []

    def start(item, code):
        started.append((item, code))
        (tmp_path / f"review-{item}.pid").write_text(str(os.getpid()))

    got = watcher.review_cycle(watcher.ReviewServerView(server), adapter="claude",
                               model="sonnet", directory=tmp_path,
                               mint=watcher.Minter(server, label="w"), start=start,
                               log=logs.append)
    assert got == ["GRPH-1"] and len(started) == 1
    tools = [tool for tool, _ in server.calls]
    assert tools.index("register_agent") < tools.index("mint_enrolment")
    assert any("scoped to PRD GRPH-P1" in line for line in logs)


def test_a_seat_whose_prd_holds_an_own_harness_item_is_not_minted(tmp_path):
    agents = [_agent("ag-x", vendor="xai"), _agent("ag-me", vendor="anthropic", model="sonnet")]
    items = [_item("GRPH-1", built_by="ag-x"), _item("GRPH-2", built_by="ag-me"),
             _item("GRPH-3", prd="GRPH-P2", built_by="ag-x")]
    got, logs = _real(items, agents, tmp_path)
    assert got == ["GRPH-3"]
    assert any("GRPH-1 skipped: a seat for PRD GRPH-P1 could also claim GRPH-2" in line
               for line in logs)


def test_a_line_seat_is_refused_only_by_refused_rows_on_that_line(tmp_path):
    agents = [_agent("ag-x", vendor="xai"), _agent("ag-me", vendor="anthropic", model="sonnet")]
    items = [_item("GRPH-1", prd=None, line="GRPH-L1", built_by="ag-x"),
             _item("GRPH-2", prd=None, line="GRPH-L1", built_by="ag-me")]
    got, logs = _real(items, agents, tmp_path)
    assert got == [] and any("a seat for line GRPH-L1 could also claim GRPH-2" in line
                             for line in logs)
    items[1]["line_id"] = None
    items[1]["prd_id"] = "GRPH-P9"
    (tmp_path / "b").mkdir()
    assert _real(items, agents, tmp_path / "b")[0] == ["GRPH-1"]


def test_an_unscoped_seat_needs_no_refused_row_anywhere(tmp_path):
    agents = [_agent("ag-x", vendor="xai"),
              _agent("ag-svc", drain={"service": "s", "every": 60, "prd": "GRPH-P1"})]
    items = [_item("GRPH-1", prd=None, built_by="ag-x"), _item("GRPH-2", built_by="ag-x")]
    got, logs = _real(items, agents, tmp_path)
    assert got == [] and any(
        "a seat for the whole project could also claim GRPH-2 (PRD GRPH-P1 has a live drain)"
        in line for line in logs)
    (tmp_path / "b").mkdir()
    assert _real(items[:1], agents, tmp_path / "b")[0] == ["GRPH-1"]


def test_seat_scope():
    assert watcher.seat_scope({"prd_id": "GRPH-P1", "line_id": None}) == {"scope": "GRPH-P1"}
    assert watcher.seat_scope({"prd_id": None, "line_id": "GRPH-L1"}) == {"line": "GRPH-L1"}
    assert watcher.seat_scope({"prd_id": None, "line_id": None}) == {}


# ---- launching the child with the model it was compared on (the third GRPH-2284 bounce) ---------

def _resolving(monkeypatch, seen):
    from pathlib import Path

    from gbfleet import adapters, cli

    def fake(name, **kw):
        seen.append((name, kw.get("model", "")))
        if name not in adapters.ADAPTERS:
            raise adapters.UnknownAdapter(f"no adapter named {name!r}")
        return adapters.Resolved(adapter=adapters.ADAPTERS[name], binary=Path("/bin/true"),
                                 version="9.9.9")

    monkeypatch.setattr(adapters, "resolve", fake)
    monkeypatch.setattr(cli, "resolve", fake)


def test_vendor_colon_model_gives_a_child_argv_gbfleet_up_accepts(monkeypatch):
    from gbfleet import cli

    seen = []
    _resolving(monkeypatch, seen)
    vendor, model, up_args = watcher.reviewer_up_args(
        "claude:sonnet", repo="/repo", server="https://s", project="agentledger")
    assert (vendor, model) == ("claude", "sonnet")
    args = cli.build_parser().parse_args(["up", *up_args, "--seats-file", "/x.seats",
                                          "--wave", "review-GRPH-1", "--max-workers", "1"])
    assert (args.adapter, args.model, args.project) == ("claude", "sonnet", "agentledger")
    # The exact factory `gbfleet up` builds from those args resolves, with the model.
    seen.clear()
    cli.make_adapter_factory(args.adapter, args.binary, args.model)
    assert seen == [("claude", "sonnet")]


def test_bare_vendor_sends_no_model_flag(monkeypatch):
    _resolving(monkeypatch, [])
    _, model, up_args = watcher.reviewer_up_args("claude", repo="/r", server="https://s")
    assert model == "" and "--model" not in up_args and "--project" not in up_args


def test_an_adapter_that_cannot_launch_refuses_at_watcher_start(monkeypatch, tmp_path, capsys):
    from gbfleet import cli

    _resolving(monkeypatch, [])
    monkeypatch.setenv(cli.API_KEY_ENV, "k")
    monkeypatch.setattr(cli.watcher_mod, "state_dir", lambda name: tmp_path)
    minted = []
    monkeypatch.setattr(cli.watcher_mod.Minter, "__call__",
                        lambda self, row: minted.append(row) or "CODE")
    rc = cli.main(["until", "--on", "review-ready", "--cap", "1000", "--server", "http://127.0.0.1:9",
                   "--adapter", "nosuchvendor:sonnet", "--repo", str(tmp_path)])
    assert rc == 2 and minted == []
    assert "nosuchvendor" in capsys.readouterr().err


class _Proc:
    def __init__(self, code):
        self.code = code

    def poll(self):
        return self.code


def test_a_child_that_dies_at_once_gets_no_fresh_seat_next_cycle(tmp_path):
    view = FakeView([_row()])
    minted, logs = [], []

    def mint(row):
        minted.append(row["id"])
        return "CODE"

    def start(item, code):
        (tmp_path / f"review-{item}.pid").write_text("999999999")  # dead pid
        return _Proc(2)

    # First service run: mints, the child exits 2 at once, the process returns.
    watcher.watch_reviews(view, adapter="claude", model="sonnet", directory=tmp_path,
                          mint=mint, start=start, every=1, log=logs.append,
                          sleep=lambda s: None)
    assert minted == ["GRPH-1"]
    assert any("reviewer exited 2" in line and "no new seat" in line for line in logs)
    # The service restarts it: no second seat, and the log says why.
    watcher.watch_reviews(view, adapter="claude", model="sonnet", directory=tmp_path,
                          mint=mint, start=start, every=1, log=logs.append,
                          sleep=lambda s: None)
    assert minted == ["GRPH-1"]
    assert any("failed to launch" in line for line in logs)


def test_the_backoff_lapses_and_a_clean_exit_clears_it(tmp_path):
    logs = []
    watcher.note_exit(tmp_path, "GRPH-1", 2, 1.0, logs.append, now=1000.0)
    assert watcher.launch_failed_recently(tmp_path, "GRPH-1", now=1001.0) > 0
    assert watcher.launch_failed_recently(
        tmp_path, "GRPH-1", now=1000.0 + watcher.RELAUNCH_BACKOFF_SEC + 1) == 0
    watcher.note_exit(tmp_path, "GRPH-1", 0, 5.0, logs.append)
    assert watcher.launch_failed_recently(tmp_path, "GRPH-1") == 0
    # A long run that then fails is a review that ran, not a launch failure.
    watcher.note_exit(tmp_path, "GRPH-2", 1, watcher.EARLY_EXIT_SEC + 1, logs.append)
    assert watcher.launch_failed_recently(tmp_path, "GRPH-2") == 0


@pytest.fixture(autouse=True)
def _adapters_report_tokens(monkeypatch):
    """These tests are about what a watcher starts; the cap's adapter check has its own tests
    (test_watcher_spend_cap.py)."""
    # `cli` binds `reports_tokens` when it is imported. Import it before the patch, or it keeps the
    # stand-in for the rest of the process.
    from gbfleet import adapters, cli  # noqa: F401
    monkeypatch.setattr(adapters, "reports_tokens", lambda name: True)


def test_a_cycle_with_nothing_in_review_logs_a_summary(tmp_path):
    """GRPH-2311: an empty cycle is not silent."""
    minted, started, logs = [], [], []
    assert _run(FakeView([]), tmp_path, minted, started, logs) == []
    assert logs == ["watcher: review-ready cycle read 0 review items, skipped 0, started 0"]


def test_a_cycle_that_starts_one_child_says_so_in_its_summary(tmp_path):
    minted, started, logs = [], [], []
    assert _run(FakeView([_row()]), tmp_path, minted, started, logs) == ["GRPH-1"]
    assert logs[-1] == "watcher: review-ready cycle read 1 review item, skipped 0, started 1"


def test_the_summary_counts_skipped_rows(tmp_path):
    minted, started, logs = [], [], []
    row = _row(builder_vendor="anthropic", builder_model="sonnet")
    assert _run(FakeView([row]), tmp_path, minted, started, logs) == []
    assert logs[-1] == "watcher: review-ready cycle read 1 review item, skipped 1, started 0"


# ---- `--merge` (GRPH-2359) ----------------------------------------------------------------------

def _merge_run(tmp_path, forge_head, *, merge, monkeypatch, allowed=None, logs=None,
               green=None, on_sleep=None):
    """One review item, one child that signs it off at REVIEWED, one fake ledger and forge.

    `allowed` defaults to the allowlist the CLI really gives the watcher's merger, so a tool
    the CLI forgets is a refusal here too, as it would be in production. `green` is the
    commit CI attested (REVIEWED unless given); `on_sleep(n, forge, ledger)` runs at the
    watcher's n-th sleep, and the review row is listed only while the item is in review."""
    from pathlib import Path

    from gbfleet import cli
    from gbfleet import propose as propose_mod
    from gbfleet.supervisor import Merger, Wave
    from tests.test_merge_after_sign_off import _Ledger, _done_item, _only_gh
    from tests.test_propose import REVIEWED, _Forge

    forge = _Forge(draft=False, head=forge_head)
    monkeypatch.setattr(propose_mod, "find", lambda: "/usr/bin/gh")
    monkeypatch.setattr(propose_mod.subprocess, "run", _only_gh(forge))
    ledger = _Ledger({"GRPH-1": _done_item("GRPH-1", status="review",
                                           green=green or REVIEWED)},
                     allowed=cli.REVIEW_MERGE_TOOLS if allowed is None else allowed)
    merger = Merger(Path("/tmp/does-not-matter"), ledger, enabled=True, discover=False)
    logs = [] if logs is None else logs

    class Child:
        def poll(self):
            ledger.items["GRPH-1"]["status"] = "done"  # the reviewer signed off
            return 0

    def start(item, code):
        (tmp_path / f"review-{item}.pid").write_text("999999999")
        return Child()

    ticks = []

    def sleep(_s):
        ticks.append(1)
        assert len(ticks) < 20, "the watcher never returned"
        if on_sleep is not None:
            on_sleep(len(ticks), forge, ledger)

    class View(FakeView):
        def reviews(self):
            return self.rows if ledger.items["GRPH-1"]["status"] == "review" else []

    hooks = (watcher.merge_hooks(merger, Wave(), directory=tmp_path, log=logs.append,
                                 agent_id=lambda: "W")
             if merge else {})
    watcher.watch_reviews(View([_row()]), adapter="claude", model="sonnet",
                          directory=tmp_path, mint=lambda row: "CODE", start=start,
                          every=1, log=logs.append, sleep=sleep, **hooks)
    return forge, ledger


def test_merge_merges_what_the_watchers_child_signed_off_at_the_pr_head(tmp_path, monkeypatch):
    from tests.test_propose import MERGE_OID, REVIEWED
    forge, ledger = _merge_run(tmp_path, REVIEWED, merge=True, monkeypatch=monkeypatch)
    merges = [c for c in forge.calls if c[1:3] == ["pr", "merge"]]
    assert len(merges) == 1
    # Pinned to the signed-off commit: `gh` refuses if the head moved after the check.
    assert merges[0][merges[0].index("--match-head-commit") + 1] == REVIEWED
    receipt = ledger.wrote("update_item")[0]["evidence"][0]
    assert receipt["kind"] == "url" and receipt["commit"] == MERGE_OID


def test_the_watcher_stays_up_for_a_merge_waiting_on_ci_and_merges_once_it_attests(
        tmp_path, monkeypatch):
    """Signed off at REVIEWED while CI has attested only another commit: no reviewer is left
    running, and the watcher must not exit — nothing else owns this merge. It asks again each
    cycle, merges nothing until `suite_green` names REVIEWED, then merges and records it."""
    from gbfleet import supervisor
    from tests.test_merge_after_sign_off import _att
    from tests.test_propose import MERGE_OID, REVIEWED
    monkeypatch.setattr(supervisor, "MERGE_RECHECK_S", 0.0)
    before: list[list[str]] = []

    def on_sleep(n, forge, ledger):
        if n == 3:
            before.append(list(forge.verbs()))
            ledger.items["GRPH-1"]["evidence"].append(
                _att("github-actions", REVIEWED, ("suite_green", True)))

    forge, ledger = _merge_run(tmp_path, REVIEWED, merge=True, monkeypatch=monkeypatch,
                               green="c" * 40, on_sleep=on_sleep)
    assert before, "the watcher exited with a merge still waiting on CI"
    assert "pr merge" not in before[0], "merged before CI attested the sign-off"
    assert "pr merge" in forge.verbs()
    receipts = [e for w in ledger.wrote("update_item") for e in w.get("evidence") or []
                if e.get("kind") == "url"]
    assert [r["commit"] for r in receipts] == [MERGE_OID]
    assert ledger.wrote("bounce") == []


def test_merge_does_not_merge_a_sign_off_at_another_commit(tmp_path, monkeypatch):
    """With the CLI's own allowlist: the bounce goes out as the watcher's agent."""
    forge, ledger = _merge_run(tmp_path, "b" * 40, merge=True, monkeypatch=monkeypatch)
    assert "pr merge" not in forge.verbs()
    bounces = ledger.wrote("bounce")
    assert len(bounces) == 1 and bounces[0]["agent_id"] == "W"


def test_a_refused_bounce_blocks_the_item_logs_it_and_the_watcher_returns(tmp_path, monkeypatch):
    """The bounced build's wiring: an allowlist with no `bounce`. The item is not left done
    with its PR open and the loop does not wait on it for ever."""
    from gbfleet import cli
    logs: list[str] = []
    forge, ledger = _merge_run(tmp_path, "b" * 40, merge=True, monkeypatch=monkeypatch,
                               allowed=cli.SPAWN_READS | cli.MERGE_TOOLS, logs=logs)
    assert "pr merge" not in forge.verbs() and ledger.wrote("bounce") == []
    assert [w.get("status") for w in ledger.wrote("update_item")] == ["blocked"]
    assert any(line.startswith("watcher: merge GRPH-1:") and "blocked instead" in line
               for line in logs)


def test_a_disabled_merger_is_said_once_and_does_not_hold_the_watcher(tmp_path, monkeypatch):
    from gbfleet import cli
    logs: list[str] = []
    _merge_run(tmp_path, "a" * 40, merge=True, monkeypatch=monkeypatch,
               allowed=cli.SPAWN_READS, logs=logs)
    assert len([line for line in logs if line.startswith("watcher: merge stopped:")]) == 1


def test_without_merge_the_watcher_merges_nothing(tmp_path, monkeypatch):
    forge, ledger = _merge_run(tmp_path, "a" * 40, merge=False, monkeypatch=monkeypatch)
    assert forge.calls == [] and ledger.wrote("update_item") == []
    # GRPH-2376: nor does it leave a merge record for a later `--merge` watcher to act on.
    assert list(tmp_path.glob("*.merge")) == []


def test_a_finished_merge_clears_its_record(tmp_path, monkeypatch):
    from tests.test_propose import REVIEWED
    forge, _ledger = _merge_run(tmp_path, REVIEWED, merge=True, monkeypatch=monkeypatch)
    assert "pr merge" in forge.verbs()
    assert watcher.recorded_merges(tmp_path) == []


# ---- the hand-over survives a watcher restart (GRPH-2376) ---------------------------------------

class _Killed(Exception):
    """The watcher process ending mid-loop: a service restart, a reboot, a crash."""


def _restart_rig(monkeypatch, *, status="review", green=None):
    """One fake ledger and forge shared by successive watcher PROCESSES. Each `run` builds a
    fresh `Merger` (empty `watching`) as a new process would; only `directory` carries over."""
    from pathlib import Path

    from gbfleet import cli
    from gbfleet import propose as propose_mod
    from gbfleet import supervisor
    from gbfleet.supervisor import Merger, Wave
    from tests.test_merge_after_sign_off import _Ledger, _done_item, _only_gh
    from tests.test_propose import REVIEWED, _Forge

    monkeypatch.setattr(supervisor, "MERGE_RECHECK_S", 0.0)
    forge = _Forge(draft=False, head=REVIEWED)
    monkeypatch.setattr(propose_mod, "find", lambda: "/usr/bin/gh")
    monkeypatch.setattr(propose_mod.subprocess, "run", _only_gh(forge))
    ledger = _Ledger({"GRPH-1": _done_item("GRPH-1", status=status, green=green or REVIEWED)},
                     allowed=cli.REVIEW_MERGE_TOOLS)

    class View(FakeView):
        def reviews(self):
            return self.rows if ledger.items["GRPH-1"]["status"] == "review" else []

    def run(directory, *, start, on_sleep=lambda n: None, merge=True, logs=None):
        merger = Merger(Path("/tmp/does-not-matter"), ledger, enabled=True, discover=False)
        logs = [] if logs is None else logs
        ticks = []

        def sleep(_s):
            ticks.append(1)
            assert len(ticks) < 20, "the watcher never returned"
            on_sleep(len(ticks))

        hooks = (watcher.merge_hooks(merger, Wave(), directory=directory, log=logs.append,
                                     agent_id=lambda: "W") if merge else {})
        watcher.watch_reviews(View([_row()]), adapter="claude", model="sonnet",
                              directory=directory, mint=lambda row: "CODE", start=start,
                              every=1, log=logs.append, sleep=sleep, **hooks)
        return logs

    return forge, ledger, run


def _receipts(ledger):
    return [e for w in ledger.wrote("update_item") for e in w.get("evidence") or []
            if e.get("kind") == "url"]


def _never_start(item, code):
    raise AssertionError(f"started a second reviewer for {item}")


def test_a_restarted_watcher_merges_what_the_last_ones_reviewer_signed_off(tmp_path, monkeypatch):
    """The first watcher's reviewer signs off at REVIEWED while CI has attested another commit;
    the process ends with the merge waiting. A second process — fresh merger, same directory —
    merges it pinned to REVIEWED once CI attests REVIEWED, and records the receipt."""
    from tests.test_merge_after_sign_off import _att
    from tests.test_propose import MERGE_OID, REVIEWED
    forge, ledger, run = _restart_rig(monkeypatch, green="c" * 40)

    class Child:
        def poll(self):
            ledger.items["GRPH-1"]["status"] = "done"
            return 0

    def start(item, code):
        (tmp_path / f"review-{item}.pid").write_text("999999999")
        return Child()

    def die(_n):
        raise _Killed

    with pytest.raises(_Killed):
        run(tmp_path, start=start, on_sleep=die)
    assert "pr merge" not in forge.verbs() and _receipts(ledger) == []
    assert watcher.recorded_merges(tmp_path) == ["GRPH-1"]

    ledger.items["GRPH-1"]["evidence"].append(
        _att("github-actions", REVIEWED, ("suite_green", True)))
    run(tmp_path, start=_never_start)
    merges = [c for c in forge.calls if c[1:3] == ["pr", "merge"]]
    assert len(merges) == 1
    assert merges[0][merges[0].index("--match-head-commit") + 1] == REVIEWED
    assert [r["commit"] for r in _receipts(ledger)] == [MERGE_OID]
    assert watcher.recorded_merges(tmp_path) == []


def test_a_reviewer_that_outlives_its_watcher_is_merged_by_the_next_one(tmp_path, monkeypatch):
    """The first watcher ends while its reviewer still runs. The next one does not start a
    second reviewer, stays up while that one runs without asking the merger about an item
    still in review, and merges once it has signed off and exited."""
    from tests.test_propose import MERGE_OID, REVIEWED
    forge, ledger, run = _restart_rig(monkeypatch)
    pidfile = tmp_path / "review-GRPH-1.pid"

    class Running:
        def poll(self):
            return None

    def start(item, code):
        pidfile.write_text(str(os.getpid()))  # alive: the child outlives this watcher
        return Running()

    def die(_n):
        raise _Killed

    with pytest.raises(_Killed):
        run(tmp_path, start=start, on_sleep=die)

    def sign_off_and_exit(n):
        if n == 3:
            assert "pr merge" not in forge.verbs()
            assert watcher.recorded_merges(tmp_path) == ["GRPH-1"]
            ledger.items["GRPH-1"]["status"] = "done"
            pidfile.write_text("999999999")

    run(tmp_path, start=_never_start, on_sleep=sign_off_and_exit)
    merges = [c for c in forge.calls if c[1:3] == ["pr", "merge"]]
    assert len(merges) == 1
    assert merges[0][merges[0].index("--match-head-commit") + 1] == REVIEWED
    assert [r["commit"] for r in _receipts(ledger)] == [MERGE_OID]


def test_an_item_no_watcher_reviewer_took_is_not_merged(tmp_path, monkeypatch):
    """Done and signed off, even with a stale reviewer pidfile from a run without `--merge`:
    no merge record, so this watcher does not merge it."""
    forge, ledger, run = _restart_rig(monkeypatch, status="done")
    (tmp_path / "review-GRPH-1.pid").write_text("999999999")
    run(tmp_path, start=_never_start)
    assert forge.calls == [] and ledger.wrote("update_item") == []
    assert not any(tool == "get_item_details" for tool, _kw in ledger.calls)


def test_without_merge_a_record_left_by_an_earlier_watcher_is_not_merged(tmp_path, monkeypatch):
    forge, ledger, run = _restart_rig(monkeypatch, status="done")
    watcher.record_merge(tmp_path, "GRPH-1")
    run(tmp_path, start=_never_start, merge=False)
    assert forge.calls == [] and ledger.wrote("update_item") == []


def test_the_review_merge_allowlist_holds_bounce():
    from gbfleet import cli
    assert cli.REVIEW_MERGE_TOOLS == cli.SPAWN_READS | cli.MERGE_TOOLS | {"bounce", "get_prd"}


class _CliClient:
    made: ClassVar[list] = []

    def __init__(self, **kw):
        self.kw = kw
        _CliClient.made.append(self)

    def close(self):
        pass


def _drive_cli(tmp_path, monkeypatch, *, merge: bool):
    """`_watch_reviews` as `until --on review-ready` calls it, `watch_reviews` captured."""
    import argparse
    from types import SimpleNamespace

    from gbfleet import cli
    _CliClient.made = []
    monkeypatch.setattr(cli, "Graphban", _CliClient)
    monkeypatch.setattr(cli, "remote_for", lambda repo: "origin")
    monkeypatch.setattr(cli, "resolve_wave_base",
                        lambda repo, client, base_branch="": SimpleNamespace(ref="origin/main"))
    monkeypatch.setattr(watcher, "reviewer_up_args",
                        lambda adapter, **kw: ("anthropic", "opus", ["up"]))
    seen: dict = {}
    monkeypatch.setattr(watcher, "watch_reviews", lambda view, **kw: seen.update(kw))
    args = argparse.Namespace(server="http://x", project="P", adapter="claude", repo=tmp_path,
                              binary=None, on="review-ready", merge=merge, base=None)
    assert cli._watch_reviews(args, "KEY", tmp_path, gate=lambda: "") == 0
    return seen


def test_cli_review_ready_with_merge_hands_the_watcher_a_merger(tmp_path, monkeypatch):
    from gbfleet import cli
    seen = _drive_cli(tmp_path, monkeypatch, merge=True)
    assert callable(seen.get("merge_note")) and callable(seen.get("merge_tick"))
    allowed = [c.kw["allowed"] for c in _CliClient.made]
    assert cli.REVIEW_MERGE_TOOLS in allowed and "bounce" in cli.REVIEW_MERGE_TOOLS


def test_cli_review_ready_merger_is_pinned_to_the_resolved_base(tmp_path, monkeypatch):
    from gbfleet import cli
    built = {}
    real = cli.Merger

    def spy(*a, **kw):
        built.update(kw)
        return real(*a, **kw)

    monkeypatch.setattr(cli, "Merger", spy)
    _drive_cli(tmp_path, monkeypatch, merge=True)
    assert built["base"] == "origin/main" and built["discover"] is False


def test_cli_review_ready_without_merge_passes_no_merge_hooks(tmp_path, monkeypatch):
    seen = _drive_cli(tmp_path, monkeypatch, merge=False)
    assert "merge_note" not in seen and "merge_tick" not in seen
    assert len(_CliClient.made) == 1


@pytest.mark.parametrize("outside", [False, True])
def test_cli_review_ready_records_this_machine_before_it_starts_a_reviewer(
        tmp_path, monkeypatch, outside):
    """GRPH-3348. The watcher is the program that starts the reviewer, so it posts the
    seat's launch — and with it this machine — before the child exists. For an outside
    reviewer it is the ONLY post: the container is told the launch is recorded
    (`seat.LAUNCH_RECORDED_ENV`) and its key does not reach the route."""
    import argparse
    from types import SimpleNamespace

    from gbfleet import cli
    order: list = []

    class Client(_CliClient):
        def post_seat_launch(self, code, launched):
            order.append(("launch", code, dict(launched)))

    monkeypatch.setattr(cli, "Graphban", Client)
    monkeypatch.setattr(cli, "remote_for", lambda repo: "origin")
    monkeypatch.setattr(cli, "resolve_wave_base",
                        lambda repo, client, base_branch="": SimpleNamespace(ref="origin/main"))
    monkeypatch.setattr(watcher, "reviewer_up_args",
                        lambda adapter, **kw: ("anthropic", "opus", ["up"]))
    monkeypatch.setattr(watcher, "spawn_reviewer",
                        lambda up_args, directory, item, code: order.append(("child", code)))
    monkeypatch.setattr(watcher, "spawn_outside_reviewer",
                        lambda row, code, **kw: order.append(("container", code)))
    seen: dict = {}
    monkeypatch.setattr(watcher, "watch_reviews", lambda view, **kw: seen.update(kw))
    args = argparse.Namespace(server="http://x", project="P", adapter="claude", repo=tmp_path,
                              binary=None, on="review-ready", merge=False, base=None,
                              allow_outside_review=outside)
    assert cli._watch_reviews(args, "KEY", tmp_path, gate=lambda: "") == 0
    if outside:
        seen["start_outside"]({"id": "GRPH-9"}, "WORKER-OUT")
        assert order == [
            ("launch", "WORKER-OUT", cli.matrix_mod.declaration("anthropic", "opus")),
            ("container", "WORKER-OUT")]
    else:
        seen["start"]("GRPH-9", "WORKER-IN")
        assert order == [("launch", "WORKER-IN", {}), ("child", "WORKER-IN")]


# ---- an unknown model is not the same model (GRPH-2360) ------------------------------------------

def test_item_built_by_anthropic_with_no_model_is_started_by_a_claude_opus_watcher(tmp_path):
    minted, started, logs = [], [], []
    row = _row(builder_vendor="anthropic", builder_model="")
    assert _run(FakeView([row]), tmp_path, minted, started, logs, model="opus") == ["GRPH-1"]
    assert minted == ["GRPH-1"]
    assert not any("own adapter and model" in line for line in logs)
    assert any("GRPH-1 model unknown" in line and "the builder named no model" in line
               for line in logs)


def test_item_built_by_claude_opus_is_still_skipped_by_a_claude_opus_watcher(tmp_path):
    minted, started, logs = [], [], []
    row = _row(builder_vendor="anthropic", builder_model="claude-opus-5-5")
    assert _run(FakeView([row]), tmp_path, minted, started, logs, model="opus") == []
    assert minted == [] and any("own adapter and model" in line for line in logs)


def test_a_watcher_with_no_model_starts_its_vendors_items_and_logs_why_it_cannot_tell(tmp_path):
    minted, started, logs = [], [], []
    row = _row(builder_vendor="anthropic", builder_model="claude-sonnet-5-5")
    assert _run(FakeView([row]), tmp_path, minted, started, logs, model="") == ["GRPH-1"]
    undecided = [line for line in logs if "GRPH-1 model unknown" in line]
    assert len(undecided) == 1 and "this watcher named no model" in undecided[0]


def test_same_harness_unknown_model_is_not_a_match():
    assert watcher.same_harness("claude", "opus", "anthropic", "") is False
    assert watcher.same_harness("claude", "", "anthropic", "claude-opus-5-5") is False
    assert watcher.same_harness("claude", "opus", "anthropic", "claude-opus-5-5") is True
    assert watcher.harness_undecided("claude", "opus", "xai", "") == ""


# ---- a branch with no linked PR is withheld by claim_review (GRPH-2738) -------------------------
#
# The watcher spawned a reviewer every cycle for a queue `claim_review` wholly refused: 36
# empty Opus seats on GRPH-2704. The holds it already knew (a reviewer, a person's NOT YET, a
# CI wait) it skipped; `pr_unlinked` it did not, so a pushed branch with no PR url got a seat
# that could only come back empty.
#
# Sabotage: drop the `elif pr_unlinked(row):` branch in `review_cycle` and
# `test_no_seat_is_minted_when_the_only_item_has_no_linked_pr` goes red (a seat is minted and
# a child started). Dropping only the `pr_unlinked` predicate's body is not enough — the call
# is the gate, so mutate the call.


def test_no_seat_is_minted_when_the_only_item_has_no_linked_pr(tmp_path):
    minted, started, logs = [], [], []
    view = FakeView([_item("GRPH-1", branch="gb/line-x-1")])
    assert _run(view, tmp_path, minted, started, logs) == []
    assert minted == [] and started == []
    assert any("GRPH-1 skipped" in line and "no linked PR" in line and "pr_unlinked" in line
               for line in logs)
    assert logs[-1] == "watcher: review-ready cycle read 1 review item, skipped 1, started 0"


def test_a_pr_link_recorded_on_the_item_releases_the_hold_next_cycle(tmp_path):
    agents = [_agent("ag-builder", vendor="xai")]
    row = _item("GRPH-1", branch="gb/line-x-1")
    assert _real([row], agents, tmp_path)[0] == []
    # Evidence is what a review listing carries; a linked PR url releases pr_unlinked.
    row["evidence"] = [{"kind": "url", "url": "https://github.com/o/r/pull/7",
                        "detail": "draft PR opened by gbfleet for gb/line-x-1"}]
    (tmp_path / "b").mkdir()
    assert _real([row], agents, tmp_path / "b")[0] == ["GRPH-1"]


def test_when_every_candidate_is_held_no_seat_is_minted_and_each_hold_is_named(tmp_path):
    agents = [_agent("ag-builder", vendor="xai")]
    items = [
        _item("GRPH-2704", branch="gb/line-x-1"),  # pr_unlinked
        _item("GRPH-2551", review_needs_person=(   # NOT YET twice on an unchanged head
            "review_skipped: 2 reviewers (a, b) said NOT YET on head abc123456789 and its "
            "acceptance has not changed since: needs work")),
    ]
    got, logs = _real(items, agents, tmp_path)
    assert got == []
    assert any("GRPH-2704 skipped" in line and "pr_unlinked" in line for line in logs)
    assert any("GRPH-2551 skipped" in line and "waiting on a person" in line for line in logs)
    assert logs[-1] == "watcher: review-ready cycle read 2 review items, skipped 2, started 0"


def test_a_linked_row_is_still_started_when_another_is_pr_unlinked(tmp_path):
    agents = [_agent("ag-builder", vendor="xai")]
    items = [_item("GRPH-1", branch="gb/line-x-1"),  # held
             _item("GRPH-2", branch="gb/line-x-2",    # ready: a PR is linked
                   evidence=[{"kind": "url", "url": "https://github.com/o/r/pull/9"}])]
    got, logs = _real(items, agents, tmp_path)
    assert got == ["GRPH-2"]
    assert any("GRPH-1 skipped" in line and "pr_unlinked" in line for line in logs)


def test_pr_unlinked_mirror():
    # A pushed branch, no PR url, no refusal: claim_review withholds it.
    assert watcher.pr_unlinked({"branch": "gb/x", "evidence": []}) is True
    # No branch and no reported head is not this hold (nothing_to_read is a different rule).
    assert watcher.pr_unlinked({"evidence": []}) is False
    # A reported head with no branch is still held.
    assert watcher.pr_unlinked({"evidence": [
        {"kind": "note", "detail": "gbfleet: head is " + "a" * 40}]}) is True
    # A PR url in evidence releases it.
    assert watcher.pr_unlinked({"branch": "gb/x", "evidence": [
        {"kind": "url", "url": "https://github.com/o/r/pull/1"}]}) is False
    # A `pr` field on a fuller record releases it too.
    assert watcher.pr_unlinked({"branch": "gb/x", "pr": "https://github.com/o/r/pull/1"}) is False
    # A refusal other than pr_missing is a verdict a reviewer can clear: not held.
    assert watcher.pr_unlinked({"branch": "gb/x", "evidence": [
        {"kind": "note", "detail": "refused at `done` (pr_ci_not_green): CI red"}]}) is False
    # Only pr_missing refusals (including none yet): still held.
    assert watcher.pr_unlinked({"branch": "gb/x", "evidence": [
        {"kind": "note", "detail": "refused at `done` (pr_missing): no PR"}]}) is True
    # Ledger-only: no touchpoints and a PRD version named as the artifact never gets a PR.
    assert watcher.pr_unlinked({"branch": "gb/x", "touchpoints": [], "evidence": [
        {"kind": "note", "detail": "rebaseline PRD-14 to v1.2"}]}) is False
    # Touchpoints mean code, which still needs its PR whatever a note says.
    assert watcher.pr_unlinked({"branch": "gb/x", "touchpoints": ["fleet/src/x.py"],
                                "evidence": [{"kind": "note",
                                              "detail": "rebaseline PRD-14 to v1.2"}]}) is True
    # An owner-close on_base receipt releases it.
    assert watcher.pr_unlinked({"branch": "gb/x", "evidence": [
        {"kind": "attestation", "adapter": "owner.close",
         "predicates": [{"name": "on_base", "passed": True}]}]}) is False


def test_publish_pending_row_is_skipped_and_the_next_one_started(tmp_path):
    view = FakeView([_row("GRPH-1", review_publish_pending=True), _row("GRPH-2")])
    minted, started, logs = [], [], []
    for _ in range(2):
        (tmp_path / "review-GRPH-2.pid").unlink(missing_ok=True)
        _run(view, tmp_path, minted, started, logs)
    assert minted == ["GRPH-2", "GRPH-2"]
    assert any("GRPH-1 skipped" in ln and "publish_pending" in ln for ln in logs)


def test_a_clean_exit_that_changed_nothing_backs_the_item_off_until_it_changes(tmp_path):
    first = _row("GRPH-1", version="a")
    view = FakeView([first, _row("GRPH-2")])
    minted, started, logs = [], [], []
    _run(view, tmp_path, minted, started, logs)
    assert minted == ["GRPH-1"]
    (tmp_path / "review-GRPH-1.pid").unlink()
    watcher.note_exit(tmp_path, "GRPH-1", 0, 400.0, logs.append)
    assert not any("unchanged" in ln for ln in logs)  # nothing has compared the row yet
    _run(view, tmp_path, minted, started, logs)
    assert minted == ["GRPH-1", "GRPH-2"]
    assert any("GRPH-1 skipped" in ln and "backing off" in ln for ln in logs)
    # Said by the cycle that compared the row, and once per back-off.
    _run(view, tmp_path, minted, started, logs)
    assert len([ln for ln in logs if "left the item unchanged" in ln]) == 1
    assert len([ln for ln in logs if "GRPH-1 skipped" in ln and "backing off" in ln]) == 2
    # A later back-off on the same row says it again.
    watcher.note_exit(tmp_path, "GRPH-1", 0, 400.0, logs.append, now=__import__("time").time() + 1)
    _run(view, tmp_path, minted, started, logs)
    assert len([ln for ln in logs if "left the item unchanged" in ln]) == 2
    # The item changed: the back-off ends.
    assert watcher.idle_backoff_left(tmp_path, "GRPH-1", _row("GRPH-1", version="b")) == 0
    # Its time ran out.
    assert watcher.idle_backoff_left(
        tmp_path, "GRPH-1", first,
        now=__import__("time").time() + watcher.IDLE_BACKOFF_SEC + 1) == 0


def test_a_reviewer_that_signed_off_is_not_logged_as_having_done_nothing(tmp_path):
    view = FakeView([_row("GRPH-1", version="a")])
    minted, started, logs = [], [], []
    _run(view, tmp_path, minted, started, logs)
    (tmp_path / "review-GRPH-1.pid").unlink()
    view.rows = []  # signed off: the item has left review
    watcher.note_exit(tmp_path, "GRPH-1", 0, 400.0, logs.append)
    _run(view, tmp_path, minted, started, logs)
    assert any("GRPH-1's reviewer finished" in ln and "only if the item changes" in ln
               for ln in logs)
    assert not any("unchanged" in ln for ln in logs)


# ── GRPH-3529: the PRD page's "Watcher may merge" box ─────────────────────────


def _box_rig(monkeypatch, *, box, prd="GRPH-P1", forge_state="OPEN"):
    """`--on review-ready --merge` as the CLI wires it, one fresh merger per watcher process.
    `box` is a one-element list: True, False, or an exception `get_prd` raises."""
    from types import SimpleNamespace

    from gbfleet import cli
    from gbfleet import propose as propose_mod
    from gbfleet import supervisor
    from tests.test_merge_after_sign_off import _Ledger, _done_item, _only_gh
    from tests.test_propose import REVIEWED, _Forge

    class Ledger(_Ledger):
        def call(self, tool, **kw):
            if tool != "get_prd":
                return super().call(tool, **kw)
            if self.allowed is not None and tool not in self.allowed:
                raise NotPermitted(f"this credential may not call {tool!r}")
            self.calls.append((tool, kw))
            if isinstance(box[0], Exception):
                raise box[0]
            return {"id": kw["prd_id"], "watcher_merge": box[0]}

        def close(self):
            pass

    monkeypatch.setattr(supervisor, "MERGE_RECHECK_S", 0.0)
    forge = _Forge(draft=False, head=REVIEWED, state=forge_state)
    monkeypatch.setattr(propose_mod, "find", lambda: "/usr/bin/gh")
    monkeypatch.setattr(propose_mod.subprocess, "run", _only_gh(forge))
    item = _done_item("GRPH-1")
    item["prd_id"] = prd
    ledger = Ledger({"GRPH-1": item}, allowed=cli.REVIEW_MERGE_TOOLS)
    monkeypatch.setattr(cli, "Graphban", lambda **kw: ledger)
    monkeypatch.setattr(cli, "resolve_wave_base", lambda *a, **k: SimpleNamespace(ref=""))
    monkeypatch.setattr(cli, "remote_for", lambda repo: "")
    args = SimpleNamespace(server="s", project="p", repo="/tmp/does-not-matter", base="")
    logs: list[str] = []

    def run(directory, *, on_sleep=lambda n: None):
        if not run.recorded:  # what an earlier watcher's reviewer left
            run.recorded = True
            watcher.record_merge(directory, "GRPH-1")
        hooks, _client = cli._review_merge_hooks(
            args, "KEY", SimpleNamespace(register=lambda: "W"), directory, log=logs.append)
        ticks = []

        def sleep(_s):
            ticks.append(1)
            assert len(ticks) < 20, "the watcher never returned"
            on_sleep(len(ticks))

        watcher.watch_reviews(FakeView([]), adapter="claude", model="sonnet",
                              directory=directory, mint=lambda row: "CODE",
                              start=_never_start, every=1, log=logs.append, sleep=sleep,
                              **hooks)

    run.recorded = False
    return forge, ledger, run, logs


def _left(logs):
    return [line for line in logs if "merge left to a person" in line]


def test_box_off_leaves_the_pr_and_the_watcher_exits_saying_so_once(tmp_path, monkeypatch):
    box = [False]
    forge, ledger, run, logs = _box_rig(monkeypatch, box=box)
    run(tmp_path)
    run(tmp_path)  # a restarted watcher, same record
    assert "pr merge" not in forge.verbs() and not _receipts(ledger)
    assert len(_left(logs)) == 1 and "GRPH-1" in _left(logs)[0]
    assert watcher.recorded_merges(tmp_path) == ["GRPH-1"]


def test_ticking_the_box_later_merges_the_record_an_earlier_watcher_left(tmp_path, monkeypatch):
    box = [False]
    forge, ledger, run, _logs = _box_rig(monkeypatch, box=box)
    run(tmp_path)
    box[0] = True
    run(tmp_path)
    assert forge.verbs().count("pr merge") == 1 and len(_receipts(ledger)) == 1
    assert watcher.recorded_merges(tmp_path) == []
    assert not list(tmp_path.glob("review-*.left"))


@pytest.mark.parametrize("unread", [ToolFailed("get_prd", "not_found", "no such PRD"),
                                    NotPermitted("refused")])
def test_an_unreadable_box_merges_nothing_and_is_asked_again(tmp_path, monkeypatch, unread):
    box = [unread]
    forge, ledger, run, logs = _box_rig(monkeypatch, box=box)
    seen = []

    def on_sleep(n):
        if n == 3:
            seen.append(list(forge.verbs()))
            box[0] = True

    run(tmp_path, on_sleep=on_sleep)
    assert seen and "pr merge" not in seen[0]
    assert forge.verbs().count("pr merge") == 1
    assert not _left(logs)


def test_the_box_unticked_while_the_merge_waits_on_ci_is_respected(tmp_path, monkeypatch):
    from tests.test_merge_after_sign_off import _att
    from tests.test_propose import REVIEWED

    box = [True]
    forge, ledger, run, logs = _box_rig(monkeypatch, box=box)
    ledger.items["GRPH-1"]["evidence"][0] = _att("github-actions", "c" * 40,
                                                 ("suite_green", True))

    def on_sleep(n):
        if n == 2:
            box[0] = False
            ledger.items["GRPH-1"]["evidence"].append(
                _att("github-actions", REVIEWED, ("suite_green", True)))

    run(tmp_path, on_sleep=on_sleep)
    assert "pr merge" not in forge.verbs()
    assert len(_left(logs)) == 1


def test_an_item_with_no_prd_is_merged_without_asking_for_a_box(tmp_path, monkeypatch):
    forge, ledger, run, _logs = _box_rig(monkeypatch, box=[False], prd=None)
    run(tmp_path)
    assert forge.verbs().count("pr merge") == 1
    assert not ledger.wrote("get_prd")


def test_a_merge_a_person_made_is_recorded_with_the_box_off(tmp_path, monkeypatch):
    forge, ledger, run, _logs = _box_rig(monkeypatch, box=[False], forge_state="MERGED")
    run(tmp_path)
    assert "pr merge" not in forge.verbs()
    assert len(_receipts(ledger)) == 1
    assert watcher.recorded_merges(tmp_path) == []


def test_a_closed_selection_does_not_merge_its_sibling_while_the_box_is_off(
        tmp_path, monkeypatch):
    """The selected PR is closed; the open sibling is at the signed-off commit. The box is
    off. The sibling lookup's reason must not replace the hold callback — "" on a hit used
    to, and the watcher then merged the sibling.

    Sabotage: unpack `_sibling_at` back onto `hold` and pass that to `_merge` — PR_B merges.
    """
    import subprocess

    from gbfleet import propose as propose_mod
    from tests.test_merge_after_sign_off import _only_gh
    from tests.test_propose import MOVED, PR_A, PR_B, REVIEWED, _Forges, _opened

    _forge, ledger, run, logs = _box_rig(monkeypatch, box=[False])
    forges = _Forges({PR_A: MOVED, PR_B: REVIEWED})
    forges.prs[PR_A].pr["state"] = "CLOSED"
    ledger.items["GRPH-1"]["pr"] = PR_A
    ledger.items["GRPH-1"]["evidence"].append(_opened(9, "gb/new"))

    def gh(argv, **kw):
        if argv and argv[0] == "gh" and "api" in argv[1:4]:
            return subprocess.CompletedProcess(argv, 1, "", "unavailable")
        return forges(argv, **kw)

    monkeypatch.setattr(propose_mod.subprocess, "run", _only_gh(gh))
    run(tmp_path)
    assert not any(c[1:3] == ["pr", "merge"] and c[3] == PR_B for c in forges.calls)
    assert "pr merge" not in [" ".join(c[1:3]) for c in forges.calls]
    assert not _receipts(ledger)
    assert len(_left(logs)) == 1 and "GRPH-1" in _left(logs)[0]


def test_the_box_unticked_during_the_alembic_check_is_read_again_before_the_merge(
        tmp_path, monkeypatch):
    """The box is on when the PR is found open, and off by the time the forge is written.
    The only read used to sit before the checks, so the merge still went out.

    Sabotage: drop the `_ask_hold` immediately before `pr merge` — the merge is issued.
    """
    from gbfleet import propose as propose_mod

    box = [True]
    forge, _ledger, run, logs = _box_rig(monkeypatch, box=box)

    def heads(*_a, **_k):
        box[0] = False
        return []

    monkeypatch.setattr(propose_mod, "merged_alembic_heads", heads)
    run(tmp_path)
    assert "pr merge" not in forge.verbs()
    assert len(_left(logs)) == 1 and "GRPH-1" in _left(logs)[0]
    assert watcher.recorded_merges(tmp_path) == ["GRPH-1"]


def test_the_box_unticked_while_auto_merge_is_refused_stops_the_plain_retry(
        tmp_path, monkeypatch):
    """`--auto` is refused, and the box goes off during that call. The plain `pr merge`
    is another forge write and reads the box again.

    Sabotage: call `_merge_without_auto` without `hold` — the retry is issued.
    """
    from gbfleet import propose as propose_mod
    from tests.test_merge_after_sign_off import _only_gh

    box = [True]
    forge, _ledger, run, logs = _box_rig(monkeypatch, box=box)
    forge.auto_allowed = False
    forge.ready_now = False
    routed = _only_gh(forge)

    def run_gh(argv, **kw):
        out = routed(argv, **kw)
        if argv and argv[:3] == ["gh", "pr", "merge"] and "--auto" in argv:
            box[0] = False
        return out

    monkeypatch.setattr(propose_mod.subprocess, "run", run_gh)
    run(tmp_path)
    plain = [c for c in forge.calls if c[1:3] == ["pr", "merge"] and "--auto" not in c]
    assert plain == []
    assert len(_left(logs)) == 1 and "GRPH-1" in _left(logs)[0]


# ---- GRPH-3626: a task with no PRD and no line ---------------------------------------------------

class FakeSeatKey:
    def __init__(self, fails=""):
        self.fails, self.cannot, self.asked = fails, "", []

    def __call__(self, row, code, *, label=""):
        self.asked.append((row["id"], code, label))
        if self.fails:
            raise ObservationRefused(self.fails, status=422)
        return f"KEY-{row['id']}"


def _bound_run(rows, tmp_path, seat_key, scopes=("GRPH-P1",), now=None, logs=None):
    plain, bound, logs = [], [], [] if logs is None else logs
    got = watcher.review_cycle(
        FakeView(rows, scopes=scopes), adapter="claude", model="sonnet", directory=tmp_path,
        mint=lambda row: f"SEAT-{row['id']}", start=lambda i, c: plain.append(i),
        start_bound=lambda i, c, k: bound.append((i, c, k)), seat_key=seat_key,
        log=logs.append, **({"now": lambda: now} if now is not None else {}))
    return got, plain, bound, logs


def _drained():
    return _row("GRPH-1")


def _unscoped():
    return _row("GRPH-9", prd_id=None, line_id=None)


def test_a_task_with_no_prd_or_line_is_reviewed_on_a_key_limited_to_it(tmp_path):
    seat_key = FakeSeatKey()
    got, plain, bound, _logs = _bound_run([_drained(), _unscoped()], tmp_path, seat_key)
    assert got == ["GRPH-9"] and plain == []
    assert bound == [("GRPH-9", "SEAT-GRPH-9", "KEY-GRPH-9")]
    assert seat_key.asked == [("GRPH-9", "SEAT-GRPH-9", "review of GRPH-9")]


def test_the_limited_key_is_used_even_when_nothing_else_is_held_back(tmp_path):
    got, plain, bound, _logs = _bound_run([_unscoped()], tmp_path, FakeSeatKey(), scopes=())
    assert got == ["GRPH-9"] and plain == [] and len(bound) == 1


def test_a_drained_prds_task_is_still_left_to_the_drain(tmp_path):
    seat_key = FakeSeatKey()
    got, plain, bound, logs = _bound_run([_drained()], tmp_path, seat_key)
    assert got == [] and plain == [] and bound == [] and seat_key.asked == []
    assert any("has a live drain" in line for line in logs)


def test_without_a_limited_key_an_exposing_seat_is_not_started(tmp_path):
    got, plain, bound, logs = _bound_run(
        [_drained(), _unscoped()], tmp_path, FakeSeatKey(fails="no gate scope"))
    assert got == [] and plain == [] and bound == []
    assert any("GRPH-9 skipped: no key limited to this item" in x and "no gate scope" in x
               for x in logs)


def test_without_a_limited_key_a_seat_that_reaches_nothing_refused_still_runs(tmp_path):
    got, plain, bound, _logs = _bound_run(
        [_unscoped()], tmp_path, FakeSeatKey(fails="no gate scope"), scopes=())
    assert got == ["GRPH-9"] and plain == ["GRPH-9"] and bound == []


def test_a_skip_older_than_an_hour_says_how_long(tmp_path):
    logs = []
    for at in (1000.0, 1000.0 + 3600, 1000.0 + 3600 + 300):
        logs.clear()
        _bound_run([_drained()], tmp_path, FakeSeatKey(), now=at, logs=logs)
        said = [x for x in logs if "GRPH-1 skipped" in x][0]
        assert ("skipped for this reason" in said) == (at > 4600), said
    assert "for 1h 05m" in said
    # A new reason starts the count again.
    logs.clear()
    _bound_run([{**_drained(), "review_claimed_by": "X"}], tmp_path, FakeSeatKey(),
               now=9000.0, logs=logs)
    assert not any("skipped for this reason" in x for x in logs)


def test_spawn_reviewer_hands_up_the_limited_key_and_not_the_watchers(tmp_path, monkeypatch):
    seen = []

    class _Proc:
        pid = 1

    monkeypatch.setenv("GBFLEET_API_KEY", "watcher-key")
    monkeypatch.delenv("GBFLEET_LAUNCH_RECORDED", raising=False)
    monkeypatch.setattr(watcher, "Popen", lambda cmd, **kw: seen.append((cmd, kw["env"])) or _Proc())
    watcher.spawn_reviewer([], tmp_path, "GRPH-9", "CODE", key="bound-key")
    watcher.spawn_reviewer([], tmp_path, "GRPH-8", "CODE")
    (cmd, env), (_, plain) = seen
    assert env["GBFLEET_API_KEY"] == "bound-key" and env["GBFLEET_LAUNCH_RECORDED"] == "1"
    assert "bound-key" not in cmd
    assert plain["GBFLEET_API_KEY"] == "watcher-key" and "GBFLEET_LAUNCH_RECORDED" not in plain


def test_watch_reviews_starts_the_limited_child(tmp_path):
    bound = []

    class _Done:
        def poll(self):
            return 0

    watcher.watch_reviews(
        FakeView([_unscoped()]), adapter="claude", model="sonnet", directory=tmp_path,
        mint=lambda row: "CODE", every=0, log=lambda line: None, sleep=lambda s: None,
        start=lambda item, code: pytest.fail("started on the watcher's own key"),
        seat_key=FakeSeatKey(), paused=lambda: bool(bound),
        start_bound=lambda item, code, key: bound.append((item, key)) or _Done())
    assert bound == [("GRPH-9", "KEY-GRPH-9")]


def test_cli_review_ready_hands_the_watcher_the_limited_start(tmp_path, monkeypatch):
    import argparse
    from types import SimpleNamespace

    from gbfleet import cli
    order: list = []

    class Client(_CliClient):
        def post_seat_launch(self, code, launched):
            order.append(("launch", code, dict(launched)))

    monkeypatch.setattr(cli, "Graphban", Client)
    monkeypatch.setattr(watcher, "reviewer_up_args",
                        lambda adapter, **kw: ("anthropic", "opus", ["up"]))
    monkeypatch.setattr(watcher, "spawn_reviewer",
                        lambda up_args, directory, item, code, **kw: order.append((item, kw)))
    seen: dict = {}
    monkeypatch.setattr(watcher, "watch_reviews", lambda view, **kw: seen.update(kw))
    args = argparse.Namespace(server="http://x", project="P", adapter="claude",
                              repo=SimpleNamespace(), binary=None, on="review-ready",
                              merge=False, base=None, allow_outside_review=False)
    assert cli._watch_reviews(args, "KEY", tmp_path, gate=lambda: "") == 0
    assert isinstance(seen["seat_key"], watcher.SeatKeyMint)
    seen["start_bound"]("GRPH-9", "WORKER-IN", "bound-key")
    assert order == [("launch", "WORKER-IN", cli.matrix_mod.declaration("anthropic", "opus")),
                     ("GRPH-9", {"key": "bound-key"})]
