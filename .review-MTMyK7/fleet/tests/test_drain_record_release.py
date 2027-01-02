"""Uninstalling a `--prd` / `--line` unit releases its record while a fleet runs (GRPH-2473).

Seen at the end of the GRPH-P126 drain: `gbfleet service uninstall` printed "drain record:
NOT released (remove_from_drain: unauthorized: ... needs to know which agent is calling: this
credential is running a fleet ...)". `release_scope_record` never registered, so it had no
agent_id, and the server refuses an unidentified caller of a planner-gated tool on a key that
runs other drains. The record outlived the unit and `add_to_drain` elsewhere was refused.

The fake below is the server's rule (`services/fleet.py` `check_tool_role`): while a fleet is
live on the key, `remove_from_drain` without an `agent_id` the server issued is refused.
"""
from __future__ import annotations

import io

from gbfleet import service, until
from gbfleet.client import NotPermitted, ToolFailed
from gbfleet.supervisor import Wave
from gbfleet.until import DrainView, drain_scope_pass
from tests.test_drain_scope_done import DONE, READY, Fake
from tests.test_supervisor import KEY
from tests.test_until_drain_record import LINE, P1, P2, Ledger, _scope

UNIDENTIFIED = ("remove_from_drain needs to know which agent is calling: this credential is "
                "running a fleet, so an unidentified caller cannot be assumed to be unrestricted")


class FleetLedger(Ledger):
    """A key other drains are running on: role-gated calls need a registered agent_id.

    `allowed`: the client allowlist the caller was built with, enforced as `Graphban.call`
    does, so a release that needs a tool the client may not call fails here as it would live.
    """

    def __init__(self, scopes, name, allowed=None, register_fails=False):
        super().__init__(scopes, name=name)
        self.allowed = allowed
        self.register_fails = register_fails
        self.issued: list[str] = []

    def call(self, tool, /, **kw):
        if self.allowed is not None and tool not in self.allowed:
            raise NotPermitted(f"this credential may not call {tool!r}")
        if tool == "register_agent":
            self.calls.append((tool, kw))
            if self.register_fails:
                raise ToolFailed("register_agent", "error", "no")
            agent = f"GRPH-A{len(self.issued) + 1:05d}"
            self.issued.append(agent)
            return {"agent_id": agent, "active_role": "planner",
                    "eligible_roles": ["planner", "worker"]}
        if tool == "remove_from_drain" and kw.get("agent_id") not in self.issued:
            self.calls.append((tool, kw))
            raise ToolFailed("remove_from_drain", "unauthorized", UNIDENTIFIED)
        return super().call(tool, **kw)


def _uninstall(monkeypatch, tmp_path, ledger_of, args, name):
    """`drain.release_record` as `service uninstall` / `drain remove` call it."""
    from gbfleet import drain

    env = tmp_path / "unit.env"
    env.write_text(f"{service.API_KEY_ENV}={KEY}\n", encoding="utf-8")
    monkeypatch.setattr(service, "until_args_of", lambda n, k: list(args))
    monkeypatch.setattr(service, "borrowed_credential", lambda n, k: "")
    monkeypatch.setattr(service, "env_path_for", lambda n: env)
    out = io.StringIO()
    said = drain.release_record(name, "launchd", out=out,
                                connect=lambda **kw: ledger_of(kw["allowed"]))
    assert out.getvalue().strip() == said
    return said


def test_uninstalling_a_prd_unit_releases_its_record_while_a_fleet_runs(monkeypatch, tmp_path):
    """The P126 case: other drains run on the key, the unit's own record still goes.

    Sabotage: drop the `agent_id` from `release_scope_record`'s `remove_from_drain`; the
    server refuses, the output says "NOT released" and P2 stays recorded.
    """
    made: list[FleetLedger] = []

    def ledger_of(allowed):
        ledger = FleetLedger([_scope(P2)], name="drain-p2", allowed=allowed)
        ledger.add("main", P1)  # another drain on the same key
        made.append(ledger)
        return ledger

    said = _uninstall(monkeypatch, tmp_path, ledger_of,
                      ["--prd", P2, "--server", "http://gb.invalid"], "drain-p2")
    ledger = made[0]
    assert "released from drain 'drain-p2'" in said, said
    assert ledger.holder(P2) is None and ledger.holder(P1) == "main"
    [removed] = ledger.tools("remove_from_drain")
    assert removed["agent_id"] == ledger.issued[0]
    [registered] = ledger.tools("register_agent")
    assert registered["role_hint"] == "planner"


def test_uninstalling_a_line_unit_releases_the_line_while_a_fleet_runs(monkeypatch, tmp_path):
    made: list[FleetLedger] = []

    def ledger_of(allowed):
        made.append(FleetLedger([_scope(LINE, "line")], name="drain-line", allowed=allowed))
        return made[-1]

    said = _uninstall(monkeypatch, tmp_path, ledger_of,
                      ["--line", "--server", "http://gb.invalid"], "drain-line")
    assert "released from drain 'drain-line'" in said, said
    assert made[0].holder(LINE) is None


def test_a_scope_moved_to_another_drain_is_left_and_costs_no_registration():
    ledger = FleetLedger([_scope(P2)], name="main")
    said = until.release_scope_record(ledger, prd=P2, name="drain-p2")
    assert "left there" in said and ledger.holder(P2) == "main"
    assert ledger.tools("remove_from_drain") == [] and ledger.tools("register_agent") == []


def test_a_release_that_cannot_register_is_still_asked_and_never_raises():
    """A key that will not register us: the release is still asked without an id. On a key
    running a fleet that is refused, and the uninstall is told so, not stopped."""
    ledger = FleetLedger([_scope(P2)], name="drain-p2", register_fails=True)
    said = until.release_scope_record(ledger, prd=P2, name="drain-p2")
    assert said.startswith("NOT released") and "remove_from_drain('drain-p2'" in said
    assert ledger.holder(P2) == "drain-p2"
    [asked] = ledger.tools("remove_from_drain")
    assert "agent_id" not in asked
    # ... and with no fleet on the key, the same unidentified call is accepted.
    plain = Ledger([_scope(P2)], name="drain-p2")
    assert "released" in until.release_scope_record(plain, prd=P2, name="drain-p2")


class FleetFake(Fake):
    """The running `--drain` loop's ledger, on a key a fleet runs on."""

    def call(self, tool, /, **kw):
        if tool == "remove_from_drain" and kw.get("agent_id") != "GRPH-A00009":
            self.calls.append((tool, kw))
            raise ToolFailed("remove_from_drain", "unauthorized", UNIDENTIFIED)
        return super().call(tool, **kw)


def test_the_running_drain_loop_removes_a_finished_scope_with_its_agent_id():
    """The same refusal on the GRPH-2399 path: the loop's own planner id rides on the call.

    Sabotage: drop `agent_id` from `drain_scope_pass`'s `remove_from_drain`; P1 stays.
    """
    fake = FleetFake([_scope(P1), _scope(P2)], {P1: DONE, P2: READY})
    view = DrainView(ref="main")
    view.refresh(fake)
    left = drain_scope_pass(fake, view, Wave(), view.watch, now=0, agent_id="GRPH-A00009")
    assert left == [P1] and fake.holder(P1) is None
