"""`gbfleet until --on stuck` (GRPH-P115 D1): one unstick child per stuck drain and reason.

Sabotage: drop the `seat == "consumed"` branch in `cycle_stuck` and the after-exit test
spawns a second child; drop the `drain_running` guard in `_sweep_stuck` and the
running-child-survives-the-sweep test loses its pidfile; drop `TIER_MODELS` and the main test
spawns `claude -p` with no `--model opus`; make `ServiceStuckView._state` return a constant and
the restart test spawns twice.
"""
from __future__ import annotations

import json
import os
import stat
from types import SimpleNamespace

from pathlib import Path

from gbfleet import watcher

FIXTURES = Path(__file__).parent / "fixtures"


class FakeView:
    """A server that keeps the seat and the alert, as `/api/fleet/unstick` does."""

    def __init__(self, *rows: dict) -> None:
        self.rows = list(rows)
        self.alerts: list[tuple] = []
        self.cleared: list[tuple] = []
        self.seats: dict[tuple, str] = {}

    def stuck(self):
        out = []
        for r in self.rows:
            pair = (r["drain"], r["reason"])
            out.append({"seat": self.seats.get(pair), **r,
                        "alert_open": any(a[:2] == pair for a in self.alerts
                                          if a[:2] not in self.cleared)})
        return out

    def post_alert(self, drain, reason, text, prd=""):
        self.alerts.append((drain, reason, text, prd))

    def clear_alert(self, drain, reason):
        self.cleared.append((drain, reason))

    def mint(self, drain, reason):
        if (drain, reason) in self.seats:
            return None
        self.seats[(drain, reason)] = "unused"
        return "WORKER-SEAT01"


def _row(reason="stuck", **kw):
    return {"drain": "D1", "reason": reason, "prd": "P1", **kw}


def _cycle(view, tmp_path, started, logs):
    def start(drain, reason, code, prd):
        started.append((drain, reason, code, prd))
        (tmp_path / f"{watcher.stuck_key(drain, reason)}.pid").write_text(str(os.getpid()))
    return watcher.cycle_stuck(view, directory=tmp_path, start=start, log=logs.append)


def test_one_cycle_spawns_one_child_on_a_minted_seat_and_a_second_none_while_live(tmp_path):
    started, logs = [], []
    view = FakeView(_row())
    assert _cycle(view, tmp_path, started, logs) == ["D1--stuck"]
    assert _cycle(view, tmp_path, started, logs) == []
    assert started == [("D1", "stuck", "WORKER-SEAT01", "P1")]
    assert any("still running" in x for x in logs)


def test_same_reason_after_child_exit_posts_one_alert_and_no_second_child(tmp_path):
    started, logs = [], []
    view = FakeView(_row())
    view.seats[("D1", "stuck")] = "consumed"  # the child registered: the attempt counts
    (tmp_path / "D1--stuck.pid").write_text("999999999")  # ...and exited
    for _ in range(3):
        assert _cycle(view, tmp_path, started, logs) == []
    assert started == [] and len(view.alerts) == 1
    assert "after one unstick attempt" in view.alerts[0][2] and view.alerts[0][3] == "P1"


def test_waiting_drains_are_not_stuck_and_the_log_says_why(tmp_path):
    started, logs = [], []
    view = FakeView(_row("idle", ci_running=True), _row("review-unclaimed", live=True),
                    {**_row("idle"), "drain": "D2", "open_decision": True})
    for _ in range(3):
        _cycle(view, tmp_path, started, logs)
    assert started == []
    text = "\n".join(logs)
    assert "CI run is in progress" in text and "live child or lease" in text
    assert "wait:decision" in text


def test_idle_one_cycle_spawns_nothing_and_the_second_spawns_one(tmp_path):
    started, logs = [], []
    view = FakeView(_row("idle"))
    assert _cycle(view, tmp_path, started, logs) == []
    assert _cycle(view, tmp_path, started, logs) == ["D1--idle"]


def test_recorded_seat_blocks_spawn_and_expired_seat_does_not(tmp_path):
    """A restarted watcher has no pidfile; the server's seat record is what stops it."""
    started, logs = [], []
    view = FakeView(_row())
    view.seats[("D1", "stuck")] = "unused"
    assert _cycle(view, tmp_path, started, logs) == []
    view.seats[("D1", "stuck")] = "consumed"
    assert _cycle(view, tmp_path, started, logs) == []
    assert started == []
    # the seat expired never registered: the server reads it as no attempt
    del view.seats[("D1", "stuck")]
    view.alerts.clear()
    assert _cycle(view, tmp_path, started, logs) == ["D1--stuck"]


def test_a_mint_the_server_refuses_starts_nothing(tmp_path):
    started, logs = [], []
    view = FakeView(_row())
    view.mint = lambda drain, reason: None
    assert _cycle(view, tmp_path, started, logs) == []
    assert started == [] and any("already records" in x for x in logs)


def test_person_act_spawns_no_child_and_posts_one_alert(tmp_path):
    started, logs = [], []
    view = FakeView(_row(person_act="GRPH-9: owner-close needed"))
    for _ in range(3):
        _cycle(view, tmp_path, started, logs)
    assert started == [] and len(view.alerts) == 1
    assert "GRPH-9" in view.alerts[0][2] and "owner-close" in view.alerts[0][2]


def test_a_cleared_reason_takes_its_alert_down(tmp_path):
    started, logs = [], []
    view = FakeView(_row(person_act="GRPH-9: owner-close needed"))
    _cycle(view, tmp_path, started, logs)
    assert (tmp_path / "D1--stuck.alert").exists()
    view.rows = []
    _cycle(view, tmp_path, started, logs)
    assert view.cleared == [("D1", "stuck")]
    assert not (tmp_path / "D1--stuck.alert").exists()


def test_a_running_child_survives_the_sweep_when_its_reason_leaves(tmp_path):
    started, logs = [], []
    view = FakeView(_row())
    _cycle(view, tmp_path, started, logs)
    view.rows = []  # the reason cleared while the child still runs (its pid is ours)
    _cycle(view, tmp_path, started, logs)
    assert (tmp_path / "D1--stuck.pid").exists()


# ---- the child's command -----------------------------------------------------------------------

def test_unstick_argv_names_drain_prd_seat_file_and_skill():
    argv = watcher.unstick_argv([], "D1", "stuck", "/s/D1--stuck.seat", "GRPH-P7",
                                ["claude", "--model", "opus"])
    assert argv[:3] == ["claude", "--model", "opus"] and argv[-2] == "-p"
    prompt = argv[-1]
    assert "graphban-unstick" in prompt and "D1" in prompt and "/s/D1--stuck.seat" in prompt
    assert prompt.count("GRPH-P7") >= 2 and "finish notice" in prompt  # tickets name the PRD
    assert "WORKER-" not in prompt


# ---- GRPH-3145: the default unstick child is granted its tools by name --------------------------

def test_the_default_unstick_command_grants_the_skills_tools_by_name(tmp_path):
    """A headless child cannot ask for approval. The default command grants the Graphban tools
    the unstick and red-CI skills call, those skills, Read of its own seat file, and the shell
    commands the skills name, each by its own prefix: no open shell, no writes, no web, and
    nothing that skips permissions."""
    seat = tmp_path / "D1--stuck.seat"
    argv = watcher.unstick_argv([], "D1", "stuck", str(seat), "GRPH-P7",
                                ["claude", "--model", "opus"])
    allowed = argv[argv.index("--allowedTools") + 1].split(",")
    assert allowed == [
        "mcp__graphban__register_agent", "mcp__graphban__get_context",
        "mcp__graphban__fleet_status", "mcp__graphban__get_item_details",
        "mcp__graphban__search_items", "mcp__graphban__related_work",
        "mcp__graphban__get_prd", "mcp__graphban__search_memory",
        "mcp__graphban__collision_clusters", "mcp__graphban__release_item",
        "mcp__graphban__bounce", "mcp__graphban__create_item", "mcp__graphban__link_items",
        "mcp__graphban__update_item", "mcp__graphban__heartbeat",
        "mcp__graphban__report_entitlement_event",
        f"Read(//{seat.resolve().as_posix().lstrip('/')})",
        "Skill(graphban-unstick)", "Skill(graphban-red-ci)",
        "Bash(gban fleet service status:*)", "Bash(gh run view:*)", "Bash(gh run list:*)",
        "Bash(gh run rerun:*)", "Bash(gh pr view:*)", "Bash(gh pr checks:*)"]
    # Every shell grant is one command's prefix; none is the open shell.
    shell = [a for a in allowed if a.startswith("Bash")]
    assert shell and all(a.startswith("Bash(") and a.endswith(":*)") and " " in a for a in shell)
    denied = argv[argv.index("--disallowedTools") + 1].split(",")
    assert set(denied) == {"Write", "Edit", "NotebookEdit", "WebFetch", "WebSearch"}
    assert "Bash" not in denied  # a deny by name would take the granted prefixes with it
    assert not [a for a in argv if "skip-permissions" in a or "bypassPermissions" in a]
    assert argv[-2] == "-p" and argv.index("--disallowedTools") < argv.index("-p")
    # What the unstick skill tells the child to run first is granted.
    assert {"mcp__graphban__fleet_status", "mcp__graphban__get_item_details"} <= set(allowed)


def test_an_unstick_template_is_the_operators_and_gets_no_grant_added():
    argv = watcher.unstick_argv(["mytool", "{prompt}"], "D1", "stuck", "/s", "GRPH-P7")
    assert argv[0] == "mytool" and "--allowedTools" not in argv
    assert "granted by name" not in argv[1]  # nothing was granted, so nothing says so


def test_the_default_unstick_prompt_says_what_to_do_when_a_call_is_refused():
    """The prompt names "start a reviewer" and the default grant has no command that starts an
    agent: the default child is told not to retry a refused call and to name the item."""
    argv = watcher.unstick_argv([], "D1", "stuck", "/s/D1--stuck.seat", "GRPH-P7", ["claude"])
    prompt = argv[-1]
    assert "start a reviewer" in prompt
    assert "when a call is refused, do not try it again" in prompt
    assert "name the item in your finish notice" in prompt
    assert not [a for a in argv[argv.index("--allowedTools") + 1].split(",") if "gbfleet" in a]


def _refused_child(tmp_path, key="D1--stuck"):
    """A finished unstick child whose stdout is the record claude 2.1.348 printed for a run
    with a refused call (fixture `claude_result_refused.json`), reaped by the watcher."""
    (tmp_path / f"{key}.pid").write_text("999999999")  # the child ran and exited
    (tmp_path / f"{key}.out").write_text((FIXTURES / "claude_result_refused.json").read_text())
    (tmp_path / f"{key}.attempt").write_text(json.dumps(
        {"seat_id": "s1", "pid": 0, "out": f"{key}.out", "adapter": "claude:opus",
         "subject": "D1 (stuck)"}))
    logs: list[str] = []
    assert watcher.report_attempts(tmp_path, lambda **kw: {}, log=logs.append) == ["D1 (stuck)"]
    return logs


def test_a_refused_unstick_child_that_never_registered_is_logged_as_refused(tmp_path):
    reaped = _refused_child(tmp_path)
    assert any("D1 (stuck)'s child was refused tool calls" in x and "Bash(touch)" in x
               for x in reaped)
    started, logs = [], []
    view = FakeView(_row())
    view.seats[("D1", "stuck")] = "unused"  # register_agent never ran
    assert _cycle(view, tmp_path, started, logs) == []
    assert started == []
    assert any("its unstick child was refused tool calls" in x and "Bash(touch)" in x
               and "never registered" in x for x in logs)
    assert not any("has not registered; it counts once it registers" in x for x in logs)


def test_response_needed_after_a_refused_attempt_names_the_refused_tools(tmp_path):
    _refused_child(tmp_path)
    started, logs = [], []
    view = FakeView(_row())
    view.seats[("D1", "stuck")] = "consumed"  # it registered, then was refused the rest
    for _ in range(2):
        assert _cycle(view, tmp_path, started, logs) == []
    assert started == [] and len(view.alerts) == 1
    text = view.alerts[0][2]
    assert "after one unstick attempt" in text
    assert "was refused tool calls it was not granted (Bash(touch))" in text
    # once the reason clears, the record of the refusal goes with the other markers
    view.rows = []
    _cycle(view, tmp_path, started, logs)
    assert not (tmp_path / "D1--stuck.refused").exists()


def test_a_new_child_does_not_inherit_the_last_ones_refusal(tmp_path):
    _refused_child(tmp_path)
    started, logs = [], []
    view = FakeView(_row())  # the seat expired unused: the server reads it as no attempt
    assert _cycle(view, tmp_path, started, logs) == ["D1--stuck"]
    assert not (tmp_path / "D1--stuck.refused").exists()


def test_unstick_tier_is_frontier_by_default_and_can_be_overridden():
    assert watcher.unstick_adapter("claude") == "claude:opus"
    assert watcher.unstick_adapter("claude:sonnet") == "claude:opus"
    assert watcher.unstick_adapter("claude", tier="cheap") == "claude:sonnet"
    assert watcher.unstick_adapter("claude", ["frontier=grok:grok-5"]) == "grok:grok-5"
    assert watcher.unstick_adapter("agy:x") == "agy:x"  # no known tier model: as given


def test_spawn_unstick_puts_the_code_in_a_0600_file_never_argv(tmp_path, monkeypatch):
    seen = []

    def fake_popen(cmd, **kw):
        seen.append(cmd)
        return SimpleNamespace(pid=os.getpid())

    monkeypatch.setattr(watcher, "Popen", fake_popen)
    watcher.spawn_unstick([], tmp_path, "D1", "idle", "WORKER-ABC123", "GRPH-P7", ["claude"])
    seat = tmp_path / "D1--idle.seat"
    assert seat.read_text().strip() == "WORKER-ABC123"
    if os.name != "nt":  # Windows has no POSIX mode bits; chmod 0600 reads back as 0o666
        assert stat.S_IMODE(seat.stat().st_mode) == 0o600
    assert not any("WORKER-ABC123" in a for a in seen[0])
    assert (tmp_path / "D1--idle.pid").read_text() == str(os.getpid())


# ---- ServiceStuckView: what the server and the box say -----------------------------------------

SERVER = "http://gb.test"
OURS = ["--server", SERVER, "--project", "agentledger"]


class FakeClient:
    project_id = "agentledger"
    base_url = SERVER + "/"

    def __init__(self, items, agents=(), state=None):
        self.items, self.agents = items, list(agents)
        self.state = state or {}
        self.posts: list[dict] = []

    def call(self, name, **args):
        if name == "search_items":
            rows = [r for r in self.items if r.get("status") == args["status"]
                    and r.get("prd_id") == args["prd_id"]]
            return {"results": rows}
        if name == "fleet_status":
            return {"agents": self.agents}
        raise AssertionError(name)

    def post_unstick(self, **payload):
        self.posts.append(payload)
        if payload["action"] == "state":
            return {"seat": None, "alert_open": False,
                    **self.state.get((payload["drain"], payload["reason"]), {})}
        return {}


def _view(client, statuses, args, *, ours=True):
    """`ours` puts each drain on the watcher's own server and project, as `install` writes it."""
    return watcher.ServiceStuckView(
        client, minter=SimpleNamespace(register=lambda: "GRPH-A1"),
        names=lambda: list(statuses), status=lambda n: statuses[n],
        args_of=lambda n, kind: [*args[n], *(OURS if ours else [])])


def _st(**kw):
    return SimpleNamespace(**{"installed": True, "kind": "launchd", "running": False,
                              "run_reason": "", "stall": "", **kw})


def test_view_reports_service_stuck_idle_review_and_person_acts():
    items = [
        {"id": "I1", "prd_id": "GRPH-P1", "status": "next", "tags": []},
        {"id": "R1", "prd_id": "GRPH-P2", "status": "review", "tags": []},
        {"id": "N1", "prd_id": "GRPH-P3", "status": "review", "tags": [],
         "review_needs_person": "two reviewers said NOT YET"},
        {"id": "W1", "prd_id": "GRPH-P4", "status": "backlog", "tags": ["wait:decision"]},
        {"id": "B4", "prd_id": "GRPH-P4", "status": "blocked", "tags": []},
        {"id": "L5", "prd_id": "GRPH-P5", "status": "in_progress", "tags": []},
        {"id": "C6", "prd_id": "GRPH-P6", "status": "review", "tags": [],
         "evidence": [{"kind": "attestation", "commit": "abc",
                       "predicates": [{"name": "ci_in_progress", "passed": True}]}]},
        {"id": "X7", "prd_id": "GRPH-P7", "status": "next", "tags": [], "reach": "deploy"},
    ]
    agents = [{"id": "A", "state": "live", "holdings": [{"id": "L5"}]},
              {"id": "B", "state": "offline", "holdings": [{"id": "I1"}]}]
    client = FakeClient(items, agents, state={("d1", "idle"): {"seat": "consumed"}})
    statuses = {f"d{i}": _st() for i in range(1, 8)}
    statuses["d0"] = _st(run_reason="stuck", stall="GRPH-1: blocked")
    statuses["w"] = _st()
    args = {f"d{i}": ["--prd", f"GRPH-P{i}"] for i in range(1, 8)}
    args["d0"] = ["--prd", "GRPH-P0"]
    args["w"] = ["--on", "stuck"]
    rows = {r["drain"]: r for r in _view(client, statuses, args).stuck()}
    assert "w" not in rows  # a watcher is not a drain
    assert rows["d0"]["reason"] == "stuck"
    assert rows["d1"]["reason"] == "idle" and rows["d1"]["seat"] == "consumed"
    assert not rows["d1"]["live"]  # the offline holder is not a live lease
    assert rows["d2"]["reason"] == "review-unclaimed"
    assert rows["d3"]["reason"] == "needs-person" and "N1" in rows["d3"]["person_act"]
    assert rows["d4"]["open_decision"]
    assert rows["d5"]["live"]
    assert rows["d6"]["ci_running"]
    assert rows["d7"]["reason"] == "needs-person" and "reach (deploy)" in rows["d7"]["person_act"]
    assert all(p["project_id"] == "agentledger" for p in client.posts)


def test_view_skips_a_prd_with_nothing_unfinished_and_a_running_drain_is_not_live():
    """GRPH-2425: a drain service merely running, with no child or lease on any item, is not
    a live child: `until` restarts every cycle whatever it holds."""
    client = FakeClient([{"id": "W", "prd_id": "GRPH-P1", "status": "backlog",
                          "tags": ["walk"]},
                         {"id": "I", "prd_id": "GRPH-P2", "status": "next", "tags": []}])
    rows = _view(client, {"a": _st(), "b": _st(running=True)},
                 {"a": ["--prd", "GRPH-P1"], "b": ["--prd", "GRPH-P2"]}).stuck()
    assert [(r["drain"], r["live"]) for r in rows] == [("b", False)]


# ---- GRPH-2425: the waiting reasons are judged per stuck item ----------------------------------

_CI = [{"kind": "attestation", "commit": "abc",
        "predicates": [{"name": "ci_in_progress", "passed": True}]}]


def _p1(*items):
    return [{"prd_id": "GRPH-P1", "tags": [], **i} for i in items]


def _one(items, agents=(), running=True):
    client = FakeClient(_p1(*items), agents)
    rows = _view(client, {"d": _st(running=running)}, {"d": ["--prd", "GRPH-P1"]}).stuck()
    assert len(rows) == 1
    return rows[0]


def test_a_held_item_is_stuck_while_another_item_has_ci_running_and_is_alerted(tmp_path):
    """The overnight P122 case: one item held for a person, another with CI in progress. The
    held one is stuck; the other item's CI does not wave it off."""
    row = _one([{"id": "H", "status": "review", "review_needs_person": "review_skipped"},
                {"id": "C", "status": "review", "evidence": _CI}])
    assert row["reason"] == "needs-person" and "H:" in row["person_act"]
    assert "C:" not in row["person_act"]
    assert not row["ci_running"] and not row["live"]
    logs: list[str] = []
    view = FakeView(row)
    for _ in range(watcher.IDLE_CYCLES):
        watcher.cycle_stuck(view, directory=tmp_path, start=lambda *a: None, log=logs.append)
    assert any("needs a person: H: review_skipped" in x for x in logs), logs
    assert view.alerts and view.alerts[0][:2] == ("d", "needs-person")


def test_an_orphaned_in_progress_item_spawns_an_unstick_while_others_move(tmp_path):
    """In progress, no claimer, no live child: stuck, even with another item's CI running and
    another item held by a live child, and with the drain service running."""
    row = _one([{"id": "O", "status": "in_progress"},
                {"id": "C", "status": "review", "evidence": _CI},
                {"id": "L", "status": "in_progress", "claimed_by": "GRPH-A9"}],
               agents=[{"id": "A9", "state": "live", "holdings": [{"id": "L"}]}])
    assert row["reason"] == "idle" and row["detail"] == "O"
    assert not row["ci_running"] and not row["live"]
    started: list[tuple] = []
    logs: list[str] = []
    for _ in range(watcher.IDLE_CYCLES):
        _cycle(FakeView(row), tmp_path, started, logs)
    assert [s[:2] for s in started] == [("d", "idle")], logs


_WAIT = "waiting on GRPH-8 [gbfleet cross-project wait]"


def test_a_drain_whose_build_items_all_wait_on_a_linked_project_names_it():
    """Sabotage: drop the `cross_project_wait` branch in `cycle_stuck` and the
    three cycles spawn an unstick child."""
    row = _one([{"id": "GRPH-9", "status": "blocked", "blocker": _WAIT, "tags": []}])
    assert row["cross_project_wait"] is True
    assert "GRPH-9" in row["detail"] and "GRPH-8" in row["detail"]
    assert row["reason"] == "idle"


def test_a_mix_of_a_wait_and_other_build_work_is_not_only_a_wait():
    row = _one([
        {"id": "GRPH-9", "status": "blocked", "blocker": _WAIT, "tags": []},
        {"id": "GRPH-7", "status": "next", "blocker": "", "tags": []},
    ])
    assert not row.get("cross_project_wait")


def test_a_linked_project_wait_spawns_nothing_for_three_cycles(tmp_path):
    row = _one([{"id": "GRPH-9", "status": "blocked", "blocker": _WAIT, "tags": []}])
    started, logs = [], []
    for _ in range(3):
        _cycle(FakeView(row), tmp_path, started, logs)
    assert started == []
    assert "waiting on a linked project's item" in "\n".join(logs)


def test_an_unclaimed_review_is_stuck_while_another_item_has_ci_running():
    row = _one([{"id": "R", "status": "review"},
                {"id": "C", "status": "in_progress", "claimed_by": "GRPH-A9",
                 "evidence": _CI}])
    assert row["reason"] == "review-unclaimed" and row["detail"] == "R"
    assert not row["ci_running"] and not row["live"]


def test_items_waiting_on_their_own_ci_or_child_are_still_not_stuck(tmp_path):
    """A drain whose every stuck-looking item waits on its own CI or its own child is still
    not stuck, as before."""
    row = _one([{"id": "H", "status": "review", "review_needs_person": "x", "evidence": _CI},
                {"id": "R", "status": "review", "evidence": _CI},
                {"id": "O", "status": "in_progress"},
                {"id": "N", "status": "next"}],
               agents=[{"id": "A9", "state": "live", "holdings": [{"id": "O"}]}])
    assert row["reason"] == "needs-person" and row["ci_running"]
    logs: list[str] = []
    started: list[tuple] = []
    _cycle(FakeView(row), tmp_path, started, logs)
    assert not started and any("not stuck: a CI run is in progress" in x for x in logs)

    # A drain judged whole: queued items behind one with a live child are waiting.
    row = _one([{"id": "L", "status": "in_progress", "claimed_by": "GRPH-A9"},
                {"id": "N", "status": "next"}],
               agents=[{"id": "A9", "state": "live", "holdings": [{"id": "L"}]}])
    assert row["reason"] == "idle" and row["live"]


def test_a_held_item_waiting_on_its_own_ci_lets_another_held_item_through():
    row = _one([{"id": "H1", "status": "review", "review_needs_person": "x", "evidence": _CI},
                {"id": "H2", "status": "review", "review_needs_person": "y"}])
    assert row["reason"] == "needs-person" and row["person_act"] == "H2: y"
    assert not row["ci_running"]


def test_view_reads_only_loaded_drains_on_its_own_server_and_project(tmp_path):
    """GRPH-2310: every `gbfleet service` on the box is installed side by side. A drain in
    another project, on another server, or installed but not loaded (stopped or finished) is
    not this watcher's: it is skipped, the cycle says why, and nothing is posted for it."""
    items = [{"id": f"I{i}", "prd_id": f"GRPH-P{i}", "status": "next", "tags": []}
             for i in range(1, 6)]
    client = FakeClient(items)
    real_post = client.post_unstick
    client.post_unstick = lambda **p: (real_post(**p) or {}) if p["action"] != "mint" \
        else (client.posts.append(p) or {"enrolment_code": "WORKER-X"})
    statuses = {
        "ours": _st(run_reason="stuck", stall="GRPH-1: blocked"),
        "gbc": _st(run_reason="stuck", stall="GBC-1: blocked"),
        "other-server": _st(run_reason="stuck"),
        "stopped": _st(not_loaded=True),
        "no-project": _st(),
    }
    args = {
        "ours": ["--prd", "GRPH-P1", *OURS],
        "gbc": ["--prd", "GBC-P24", "--server", SERVER, "--project", "graphban-control"],
        "other-server": ["--prd", "GRPH-P3", "--server", "http://elsewhere",
                         "--project", "agentledger"],
        "stopped": ["--prd", "GRPH-P4", *OURS],
        "no-project": ["--prd", "GRPH-P5", "--server", SERVER],
    }
    view = _view(client, statuses, args, ours=False)
    logs: list[str] = []
    started: list[tuple] = []
    out = watcher.cycle_stuck(view, directory=tmp_path,
                              start=lambda *a: started.append(a), log=logs.append)
    assert out == ["ours--stuck"] and [a[0] for a in started] == ["ours"]
    assert {p["drain"] for p in client.posts} == {"ours"}
    skipped = dict(view.skipped)
    assert set(skipped) == {"gbc", "other-server", "stopped", "no-project"}
    assert "--project graphban-control" in skipped["gbc"]
    assert "--server http://elsewhere" in skipped["other-server"]
    assert "not loaded" in skipped["stopped"]
    assert "--project (none)" in skipped["no-project"]
    for name, why in skipped.items():
        assert sum(line == f"watcher: {name} skipped: {why}" for line in logs) == 1


# ---- against the server's real reply shapes, through `main` ------------------------------------

def test_main_on_stuck_mints_through_the_server_and_starts_one_frontier_child(
        tmp_path, git_repo, monkeypatch):
    import httpx

    from gbfleet import cli
    from gbfleet import service as service_mod

    def reply(payload):
        return {"content": [{"type": "text", "text": json.dumps(payload)}],
                "structuredContent": payload}

    calls: list[tuple[str, dict]] = []
    seats: dict[tuple, str] = {}
    attempts: list[dict] = []

    def handler(request: httpx.Request) -> httpx.Response:
        if request.method == "GET":
            if request.url.path == "/api/fleet/watcher-attempts":
                calls.append(("watcher-attempts", dict(request.url.params)))
                return httpx.Response(200, json={"attempts": []})
            if request.url.path == "/api/fleet/spend-limits":
                return httpx.Response(200, json={"deployment": None, "org": None,
                                                 "org_basis": "none stated"})
            return httpx.Response(200, json={})
        body = json.loads(request.content)
        if request.url.path == "/api/fleet/attempts":
            attempts.append(body)
            return httpx.Response(202, json={"id": "at_1"})
        if request.url.path == "/api/fleet/unstick":
            calls.append(("unstick", body))
            pair = (body["drain"], body["reason"])
            if body["action"] == "state":
                return httpx.Response(200, json={"drain": pair[0], "reason": pair[1],
                                                 "seat": seats.get(pair), "seat_id": None,
                                                 "alert_open": False})
            if body["action"] == "mint":
                if pair in seats:
                    return httpx.Response(409, json={"detail": "recorded", "seat": seats[pair]})
                seats[pair] = "unused"
                return httpx.Response(200, json={"enrolment_code": "WORKER-Q7Z2K9",
                                                 "seat_id": "s1", "wave": "unstick:x",
                                                 "expires_at": None})
            raise AssertionError(body)
        if "method" not in body:  # watcher report, drain notices: not this test's subject
            return httpx.Response(200, json={})
        if body["method"] != "tools/call":
            return httpx.Response(200, json={"jsonrpc": "2.0", "id": body.get("id"), "result": {}})
        name, args = body["params"]["name"], body["params"]["arguments"]
        calls.append((name, args))
        if name == "register_agent":
            payload = {"agent_id": "GRPH-A9", "active_role": "planner", "tools_off_limits": []}
        else:
            raise AssertionError(name)
        return httpx.Response(200, json={"jsonrpc": "2.0", "id": body["id"],
                                         "result": reply(payload)})

    real = cli.Graphban
    monkeypatch.setattr(cli, "Graphban", lambda **kw: real(
        **kw, transport=httpx.MockTransport(handler)))
    monkeypatch.setattr(watcher, "state_dir", lambda name: tmp_path / name)
    monkeypatch.setattr(service_mod, "installed_names", lambda kind="": ["gb-p7"])
    monkeypatch.setattr(service_mod, "status",
                        lambda name, kind="": _st(run_reason="stuck", stall="GRPH-1: red CI"))
    monkeypatch.setattr(service_mod, "until_args_of",
                        lambda name, kind: ["--prd", "GRPH-P7", "--server",
                                            "http://graphban.invalid", "--project", "agentledger"])
    monkeypatch.setattr(watcher, "answer_command",
                        lambda adapter, binary=None, event="": ["claude", "--model",
                                                               adapter.partition(":")[2]])
    monkeypatch.setenv(cli.API_KEY_ENV, "gbk_test")
    monkeypatch.setenv("GBFLEET_SERVICE_EVERY", "11")
    spawned: list[list[str]] = []
    sleeps: list[float] = []

    procs: list[FakeProc] = []

    def fake_popen(cmd, **kw):
        spawned.append(cmd)
        kw["stdout"].write((FIXTURES / "claude_result.json").read_bytes())
        proc = FakeProc(polls_alive=1)
        proc.pid = os.getpid()  # alive while the watcher holds it; dead once it exits
        procs.append(proc)
        return proc

    monkeypatch.setattr(watcher, "Popen", fake_popen)
    monkeypatch.setattr(watcher, "_alive", lambda pid: any(p.left > 0 for p in procs))
    monkeypatch.setattr(watcher.time, "sleep", sleeps.append)

    code = cli.main(["until", "--on", "stuck", "--cap", "1000000", "--repo", str(git_repo),
                     "--server", "http://graphban.invalid", "--project", "agentledger",
                     "--adapter", "claude"])
    assert code == 0
    assert len(spawned) == 1  # second cycle: the child is live, nothing new
    assert spawned[0][:3] == ["claude", "--model", "opus"] and spawned[0][-2] == "-p"
    assert "gb-p7" in spawned[0][-1] and "GRPH-P7" in spawned[0][-1]
    assert "WORKER-Q7Z2K9" not in " ".join(spawned[0])
    seat_file = tmp_path / "stuck" / "gb-p7--stuck.seat"
    assert seat_file.read_text().strip() == "WORKER-Q7Z2K9" and str(seat_file) in spawned[0][-1]
    # GRPH-3145: the child the watcher really starts carries the grant, with its own seat file.
    granted = spawned[0][spawned[0].index("--allowedTools") + 1].split(",")
    assert f"Read(//{seat_file.resolve().as_posix().lstrip('/')})" in granted
    assert "mcp__graphban__register_agent" in granted
    # The watcher slept once, for its service interval. `time.sleep` is patched
    # process-wide, so `gbfleet.client._wait_bounded`'s sub-second polls (1ms doubling to
    # 50ms) land in the same record when its first look misses under contention
    # (GRPH-2477, as GRPH-2475 did for test_watcher_prd_approved): whole seconds only.
    assert [s for s in sleeps if s >= 1] == [11]
    mints = [b for n, b in calls if n == "unstick" and b["action"] == "mint"]
    assert len(mints) == 1 and mints[0]["agent_id"] == "GRPH-A9"
    assert all(b["project_id"] == "agentledger" for n, b in calls if n == "unstick")
    assert [n for n, _ in calls].count("register_agent") == 1
    # GRPH-2309: the start was gated on the stuck watcher's own window, and once the child
    # exited its attempt was posted to the seat `/unstick` minted, with the child's tokens.
    reads = [b for n, b in calls if n == "watcher-attempts"]
    assert reads and all(b["wave_prefix"] == "watch-stuck-" for b in reads)
    record = json.loads((FIXTURES / "claude_result.json").read_text())
    assert len(attempts) == 1 and attempts[0]["enrolment_id"] == "s1"
    assert attempts[0]["tokens_out"] == record["usage"]["output_tokens"] > 0
    assert attempts[0]["tokens_in"] > 0
    assert not list((tmp_path / "stuck").glob("*.attempt"))


def test_on_stuck_and_wait_decision_are_no_longer_refused():
    """GRPH-2309 reverses GRPH-2288's refusal: both children now post an attempt."""
    from gbfleet import service as service_mod

    for event in ("stuck", "wait-decision"):
        for adapter in ("agy", "claude", "claude:sonnet"):
            assert service_mod.watcher_refusal([event], 1000, adapter) == "", (event, adapter)
        assert "--cap" in service_mod.watcher_refusal([event], None, "agy")


def test_main_on_stuck_with_agy_is_not_refused_for_its_cap(git_repo, monkeypatch, capsys):
    """`--adapter agy` has no default prompt shape, so it still asks for a command after `--`,
    but no longer says the cap cannot be reached."""
    from gbfleet import cli

    monkeypatch.setenv(cli.API_KEY_ENV, "gbk_test")
    monkeypatch.setattr(watcher, "Popen", lambda *a, **k: (_ for _ in ()).throw(
        AssertionError("nothing may start")))
    cli.main(["until", "--on", "stuck", "--cap", "1000", "--repo", str(git_repo),
              "--server", "http://graphban.invalid", "--project", "agentledger",
              "--adapter", "agy"])
    assert "cannot be capped" not in capsys.readouterr().err


def test_an_unstick_start_waits_on_the_spend_cap(tmp_path):
    """The stuck watcher's gate is asked before a mint: blocked, nothing is minted."""
    view, started, logs = FakeView(_row()), [], []
    out = watcher.cycle_stuck(view, directory=tmp_path, start=lambda *a: started.append(a),
                              log=logs.append, gate=lambda: "spend cap 9 tokens reached")
    assert out == [] and started == [] and view.seats == {}
    assert any("waiting: spend cap 9 tokens reached" in line for line in logs)


def test_main_on_stuck_needs_a_project(git_repo, monkeypatch, capsys):
    from gbfleet import cli
    from gbfleet import service as service_mod

    monkeypatch.setenv(cli.API_KEY_ENV, "gbk_test")
    monkeypatch.setattr(service_mod, "watcher_refusal", lambda *a, **k: "")
    code = cli.main(["until", "--on", "stuck", "--repo", str(git_repo),
                     "--server", "http://graphban.invalid", "--adapter", "claude"])
    assert code == 2 and "--project is required" in capsys.readouterr().err


class FakeProc:
    def __init__(self, polls_alive: int = 0) -> None:
        self.left = polls_alive
        self.pid = 0

    def poll(self):
        if self.left > 0:
            self.left -= 1
            return None
        return 0


# Acceptance: "A watcher starts work only for an opted-in PRD, an unreviewed item, an open
# decision, or a stuck drain, and never for anything else."
def test_a_watcher_starts_work_only_for_the_four_events_and_never_for_anything_else(
        git_repo, monkeypatch, capsys):
    import pytest

    from gbfleet import cli

    # GRPH-3110 adds the fifth on purpose: an arbiter for a question already handed to a person.
    # GRPH-3561 adds the sixth: noticing a moved contribution target branch.
    # GRPH-3468 adds the seventh: a reviewer for a spec waiting for its security review.
    assert watcher.EVENTS == ("prd-approved", "wait-decision", "stuck", "review-ready",
                              "ruling-wanted", "target-moved", "spec-review")
    monkeypatch.setenv(cli.API_KEY_ENV, "gbk_test")
    for other in ("merge-anything", "deploy", "item-ready", "", "STUCK"):
        with pytest.raises(SystemExit) as exc:
            cli.main(["until", "--on", other, "--repo", str(git_repo), "--project", "agentledger",
                      "--server", "http://graphban.invalid", "--adapter", "claude"])
        assert exc.value.code == 2
        assert "invalid choice" in capsys.readouterr().err
