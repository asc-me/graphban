"""PRD-36 PR 2 — spawn by tier, the bound instruction, and gbagent's `--item` (criteria 10, 11, 17)."""
from __future__ import annotations

from pathlib import Path

import pytest

from gbfleet import mcp
from gbfleet.mcp import Fleet, TOOLS, handle
from gbfleet.seat import Seat, instruction_for
from gbfleet.tiers import TierTable, UnknownTier
from gbfleet.adapters.gbagent import GbAgent
from gbfleet.worktree import Worktree
from tests.test_supervisor import _factory, _server


def _call(fleet: Fleet, tool: str, **args) -> dict:
    reply = handle(fleet, {"jsonrpc": "2.0", "id": 1, "method": "tools/call",
                           "params": {"name": tool, "arguments": args}})
    return reply["result"]


# ---- the table (D6, D16) ----------------------------------------------------------------------

def test_the_table_parses_name_adapter_model_and_splits_on_the_first_colon_only():
    table = TierTable.parse(["cheap=gbagent:qwen3.6:35b-a3b-coding-mtp-det", "frontier=claude:opus", "bare=cursor"])
    assert table.resolve("cheap").adapter == "gbagent"
    assert table.resolve("cheap").model == "qwen3.6:35b-a3b-coding-mtp-det"
    assert table.resolve("frontier").model == "opus"
    assert table.resolve("bare").model == ""
    assert table.describe()["cheap"] == {"adapter": "gbagent", "model": "qwen3.6:35b-a3b-coding-mtp-det"}


def test_an_unmapped_tier_is_refused_naming_the_flag():
    with pytest.raises(UnknownTier, match=r"--tier cheap=<adapter>"):
        TierTable.parse(["frontier=claude:opus"]).resolve("cheap")


@pytest.mark.parametrize("bad", ["cheap", "=gbagent", "cheap=", "cheap=:model"])
def test_a_malformed_mapping_is_refused_at_parse(bad):
    with pytest.raises(ValueError):
        TierTable.parse([bad])


# ---- spawn(tier) (criterion 10) ------------------------------------------------------------------

@pytest.fixture
def fleet(git_repo: Path, tmp_path: Path, scripts, state: Path) -> Fleet:
    workspace = tmp_path / "ws"
    seen: list[tuple[str, str]] = []

    def launch_for(name, model="", tuning=None):
        seen.append((name, model))
        return _factory(scripts, "works_then_waits", adapter=name)

    f = Fleet(repo=git_repo, workspace=workspace, client=_server(workspace), launch_for=launch_for,
              tiers=TierTable.parse(["cheap=fake:qwen-local", "frontier=fake:opus"]))
    f.seen = seen  # type: ignore[attr-defined]
    return f


def test_spawn_by_tier_resolves_adapter_and_model_and_says_so(fleet: Fleet):
    out = _call(fleet, "spawn", tier="cheap", enrolment_code="WORKER-1")
    assert not out.get("isError"), out
    got = out["structuredContent"]
    assert fleet.seen == [("fake", "qwen-local")]  # type: ignore[attr-defined]
    assert got["adapter"] == "fake" and got["model"] == "qwen-local" and got["tier"] == "cheap"
    assert got["assigned"] is None, "an unbound seat hands the child nothing, and says so"


def test_spawn_with_an_unmapped_tier_is_a_tool_error_naming_the_flag(fleet: Fleet):
    out = _call(fleet, "spawn", tier="turbo", enrolment_code="WORKER-1")
    assert out.get("isError")
    # PRD-37: an unflagged tier falls through to the matrix, which has no such tier either.
    assert "no harness resolves for tier 'turbo'" in out["content"][0]["text"]
    assert fleet.children == []


def test_an_explicit_adapter_overrides_the_tier_and_the_reply_says_which_ran(fleet: Fleet):
    out = _call(fleet, "spawn", tier="cheap", adapter="fake", model="named", enrolment_code="WORKER-1")
    got = out["structuredContent"]
    assert fleet.seen == [("fake", "named")]  # type: ignore[attr-defined]
    assert got["tier"] is None and got["model"] == "named"


def test_spawn_echoes_the_roster_assigned_block(git_repo: Path, tmp_path: Path, scripts, state: Path):
    """Criterion 17 / D15: the child's registration reply is on the roster; spawn echoes it."""
    workspace = tmp_path / "ws"
    server = _server(workspace)
    # Wrap the roster so every agent row carries a bound-seat verdict.
    real = server.fleet_status

    def with_assigned(**kw):
        payload = real(**kw)
        for a in payload.get("agents") or []:
            a["assigned"] = {"item": "GRPH-7", "state": "claimed", "held_by": None}
        return payload

    server.fleet_status = with_assigned  # type: ignore[method-assign]
    f = Fleet(repo=git_repo, workspace=workspace, client=server,
              launch_for=lambda name, model="", tuning=None: _factory(scripts, "works_then_waits", adapter=name))
    got = _call(f, "spawn", adapter="fake", enrolment_code="WORKER-1", item="GRPH-7")["structuredContent"]
    assert got["assigned"] == {"item": "GRPH-7", "state": "claimed", "held_by": None}


# ---- the bound instruction and gbagent's --item (criterion 11) --------------------------------------

def test_a_bound_seat_instruction_names_the_item_and_forbids_claiming():
    seat = Seat(code="WORKER-1", server_url="http://gb.invalid", api_key="k", item="GRPH-7")
    text = instruction_for(seat, Path("/wt"), "gb/wave-1")
    assert "BOUND to GRPH-7" in text and "you HOLD GRPH-7" in text
    assert "Do NOT call claim_cluster or claim_next" in text
    # PRD-39 D-h / §7.5: the bound child reviews in the SAME process after its build. Without
    # this tail every review under `until` is a respawn (found on the acceptance walk).
    assert "claim_review" in text and "sign_off, or bounce" in text
    assert text.index("move it to review") < text.index("claim_review") < text.index("EXIT")
    assert "If `assigned.state` is `taken`" in text and "EXIT" in text
    assert "Do NOT set parent_agent_id" in text, "PRD-22 D-b survives the binding"
    unbound = instruction_for(Seat(code="WORKER-2", server_url="http://gb.invalid", api_key="k"), Path("/wt"), "b")
    assert "BOUND" not in unbound and "claim_cluster" in unbound


def test_gbagent_is_launched_with_item_only_for_a_bound_seat(tmp_path: Path):
    tree = Worktree(path=tmp_path / "wt", branch="gb/w-1", repo=tmp_path, base="main")
    adapter = GbAgent()
    bound = adapter.launch(Seat(code="W", server_url="http://gb.invalid", api_key="k", item="GRPH-7"),
                           tree, tmp_path / "i", tmp_path / "gbagent", model="qwen")
    unbound = adapter.launch(Seat(code="W", server_url="http://gb.invalid", api_key="k"),
                             tree, tmp_path / "i", tmp_path / "gbagent", model="qwen")
    assert "--item" in bound.argv and bound.argv[bound.argv.index("--item") + 1] == "GRPH-7"
    assert "--item" not in unbound.argv


def test_spawn_passes_turns_and_window_through_to_the_tuning(git_repo: Path, tmp_path: Path, scripts, state: Path):
    """gbagent refuses to guess either (PRD-24 D6/D7), and `spawn` had no way to say them —
    found by the PRD-36 criterion-18 check: the child exited 2 before registering."""
    workspace = tmp_path / "ws"
    seen: list = []

    def launch_for(name, model="", tuning=None):
        seen.append(tuning)
        return _factory(scripts, "works_then_waits", adapter=name)

    f = Fleet(repo=git_repo, workspace=workspace, client=_server(workspace), launch_for=launch_for)
    out = _call(f, "spawn", adapter="fake", enrolment_code="WORKER-1", turns=40, window=262144)
    assert not out.get("isError"), out
    assert seen[0].turns == "40" and seen[0].window == "262144"
    assert seen[0].named() == {"turns", "window"}


# ---- GRPH-P118: the S tier --------------------------------------------------------------------

def test_an_s_lane_with_an_effort_is_accepted_by_until_and_spawn():
    """`--tier s=claude:fable@high` parses for `until` and for `mcp`, whose spawn resolves it."""
    from gbfleet.cli import build_parser

    parser = build_parser()
    spec = "s=claude:fable@high"
    until_args = parser.parse_args(["until", "--server", "http://gb", "--adapter", "claude", "--tier", spec,
                                    "--prd", "GRPH-P1"])
    assert until_args.tier == [spec]
    mcp_args = parser.parse_args(["mcp", "--server", "http://gb", "--tier", spec])
    lane = TierTable.parse(mcp_args.tier).resolve("s")
    # GRPH-2338: the effort is split off the model and reaches the adapter as Tuning.effort.
    assert lane.adapter == "claude" and lane.model == "fable" and lane.effort == "high"


def test_s_is_the_top_of_the_tier_order_and_the_bench_benches_s_rows():
    from gbfleet import matrix as matrix_mod
    from gbfleet.bench import request as request_mod

    assert matrix_mod.TIERS == ("cheap", "frontier", "s")

    class _Row:
        def __init__(self, harness, tier, model):
            self.harness, self.tier, self.model = harness, tier, model

    class _Matrix:
        rows = (_Row("claude", "frontier", "opus"), _Row("claude", "s", "fable"),
                _Row("codex", "s", "gpt-6.2-sol"))

    assert request_mod.pairs_of(_Matrix()) == [
        ("claude", "opus"), ("claude", "fable"), ("codex", "gpt-6.2-sol")]


def test_launch_tier_falls_back_to_frontier_only_without_an_s_cell():
    from gbfleet import matrix as matrix_mod

    class _Row:
        def __init__(self, tier):
            self.tier = tier

    class _Matrix:
        def __init__(self, *tiers):
            self.rows = tuple(_Row(t) for t in tiers)

    none = TierTable.parse(["frontier=claude:opus"])
    tier, notice = matrix_mod.launch_tier("s", none, _Matrix("cheap", "frontier"))
    assert tier == "frontier" and "S delegations run as frontier" in notice
    assert matrix_mod.launch_tier("s", TierTable.parse(["s=claude:fable@high"]), None) == ("s", None)
    assert matrix_mod.launch_tier("s", none, _Matrix("s")) == ("s", None)
    assert matrix_mod.launch_tier("frontier", none, None) == ("frontier", None)
    assert matrix_mod.launch_tier("cheap", none, None) == ("cheap", None)


def _s_drain(git_repo: Path, tmp_path: Path, scripts, state: Path, monkeypatch, tiers: list[str]):
    """Two `s` items drained by `until` with `tiers`; returns (delegated tiers, launches, events)."""
    from gbfleet import until
    from tests.test_supervisor import KEY
    from tests.test_until import _clients

    workspace = tmp_path / "ws"
    delegations: list = []
    launches: list[tuple[str, str]] = []
    events: list = []
    monkeypatch.setattr("gbfleet.until.observe.emit", lambda ev, **kw: events.append((ev, kw)))
    planner, supervisor = _clients(
        workspace, clusters=2, cluster_items=[["GRPH-7"], ["GRPH-8"]], delegations=delegations,
        brief_tier={"value": "s", "basis": "escalation"},
    )

    def launch_for(name, model="", tuning=None):
        # GRPH-2338: a cell's effort reaches the launch as Tuning.effort, recorded when named.
        launches.append((name, model) + ((tuning.effort,) if tuning and tuning.effort else ()))
        return _factory(scripts, "works_then_exits", adapter=name)

    until.run(
        git_repo, _factory(scripts, "works_then_exits"),
        planner, supervisor, api_key=KEY, server="http://gb.invalid", adapter="fake",
        state=state, workspace=workspace, poll=0, sleep=lambda _: None, empty_ticks=1,
        tiers=TierTable.parse(tiers), launch_for=launch_for,
    )
    return [d["tier"] for d in delegations], launches, events


def test_a_drain_with_no_s_cell_runs_s_as_frontier_and_says_so_once(
        git_repo: Path, tmp_path: Path, scripts, state: Path, monkeypatch):
    """Sabotage: drop the `launch_tier` call in `until.run` and the child runs on `--adapter`
    with no notice; emit on every spawn and the notice count is 2."""
    asked, launches, events = _s_drain(git_repo, tmp_path, scripts, state, monkeypatch,
                                       ["frontier=fake:opus"])
    assert asked and set(asked) == {"s"}  # the ledger records what was asked
    assert launches and set(launches) == {("fake", "opus")}
    said = [kw for ev, kw in events if ev == "s_tier_fallback"]
    assert len(said) == 1 and "run as frontier" in said[0]["detail"]


def test_a_drain_with_an_s_lane_runs_it_and_says_nothing(
        git_repo: Path, tmp_path: Path, scripts, state: Path, monkeypatch):
    asked, launches, events = _s_drain(git_repo, tmp_path, scripts, state, monkeypatch,
                                       ["frontier=fake:opus", "s=fake:fable@high"])
    assert asked and set(asked) == {"s"}
    assert launches and set(launches) == {("fake", "fable", "high")}
    assert not [ev for ev, _kw in events if ev == "s_tier_fallback"]


def test_until_reads_an_s_attempt_cap_refusal_as_a_wait(
        git_repo: Path, tmp_path: Path, scripts, state: Path):
    """GRPH-2786. The cap refusal is a wait on the item, not a spawn failure, and
    the drain does not retry it every cycle.

    Sabotage: drop the `s_attempt_cap=` branch in `_delegate_next`. The refusal is
    recorded as `bound_seat_refused`, the exit is `stalled`, and this fails.
    """
    from gbfleet.until import run
    from tests.test_supervisor import KEY
    from tests.test_until import _clients

    workspace = tmp_path / "ws"
    calls: list = []
    planner, supervisor = _clients(
        workspace, clusters=1, cluster_items=[["GRPH-7"]],
        delegate_fails="conflict",
        delegate_fail_message=(
            "GRPH-7 has reached the S attempt cap of 2: "
            "s / fable / bounced / first; s / fable / bounced / second "
            "(s_attempt_cap=2; wait=GRPH-99)"),
        calls=calls,
    )
    result = run(
        git_repo, _factory(scripts, "works_then_exits"),
        planner, supervisor, api_key=KEY, server="http://gb.invalid", adapter="fake",
        state=state, workspace=workspace, poll=0, sleep=lambda _: None, empty_ticks=2,
    )
    assert result.reason == "idle-with-waits", result.as_json()
    assert any("GRPH-7" in w and "S attempt cap" in w for w in result.waits), result.waits
    assert result.spawned == 0
    assert not result.as_json()["spawn_failed"]
    delegates = [c for c in calls if c == "delegate"]
    assert len(delegates) == 1, delegates


# ---- GRPH-2913: per-lane tier preference -------------------------------------------------

def test_lane_tiers_parse_and_refuse_at_startup():
    from gbfleet.tiers import LaneTiers
    got = LaneTiers.parse(["Frontend=Frontier", "mixed=cheap"])
    assert got.lanes == {"frontend": "frontier", "mixed": "cheap"}
    assert got.for_lane("frontend") == "frontier" and got.for_lane("backend") is None
    assert got.describe() == ("lane tiers: frontend=frontier, mixed=cheap "
                              "(other lanes follow --request, else the brief)")
    assert LaneTiers().describe().startswith("lane tiers: none")
    for bad in (["frontend"], ["=frontier"], ["frontend=opus"],
                ["frontend=cheap", "frontend=frontier"]):
        with pytest.raises(ValueError, match="--lane-tier"):
            LaneTiers.parse(bad)
    # A lane no brief can name would be taken and never applied: refused, naming the three.
    with pytest.raises(ValueError, match="--lane-tier 'fronted=frontier': lane must be one "
                                         "of frontend, backend, mixed"):
        LaneTiers.parse(["fronted=frontier"])


@pytest.mark.parametrize("brief,lane,asked,want", [
    ({"tier": {"value": "cheap", "basis": "none"}}, "frontend", None,
     ("frontier", "lane_preference frontend=frontier")),
    ({"tier": {"value": "cheap", "basis": "none"}}, "backend", None, ("cheap", "none")),
    ({"tier": {"value": "frontier", "basis": "fidelity"}}, "backend", None,
     ("frontier", "fidelity")),
    ({"tier": {"value": "cheap", "basis": "none"}}, "backend", "frontier",
     ("frontier", "request")),
    ({"tier": {"value": "cheap", "basis": "none"}}, "frontend", "cheap",
     ("frontier", "lane_preference frontend=frontier")),
    ({"tier": {"value": "s", "basis": "needs_tier"}}, "frontend", "cheap", ("s", "needs_tier")),
    ({}, "backend", None, ("cheap", "none")),
])
def test_choose_tier_names_the_rule_that_set_the_tier(brief, lane, asked, want):
    from gbfleet.tiers import LaneTiers, choose_tier
    assert choose_tier(brief, lane, asked, LaneTiers.parse(["frontend=frontier"])) == want
