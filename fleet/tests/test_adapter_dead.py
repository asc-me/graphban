"""GRPH-2118. A vendor that refuses every call is a dead adapter, named, not `never_registered` forever.

Measured: a line drain on qwen-code spawned 105 children that exited 0 without registering.
Run by hand, `qwen -p` printed `[API Error: 403 Access to model denied. ...]` — the account had
lost model access. Every cycle minted seats, spawned three children, logged UNREDEEMED and
exited `review-unsigned`; nothing ever said the adapter was refusing.

The fake adapter here is a real process: it prints the vendor's line and exits 0. Its factory
marks the worktree, and the fake roster never lists a marked tree, so the child is never seen
registering — the same thing the server saw.

Sabotage: make `AdapterHealth.unregistered` never return a reason (or drop the
`_count_unregistered` call in `supervisor._start`). The first two tests go red: the drain keeps
spawning the dead adapter and no notice names it.
"""
from __future__ import annotations

import logging
from pathlib import Path

from gbfleet.drain_outcome import ADAPTER_DEAD, ADAPTER_DEAD_AFTER, AdapterHealth, STALLED
from gbfleet.spawn import Launch, LaunchFailed, await_registration, spawn
from gbfleet.seat import Seat
from gbfleet.supervisor import Limits
from gbfleet.tiers import TierTable
from gbfleet.until import run

from tests.test_supervisor import KEY, _factory
from tests.test_until import _clients

REFUSAL = "[API Error: 403 Access to model denied. Please make sure you are eligible for using the model.]"
MARK = ".dead-adapter"
REVIEW_ROW = {"id": "GRPH-9", "status": "review", "claimed_by": "GRPH-A1",
              "review_claimed_by": ""}


def _refusing(tmp_path: Path, scripts, adapter: str, calls: list, *, dead_for: int = 10**6):
    """A factory whose child prints the 403 and exits 0. The first `dead_for` calls are dead."""
    script = tmp_path / f"{adapter}-refuses.py"
    script.write_text(f"import sys\nprint('starting')\nprint({REFUSAL!r})\nsys.exit(0)\n",
                      encoding="utf-8")
    dead = _factory({"python": scripts["python"], "refuses": script}, "refuses", adapter=adapter)
    works = _factory(scripts, "works_then_exits", adapter=adapter)

    def factory(seat, tree, instruction_file, debug_file=None):
        calls.append(adapter)
        if len(calls) <= dead_for:
            (tree.path / MARK).write_text("", encoding="utf-8")
            return dead(seat, tree, instruction_file, debug_file)
        return works(seat, tree, instruction_file, debug_file)

    return factory


def _hide_marked(supervisor) -> None:
    """The roster never lists a child whose factory marked its tree: it never registered."""
    real = supervisor.fleet_status

    def fleet_status(*args, **kwargs):
        payload = real(*args, **kwargs)
        agents = [a for a in payload.get("agents") or []
                  if not (Path(str(a.get("worktree") or "")) / MARK).exists()]
        return {**payload, "agents": agents}

    supervisor.fleet_status = fleet_status


def test_three_unregistered_exits_mark_the_adapter_dead_and_stall_naming_it(
    git_repo: Path, tmp_path: Path, scripts, state: Path,
):
    workspace = tmp_path / "ws"
    planner, supervisor = _clients(workspace, review=[dict(REVIEW_ROW)])
    _hide_marked(supervisor)
    calls: list[str] = []
    notices: list[dict] = []
    result = run(
        git_repo, _refusing(tmp_path, scripts, "qwen-code", calls),
        planner, supervisor, api_key=KEY, server="http://gb.invalid", adapter="qwen-code",
        state=state, workspace=workspace, poll=0, sleep=lambda _: None, empty_ticks=3,
        limits=Limits(max_workers=1, max_children=10, registration_window=10),
        on_notice=notices.append,
    )
    summary = result.as_json()
    # It stopped spawning the adapter at the third, rather than running on to review-unsigned.
    assert calls == ["qwen-code"] * ADAPTER_DEAD_AFTER, calls
    assert result.reason == ADAPTER_DEAD and result.exit == 1, summary
    assert set(summary["adapters_dead"]) == {"qwen-code"}
    assert REFUSAL in summary["adapters_dead"]["qwen-code"]
    assert len(notices) == 1, notices
    notice = notices[0]
    assert notice["outcome"] == STALLED
    assert notice["reason"].startswith("qwen-code: ") and REFUSAL in notice["reason"]
    assert notice["open"] == [{"item": "adapter", "reason": notice["reason"]}]


def test_a_dead_adapter_falls_back_to_the_other_tiers_adapter(
    git_repo: Path, tmp_path: Path, scripts, state: Path,
):
    workspace = tmp_path / "ws"
    planner, supervisor = _clients(workspace, review=[{**REVIEW_ROW, "prd_id": "GRPH-P1"}])
    _hide_marked(supervisor)
    calls: list[str] = []
    dead = _refusing(tmp_path, scripts, "qwen-code", calls)

    def launch_for(name, model="", tuning=None, **_kw):
        if name == "claude":
            def works(seat, tree, instruction_file, debug_file=None):
                calls.append("claude")
                return _factory(scripts, "works_then_exits", adapter="claude")(
                    seat, tree, instruction_file, debug_file)
            return works
        return dead

    posted: list[dict] = []
    notices: list[dict] = []
    planner.post_drain_notice = lambda **p: (posted.append(p), {"changed": True})[1]
    result = run(
        git_repo, dead, planner, supervisor, api_key=KEY, server="http://gb.invalid",
        adapter="qwen-code", state=state, workspace=workspace, poll=0,
        sleep=lambda _: None, empty_ticks=3,
        limits=Limits(max_workers=1, max_children=10, registration_window=10),
        tiers=TierTable.parse(["frontier=claude:opus"]), launch_for=launch_for,
        prd="GRPH-P1", on_notice=notices.append,
    )
    summary = result.as_json()
    assert calls[:ADAPTER_DEAD_AFTER] == ["qwen-code"] * ADAPTER_DEAD_AFTER, calls
    # The next child — and every later one — is on the working adapter.
    assert calls[ADAPTER_DEAD_AFTER:] and set(calls[ADAPTER_DEAD_AFTER:]) == {"claude"}, calls
    assert result.reason != ADAPTER_DEAD, summary
    # The fallback worked, so the PRD's notice is its real outcome, not an adapter stall.
    assert posted, summary
    for p in posted:
        assert all(o["item"] != "adapter" for o in p["open_items"]), posted
    for n in notices:
        assert all(o["item"] != "adapter" for o in n["open"]), notices
    assert set(summary["adapters_dead"]) == {"qwen-code"}
    assert "claude" in summary["vendors_launched"] or any(
        c.adapter == "claude" for c in result.wave.spawned)


def test_one_unregistered_exit_then_a_registered_child_is_not_dead(
    git_repo: Path, tmp_path: Path, scripts, state: Path,
):
    workspace = tmp_path / "ws"
    planner, supervisor = _clients(workspace, review=[dict(REVIEW_ROW)])
    _hide_marked(supervisor)
    calls: list[str] = []
    result = run(
        git_repo, _refusing(tmp_path, scripts, "qwen-code", calls, dead_for=1),
        planner, supervisor, api_key=KEY, server="http://gb.invalid", adapter="qwen-code",
        state=state, workspace=workspace, poll=0, sleep=lambda _: None, empty_ticks=3,
        limits=Limits(max_workers=1, max_children=10, registration_window=10),
    )
    summary = result.as_json()
    assert len(calls) > 1, calls
    assert summary["adapters_dead"] == {}, summary
    assert result.reason != ADAPTER_DEAD


def test_only_consecutive_unregistered_exits_count():
    health = AdapterHealth()
    assert health.unregistered("qwen-code", "first") is None
    health.registered("qwen-code")
    assert health.unregistered("qwen-code", "a") is None
    assert health.unregistered("qwen-code", "b") is None
    assert not health.is_dead("qwen-code")
    reason = health.unregistered("qwen-code", "403 Access to model denied")
    assert reason == "qwen-code: 403 Access to model denied"
    assert health.is_dead("qwen-code")
    # Another adapter's streak is its own.
    assert not health.is_dead("claude")


def test_the_unregistered_exit_event_carries_the_childs_last_line(
    scripts, tmp_path: Path, log_dir: Path, caplog,
):
    """`said` used to be empty whenever no quota/auth marker matched."""
    script = tmp_path / "vendor.py"
    script.write_text(f"print('starting')\nprint({REFUSAL!r})\nprint('')\n", encoding="utf-8")
    seat = Seat(code="WORKER-X", server_url="https://gb.invalid", api_key="gbk_test")
    launch = Launch(adapter="qwen-code", argv=[str(scripts["python"]), str(script)],
                    seat_path=tmp_path / "mcp.json", config=seat.mcp_config(), instruction="")
    child = spawn(launch, tmp_path, "gb/w", log_dir)
    with caplog.at_level(logging.INFO, logger="gbfleet"):
        try:
            await_registration(child, lambda: {"agents": []}, window=5, poll=0.05,
                               sleep=lambda _: None)
        except LaunchFailed as exc:
            assert getattr(exc, "said", "") == REFUSAL
            assert getattr(exc, "adapter", "") == "qwen-code"
        else:
            raise AssertionError("an unregistered child must raise")
    rows = [r.gbfleet for r in caplog.records if r.message == "child_exit_unregistered"]
    assert rows and rows[0]["said"] == REFUSAL, rows


class _Server:
    """Answers `changed` only when the notice differs from the last one, as the server does."""

    def __init__(self):
        self.last = None
        self.posts: list[dict] = []

    def call(self, tool, /, **kw):
        return {"results": []} if tool == "search_items" else {}

    def post_drain_notice(self, **p):
        self.posts.append(p)
        key = (p["outcome"], tuple((o["item"], o["reason"]) for o in p["open_items"]))
        changed, self.last = key != self.last, key
        return {"changed": changed}


def _dead_wave():
    from gbfleet.until import Wave

    wave = Wave()
    wave.adapters.unregistered("qwen-code", "x")
    wave.adapters.unregistered("qwen-code", "y")
    wave.adapters.unregistered("qwen-code", REFUSAL)
    assert wave.adapters.is_dead("qwen-code")
    return wave


def test_a_still_dead_adapter_on_a_prd_drain_fires_the_hook_once():
    """A service restarts `until` every poll; the same stall must not re-fire `--on-notify`."""
    from gbfleet import until as until_mod

    server, hooks = _Server(), []
    for _ in range(3):
        until_mod._finish(_dead_wave(), ADAPTER_DEAD, 1, 0, server, review=[], waits=[],
                          outside=[], prd="GRPH-P1", on_notice=hooks.append)
    assert len(server.posts) == 3 and len(hooks) == 1, (server.posts, hooks)
    assert hooks[0]["outcome"] == STALLED


def test_a_still_dead_adapter_on_a_line_service_fires_the_hook_once(monkeypatch, tmp_path):
    """A `--line` drain has no PRD to post to: the service's last notice is the dedupe."""
    from gbfleet import service as service_mod
    from gbfleet import until as until_mod

    monkeypatch.setattr(service_mod, "CONFIG_DIR", tmp_path)
    monkeypatch.setenv(until_mod._SERVICE_NAME_ENV, "drain")
    monkeypatch.setenv(until_mod._SERVICE_EVERY_ENV, "300")
    server, hooks = _Server(), []
    for _ in range(3):
        until_mod._finish(_dead_wave(), ADAPTER_DEAD, 1, 0, server, review=[], waits=[],
                          outside=[], line="L1", on_notice=hooks.append)
    assert server.posts == [] and len(hooks) == 1, hooks
    assert service_mod.last_notice("drain")["outcome"] == STALLED


def test_a_dead_adapter_with_a_live_fallback_posts_the_real_outcome():
    from gbfleet import until as until_mod

    server, hooks = _Server(), []
    until_mod._finish(_dead_wave(), "idle", 0, 0, server, review=[], waits=[], outside=[],
                      prd="GRPH-P1", on_notice=hooks.append)
    assert [p["outcome"] for p in server.posts] == ["drained"], server.posts
