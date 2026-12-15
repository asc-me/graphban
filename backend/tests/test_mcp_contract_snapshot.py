"""The MCP fleet-tool surface is a frozen surface (GRPH-P128 "Contract check").

`tests/snapshots/mcp_contract.json` names every MCP tool a fleet uses, with its parameters
and which of them are required, plus the MAJOR version the snapshot was taken at.

**Which tools.** The fleet-tool surface is the union of:
- every tool `gbfleet`/`gbagent` calls by name (read from `fleet/src` as TEXT — the backend
  venv does not install the fleet package, the same way `test_fleet_blocker_contract.py` reads it),
- every role-gated tool (`fleet.TOOL_ROLES`), which exists only for fleet seats,
- `AGENT_LOOP`: the calls a fleet agent makes itself on the operating loop.

**Which major.** The box is CalVer and has no major. The client this surface is promised to is
graphban-fleet (a fleet N works with the box it shipped with and any later one), so breaking
it is a fleet major: the version read is `fleet/pyproject.toml`'s.

**What breaks.** Against the backend's live `TOOLS`, a snapshot tool that is gone, a snapshot
parameter that is gone, or a parameter that is now required and was not, fails the test
unless the fleet major went up in the same change. A rename is a removal. A new tool or a new
optional parameter is an addition and passes; it is frozen once the snapshot is regenerated.

The check is against `TOOLS`, not against a regenerated frozen set: a tool gbfleet stops
calling stays promised until a major bump, because a fleet already installed still calls it.

Regenerate with `GRAPHBAN_UPDATE_CONTRACT=1 pytest tests/test_mcp_contract_snapshot.py`.
"""
from __future__ import annotations

import json
import os
import re
import tomllib
from pathlib import Path

import pytest

from app.mcp_server import TOOLS
from app.services.fleet import TOOL_ROLES

REPO = Path(__file__).resolve().parents[2]
FLEET_SRC = REPO / "fleet" / "src"
FLEET_PYPROJECT = REPO / "fleet" / "pyproject.toml"
SNAPSHOT = Path(__file__).resolve().parent / "snapshots" / "mcp_contract.json"

#: A fleet agent's own operating loop: register, claim, heartbeat, report, review, release.
AGENT_LOOP = frozenset({
    "get_context", "register_agent", "heartbeat", "get_item_details", "search_items",
    "update_item", "claim_cluster", "claim_next", "claim_review", "sign_off", "bounce",
    "release_item", "fleet_status", "create_item", "link_items",
})

_CALL = re.compile(r"""\b(?:call|call_tool)\(\s*["']([a-z_]+)["']""")


def fleet_calls() -> set[str]:
    return {m for p in sorted(FLEET_SRC.rglob("*.py")) for m in _CALL.findall(p.read_text())}


def surface(tools: list[dict], names: set[str]) -> dict[str, dict[str, list[str]]]:
    out = {}
    for t in tools:
        if t["name"] in names:
            schema = t.get("inputSchema") or {}
            out[t["name"]] = {"params": sorted(schema.get("properties") or {}),
                              "required": sorted(schema.get("required") or [])}
    return out


def fleet_major() -> int:
    return int(tomllib.loads(FLEET_PYPROJECT.read_text())["project"]["version"].split(".")[0])


def breaks(frozen: dict, current: dict) -> list[str]:
    out = []
    for name, spec in sorted(frozen.items()):
        if name not in current:
            out.append(f"tool removed: {name}")
            continue
        now = current[name]
        out += [f"parameter removed: {name}.{p}" for p in spec["params"] if p not in now["params"]]
        out += [f"parameter now required: {name}.{p}" for p in now["required"]
                if p not in spec["required"]]
    return out


def check(snapshot: dict, current: dict, current_major: int) -> list[str]:
    """The problems that fail CI: a broken fleet tool while the fleet major did not go up."""
    if current_major > snapshot["major"]:
        return []
    gone = breaks(snapshot["tools"], current)
    if not gone:
        return []
    return [*gone, f"graphban-fleet {current_major}.x calls these. Restore them, or bump the fleet "
            f"major version and regenerate with GRAPHBAN_UPDATE_CONTRACT=1."]


def frozen_names() -> set[str]:
    return fleet_calls() | set(TOOL_ROLES) | AGENT_LOOP


def test_mcp_fleet_surface_matches_the_frozen_contract():
    current_major = fleet_major()
    if os.environ.get("GRAPHBAN_UPDATE_CONTRACT") == "1":
        SNAPSHOT.write_text(json.dumps(
            {"surface": "mcp-fleet-tools", "versioned_by": "graphban-fleet",
             "major": current_major, "tools": surface(TOOLS, frozen_names())},
            indent=2, sort_keys=True) + "\n")
    snapshot = json.loads(SNAPSHOT.read_text())
    every_tool = surface(TOOLS, {t["name"] for t in TOOLS})
    problems = check(snapshot, every_tool, current_major)
    assert not problems, "\n".join(problems)


def test_every_frozen_name_is_a_real_tool():
    """A name the fleet calls that the box does not serve is a broken fleet today, not a
    contract question — and a snapshot built over it would freeze nothing."""
    served = {t["name"] for t in TOOLS}
    assert frozen_names() - served == set()


def test_the_snapshot_covers_the_loop():
    snapshot = json.loads(SNAPSHOT.read_text())
    assert AGENT_LOOP <= set(snapshot["tools"])
    assert set(TOOL_ROLES) <= set(snapshot["tools"])
    assert "register_agent" in fleet_calls()


# --- the rule itself, on a fixture contract -------------------------------------------------

FROZEN = {"major": 1, "tools": {
    "claim_next": {"params": ["agent_id", "lease_seconds"], "required": []},
    "sign_off": {"params": ["evidence", "id"], "required": ["id"]},
}}


def test_unchanged_passes():
    assert check(FROZEN, dict(FROZEN["tools"]), 1) == []


def test_an_addition_passes():
    current = {**FROZEN["tools"], "new_tool": {"params": ["x"], "required": ["x"]},
               "claim_next": {"params": ["agent_id", "lease_seconds", "skip"], "required": []}}
    assert check(FROZEN, current, 1) == []


@pytest.mark.parametrize("current, needle", [
    ({"sign_off": FROZEN["tools"]["sign_off"]}, "tool removed: claim_next"),
    ({**FROZEN["tools"], "claim_next": {"params": ["agent_id"], "required": []}},
     "parameter removed: claim_next.lease_seconds"),
    ({**FROZEN["tools"], "claim_next": {"params": ["agent_id", "lease_secs"], "required": []}},
     "parameter removed: claim_next.lease_seconds"),
    ({**FROZEN["tools"], "claim_next": {"params": ["agent_id", "lease_seconds"],
                                        "required": ["agent_id"]}},
     "parameter now required: claim_next.agent_id"),
])
def test_a_removal_or_rename_fails_on_the_same_major(current, needle):
    assert needle in check(FROZEN, current, 1)


def test_a_removal_passes_when_the_major_went_up():
    assert check(FROZEN, {}, 2) == []


def test_a_parameter_removed_from_the_real_tools_fails():
    """The sabotage: drop one real parameter from the live manifest."""
    snapshot = json.loads(SNAPSHOT.read_text())
    current = surface(TOOLS, {t["name"] for t in TOOLS})
    current["heartbeat"] = {**current["heartbeat"],
                            "params": [p for p in current["heartbeat"]["params"] if p != "agent_id"]}
    assert "parameter removed: heartbeat.agent_id" in check(snapshot, current, snapshot["major"])
