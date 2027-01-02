"""GRPH-2665. A model's usage limit holds that model, not the whole adapter.

Measured on the GRPH-P135 drain: three claude children exited before registering with
`You've hit your Fable limit · resets Dec 20 at 8am (America/New_York)`. The supervisor
marked the claude adapter dead, and the frontier item on Opus never started.

Sabotage: in `_start`, key the dead mark on the adapter alone for a ModelLimited exit
(call `_count_unregistered`, or set `wave.adapters.dead[adapter]`). Then
`test_three_fable_limits_still_launch_frontier` goes red: the drain exits `adapter-dead`
and Opus is never launched.
"""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from gbfleet import drain_outcome
from gbfleet.drain_outcome import ADAPTER_DEAD, AdapterHealth, parse_model_limit
from gbfleet.spawn import (
    Launch, LaunchFailed, ModelLimited, NeverRegistered, await_registration, spawn,
)
from gbfleet.supervisor import Limits
from gbfleet.tiers import TierTable
from gbfleet.until import run

from tests.test_supervisor import KEY, _factory
from tests.test_until import _clients
from tests.test_vendor_limit import _until_exited

FABLE = "You've hit your Fable limit · resets Dec 20 at 8am (America/New_York)"
SESSION = "You've hit your session limit · resets 12:20pm (America/New_York)"
MARK = ".model-limited"
TIERS = ["cheap=claude:sonnet", "frontier=claude:opus", "s=claude:fable@high"]
BEFORE = datetime(2026, 12, 18, 15, 0, tzinfo=timezone.utc)
AFTER = datetime(2026, 12, 20, 14, 0, tzinfo=timezone.utc)
_NOT_A_STALL = {"stalled", "stuck", ADAPTER_DEAD, "spawn_failed"}

def _brief(tier: str) -> dict:
    return {
        "lane": {"value": "backend", "basis": ["fleet/src/gbfleet/until.py"]},
        "tier": {"value": tier, "basis": "previous"},
        "text": tier,
    }


def _hide_marked(supervisor) -> None:
    """A marked tree never registered: the roster does not list it."""
    real = supervisor.fleet_status

    def fleet_status(*args, **kwargs):
        payload = real(*args, **kwargs)
        agents = [a for a in payload.get("agents") or []
                  if not (Path(str(a.get("worktree") or "")) / MARK).exists()]
        return {**payload, "agents": agents}

    supervisor.fleet_status = fleet_status


def _opened(rows: list[dict]) -> list[dict]:
    return [row for row in rows if not row.get("withdraw")]


def _launch_for(tmp_path: Path, scripts, calls: list[str], items: dict, *,
                limit_for: int = 3):
    """Fable's first `limit_for` launches print the limit and are hidden. Later launches work."""
    script = tmp_path / "fable-limit.py"
    # The real vendor CLI writes UTF-8 on every platform. A Python child on Windows
    # writes the locale encoding (cp1252), which turns the `·` into a byte the UTF-8
    # log reader replaces with U+FFFD — the limit then reads as a plain crash. Pin the
    # child's streams to what it stands in for (tests/test_vendor_limit.py).
    script.write_text(
        "import sys\n"
        "sys.stdout.reconfigure(encoding='utf-8')\n"
        "sys.stderr.reconfigure(encoding='utf-8')\n"
        f"print({FABLE!r})\nsys.exit(1)\n",
        encoding="utf-8")
    limited = _factory({"python": scripts["python"], "limit": script}, "limit", adapter="claude")
    works = _factory(scripts, "works_then_exits", adapter="claude")

    def launch_for(_name, model="", tuning=None, **_kw):
        def factory(seat, tree, instruction_file, debug_file=None):
            calls.append(model or "")
            fable_n = sum(1 for one in calls if one == "fable")
            if model == "fable" and fable_n <= limit_for:
                (tree.path / MARK).write_text("", encoding="utf-8")
                return limited(seat, tree, instruction_file, debug_file)
            # A launch past the limit, or another model, has to end the item or the mock
            # keeps offering it and the drain never goes idle.
            if model == "opus":
                row = items.get("GRPH-F")
                if row is not None:
                    row["status"] = "done"
            if model == "fable":
                row = items.get("GRPH-S")
                if row is not None:
                    row["status"] = "done"
            return works(seat, tree, instruction_file, debug_file)

        return factory

    return launch_for


def _drain(git_repo, workspace, state, launch_for, items, clusters, *,
           delegations: list | None = None, notices: list | None = None):
    planner, supervisor = _clients(
        workspace, clusters=len(clusters), cluster_items=clusters, sticky_clusters=True,
        delegations=delegations, item_details=items,
    )
    _hide_marked(supervisor)
    return run(
        git_repo, launch_for("claude", ""),
        planner, supervisor, api_key=KEY, server="http://gb.invalid", adapter="claude",
        state=state, workspace=workspace, poll=0, sleep=lambda _: None, empty_ticks=3,
        limits=Limits(max_workers=1, max_children=10, registration_window=10),
        tiers=TierTable.parse(TIERS), launch_for=launch_for,
        on_notice=None if notices is None else notices.append,
    )


def test_three_fable_limits_still_launch_frontier(
    git_repo: Path, tmp_path: Path, scripts, state: Path, monkeypatch,
):
    """Three Fable limits, then Opus still starts. The claude adapter is not dead."""
    monkeypatch.setattr(drain_outcome, "wall_now", lambda: BEFORE)
    workspace = tmp_path / "ws"
    items = {
        "GRPH-S": {"id": "GRPH-S", "status": "next", "brief": _brief("s")},
        "GRPH-F": {"id": "GRPH-F", "status": "next", "brief": _brief("frontier")},
    }
    calls: list[str] = []
    delegations: list[dict] = []
    notices: list[dict] = []
    result = _drain(
        git_repo, workspace, state,
        _launch_for(tmp_path, scripts, calls, items),
        items, [["GRPH-S"], ["GRPH-F"]],
        delegations=delegations, notices=notices,
    )
    summary = result.as_json()
    assert calls[:3] == ["fable", "fable", "fable"], calls
    assert "opus" in calls and calls.index("opus") == 3, calls
    assert result.reason not in _NOT_A_STALL, summary
    assert "claude" not in summary["adapters_dead"], summary
    assert summary["models_limited"]["claude"]["fable"]["model"] == "Fable"
    opened = _opened(delegations)
    assert [row["id"] for row in opened].count("GRPH-S") == 3, opened
    assert any(row["id"] == "GRPH-F" and row.get("tier") == "frontier" for row in opened), opened
    assert notices, summary
    assert notices[0]["outcome"] != "stalled"
    assert "Fable" in notices[0]["reason"]
    assert "Dec 20 at 8am" in notices[0]["reason"]


def test_a_limited_model_is_not_delegated_again_until_its_reset(
    git_repo: Path, tmp_path: Path, scripts, state: Path, monkeypatch,
):
    """The hold survives the process. Before the reset the item is not delegated."""
    workspace = tmp_path / "ws"
    calls: list[str] = []
    monkeypatch.setattr(drain_outcome, "wall_now", lambda: BEFORE)
    items = {"GRPH-S": {"id": "GRPH-S", "status": "next", "brief": _brief("s")}}
    notices: list[dict] = []
    first = _drain(
        git_repo, workspace, state,
        _launch_for(tmp_path, scripts, calls, items),
        items, [["GRPH-S"]], notices=notices,
    )
    assert calls == ["fable", "fable", "fable"], calls
    assert first.reason not in _NOT_A_STALL, first.as_json()
    assert notices and notices[0]["outcome"] != "stalled"
    assert "Fable" in notices[0]["reason"] and "Dec 20 at 8am" in notices[0]["reason"]

    delegations: list[dict] = []
    second_calls: list[str] = []
    second = _drain(
        git_repo, workspace, state,
        _launch_for(tmp_path, scripts, second_calls, {
            "GRPH-S": {"id": "GRPH-S", "status": "next", "brief": _brief("s")},
        }),
        {"GRPH-S": {"id": "GRPH-S", "status": "next", "brief": _brief("s")}},
        [["GRPH-S"]], delegations=delegations,
    )
    assert second_calls == [], second_calls
    assert _opened(delegations) == [], delegations
    assert second.reason not in _NOT_A_STALL, second.as_json()

    monkeypatch.setattr(drain_outcome, "wall_now", lambda: AFTER)
    after_items = {"GRPH-S": {"id": "GRPH-S", "status": "next", "brief": _brief("s")}}
    after_calls: list[str] = []
    after_delegations: list[dict] = []
    third = _drain(
        git_repo, workspace, state,
        _launch_for(tmp_path, scripts, after_calls, after_items, limit_for=0),
        after_items, [["GRPH-S"]], delegations=after_delegations,
    )
    assert third.reason not in _NOT_A_STALL, third.as_json()
    assert any(row["id"] == "GRPH-S" for row in _opened(after_delegations)), after_delegations
    assert after_calls == ["fable"], after_calls
    assert after_items["GRPH-S"]["status"] == "done"


def test_parse_model_limit_names_the_model_and_not_the_session():
    now = BEFORE
    parsed = parse_model_limit(FABLE, now=now)
    assert parsed is not None
    assert parsed.model == "Fable"
    assert parsed.reset_at is not None and parsed.reset_at > now
    assert parsed.reset_at.astimezone(timezone.utc) == datetime(
        2026, 12, 20, 13, 0, tzinfo=timezone.utc)

    clock = parse_model_limit(
        "You've hit your Opus limit · resets 12:20pm (America/New_York)", now=now)
    assert clock is not None and clock.model == "Opus" and clock.reset_at is not None
    assert clock.reset_at > now

    assert parse_model_limit(SESSION, now=now) is None
    assert parse_model_limit("You've hit your limit · resets 8am (America/New_York)",
                             now=now) is None
    assert parse_model_limit(
        "[API Error: 403 Access to model denied.]", now=now) is None
    unread = parse_model_limit("You've hit your Fable limit · resets sometime next week",
                               now=now)
    assert unread is not None and unread.reset_at is None


def test_three_model_limits_do_not_mark_the_adapter_dead():
    health = AdapterHealth()
    parsed = parse_model_limit(FABLE, now=BEFORE)
    assert parsed is not None
    kwargs = dict(display=parsed.model, reset_text=parsed.reset_text,
                  reset_at=parsed.reset_at, said=FABLE)
    assert health.note_model_limit("claude", parsed.model, **kwargs) is None
    assert health.note_model_limit("claude", parsed.model, **kwargs) is None
    hold = health.note_model_limit("claude", parsed.model, **kwargs)
    assert hold is not None
    assert not health.is_dead("claude")
    assert health.dead == {}
    assert health.model_unavailable("claude", "fable", BEFORE)
    assert not health.model_unavailable("claude", "opus", BEFORE)
    assert not health.model_unavailable("claude", "", BEFORE)
    assert health.model_unavailable("claude", "claude-fable", BEFORE)
    later = parsed.reset_at + timedelta(seconds=1)
    assert parsed.reset_at is not None
    assert not health.model_unavailable("claude", "fable", later)


def test_a_fable_limit_exit_raises_model_limited(scripts, tmp_path: Path, log_dir: Path):
    script = tmp_path / "vendor.py"
    # UTF-8 pinned for the same reason as _launch_for: on Windows the locale codec
    # would replace the `·` and the exit would read as a plain crash, not a limit.
    script.write_text(
        "import sys\n"
        "sys.stdout.reconfigure(encoding='utf-8')\n"
        "sys.stderr.reconfigure(encoding='utf-8')\n"
        f"print({FABLE!r})\nsys.exit(1)\n",
        encoding="utf-8")
    from gbfleet.seat import Seat
    seat = Seat(code="WORKER-X", server_url="https://gb.invalid", api_key="gbk_test")
    launch = Launch(adapter="claude", argv=[str(scripts["python"]), str(script)],
                    seat_path=tmp_path / "mcp.json", config=seat.mcp_config(), instruction="")
    child = spawn(launch, tmp_path, "gb/w", log_dir)
    # Wait out the exit, then spend the window: on a loaded Windows runner process
    # startup alone can outlast a short registration window, and a deadline check
    # before the exit check kills the child as NeverRegistered
    # (tests/test_vendor_limit.py `_classify`).
    _until_exited(child)
    spent = lambda: child.started_at + 10.0
    with pytest.raises(ModelLimited) as raised:
        await_registration(child, lambda: {"agents": []}, window=0.5, poll=0.05,
                           sleep=lambda _: None, clock=spent)
    exc = raised.value
    assert isinstance(exc, LaunchFailed)
    assert not isinstance(exc, NeverRegistered)
    assert exc.model == "Fable"
    assert exc.adapter == "claude"
    assert exc.reset_at is not None
    assert "Dec 20 at 8am" in exc.reset_text
