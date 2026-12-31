"""A PRD-limited key retires and reports on its own PRD's wave, and no other (GRPH-3535)."""
from __future__ import annotations

from app.services import fleet as fleet_svc
from tests.test_api_key_prd_scope import (  # noqa: F401  (fixtures)
    _drain_planner, _err, _mcp, _ok, db, drain, mine, other_proj, owner_key, proj, theirs,
)


def _seat(db, project, wave, prd=None, line=None, minted_by=None):
    fleet_svc.issue_enrolment(db, project_id=project, role="worker", wave=wave, prd_id=prd,
                              line_id=line, minted_by=minted_by)


def _refused(res, tool):
    msg = _err(res)["message"]
    assert tool in msg and "limited to PRD" in msg
    return msg


def test_it_retires_its_own_wave_only(client, drain, mine, theirs, proj, other_proj, db):
    key = drain["plaintext"]
    planner = _drain_planner(client, db, drain, proj)
    _seat(db, proj, "w-own", mine["id"], minted_by=planner)
    out = _ok(_mcp(client, key, "retire_wave", {"agent_id": planner, "wave": "w-own"}))
    assert out["seats_revoked"] == 1

    _seat(db, proj, "w-mixed", mine["id"], minted_by=planner)
    _seat(db, proj, "w-mixed", theirs["id"], minted_by=planner)
    _refused(_mcp(client, key, "retire_wave", {"agent_id": planner, "wave": "w-mixed"}),
             "retire_wave")

    _seat(db, proj, "w-line", mine["id"], minted_by=planner)
    _seat(db, proj, "w-line", line="L1", minted_by=planner)
    _refused(_mcp(client, key, "retire_wave", {"agent_id": planner, "wave": "w-line"}),
             "retire_wave")

    _seat(db, other_proj, "w-other", mine["id"])
    _refused(_mcp(client, key, "retire_wave", {"agent_id": planner, "wave": "w-other"}),
             "retire_wave")


def test_it_reports_utilization_for_its_own_wave_only(client, drain, mine, theirs, proj, db):
    key = drain["plaintext"]
    planner = _drain_planner(client, db, drain, proj)
    _seat(db, proj, "w-own", mine["id"], minted_by=planner)
    _seat(db, proj, "w-theirs", theirs["id"])
    args = {"agent_id": planner, "kind": "wave_ended_capacity", "count": 1}
    res = _mcp(client, key, "report_utilization", {**args, "wave": "w-own"})
    assert "limited to PRD" not in str(res)
    _refused(_mcp(client, key, "report_utilization", {**args, "wave": "w-theirs"}),
             "report_utilization")
    _refused(_mcp(client, key, "report_utilization", args), "report_utilization")


def test_a_same_named_wave_in_another_project_does_not_refuse_its_own(
        client, drain, mine, proj, other_proj, db):
    """Sabotage: drop the project filter in require_prd_key_wave and both calls are refused."""
    key = drain["plaintext"]
    planner = _drain_planner(client, db, drain, proj)
    _seat(db, proj, "w-same", mine["id"], minted_by=planner)
    _seat(db, other_proj, "w-same", line="L-elsewhere")
    args = {"agent_id": planner, "kind": "wave_ended_capacity", "count": 1}
    res = _mcp(client, key, "report_utilization", {**args, "wave": "w-same"})
    assert "limited to PRD" not in str(res)
    out = _ok(_mcp(client, key, "retire_wave", {"agent_id": planner, "wave": "w-same"}))
    assert out["seats_revoked"] == 1


def test_the_tool_tells_a_prd_key_to_pass_wave():
    """Sabotage: drop the `wave` sentence from report_utilization's description."""
    from app.mcp_server import TOOLS

    text = next(t["description"] for t in TOOLS if t["name"] == "report_utilization")
    assert "`wave`" in text and "PRD-limited" in text


def test_an_unknown_wave_is_refused_like_another_prds(client, drain, theirs, proj, db):
    key = drain["plaintext"]
    planner = _drain_planner(client, db, drain, proj)
    _seat(db, proj, "w-theirs", theirs["id"])
    known = _refused(_mcp(client, key, "retire_wave",
                          {"agent_id": planner, "wave": "w-theirs"}), "retire_wave")
    unknown = _refused(_mcp(client, key, "retire_wave",
                            {"agent_id": planner, "wave": "nope"}), "retire_wave")
    assert known.replace("w-theirs", "X") == unknown.replace("nope", "X")
