"""`gbfleet until --on review-ready` (GRPH-P115 D1)."""
from __future__ import annotations

import os

from gbfleet import watcher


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


def test_real_shape_model_aliases_and_unknown_models_count_as_same(tmp_path):
    agents = [_agent("ag-builder", vendor="anthropic", model="claude-sonnet-5-5")]
    assert _real([_item("GRPH-1")], agents, tmp_path)[0] == []
    agents = [_agent("ag-builder", vendor="anthropic")]  # builder declared no model
    assert _real([_item("GRPH-1")], agents, tmp_path / "b")[0] == []
    agents = [_agent("ag-builder", vendor="anthropic", model="opus")]  # watcher names none
    assert _real([_item("GRPH-1")], agents, tmp_path / "c", model="")[0] == []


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


def test_real_shape_needs_person_is_skipped(tmp_path):
    agents = [_agent("ag-builder", vendor="xai")]
    items = [_item("GRPH-1", review_needs_person="two reviewers said NOT YET")]
    got, logs = _real(items, agents, tmp_path)
    assert got == [] and any("waiting on a person" in line for line in logs)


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
    assert regs == [{"label": "gbfleet until --on review-ready (claude)",
                     "role_hint": "planner", "worktree": "/repo"}]
    mints = [kw for tool, kw in server.calls if tool == "mint_enrolment"]
    assert mints == [
        {"agent_id": "GRPH-W1", "role": "worker", "review_only": True,
         "wave": "review-GRPH-1", "scope": "GRPH-P1"},
        {"agent_id": "GRPH-W1", "role": "worker", "review_only": True,
         "wave": "review-GRPH-2", "line": "GRPH-L1"},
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
