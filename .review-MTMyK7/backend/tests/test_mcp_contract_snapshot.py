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
Regenerating can only ADD at an unchanged major: update mode runs the same check against the
snapshot already on disk FIRST and writes nothing while it reports a break, so freezing a new
tool cannot carry a removal into the contract. What it writes at an unchanged major is every
tool the old snapshot names ∪ the frozen set, each at its live shape — so a tool gbfleet no
longer calls is still in it. Only a fleet major above the snapshot's lets an entry leave.

A fleet major bump must re-stamp the snapshot in the same change
(`test_the_snapshot_is_stamped_at_the_current_fleet_major`). Without that, a snapshot left
at the old major would admit every later break for the whole life of the new major.

What no test can see is a hand edit: an entry deleted from `mcp_contract.json` while `major`
in it is unchanged did not come from update mode. Refuse it in review.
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
UPDATE_ENV = "GRAPHBAN_UPDATE_CONTRACT"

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
            f"major version and regenerate with {UPDATE_ENV}=1."]


def frozen_names() -> set[str]:
    return fleet_calls() | set(TOOL_ROLES) | AGENT_LOOP


def regenerated(old: dict | None, every_tool: dict, names: set[str], current_major: int) -> dict:
    """What update mode writes. Raises instead of returning while `old` still binds.

    `every_tool` is the live surface of all of `TOOLS`; `names` is the frozen set as computed
    today. At an unchanged major the old snapshot is checked first: a break refuses the write,
    so regenerating cannot launder it. What is written is then the old snapshot's tools ∪
    `names` — a tool gbfleet stopped calling stays. Only a fleet major above the old
    snapshot's starts over from `names`.
    """
    keep = set(names)
    if old is not None and current_major <= old["major"]:
        problems = check(old, every_tool, current_major)
        if problems:
            raise AssertionError("refusing to regenerate the contract:\n" + "\n".join(problems))
        keep |= set(old["tools"])
    return {"surface": "mcp-fleet-tools", "versioned_by": "graphban-fleet",
            "major": current_major,
            "tools": {n: every_tool[n] for n in sorted(keep) if n in every_tool}}


def live_surface() -> dict[str, dict[str, list[str]]]:
    return surface(TOOLS, {t["name"] for t in TOOLS})


def test_mcp_fleet_surface_matches_the_frozen_contract():
    every_tool, now = live_surface(), fleet_major()
    if os.environ.get(UPDATE_ENV) == "1":
        old = json.loads(SNAPSHOT.read_text()) if SNAPSHOT.exists() else None
        new = regenerated(old, every_tool, frozen_names(), now)  # raises before any write
        SNAPSHOT.write_text(json.dumps(new, indent=2, sort_keys=True) + "\n")
    snapshot = json.loads(SNAPSHOT.read_text())
    problems = check(snapshot, every_tool, now)
    assert not problems, "\n".join(problems)


def test_the_snapshot_is_stamped_at_the_current_fleet_major():
    """A fleet major bump re-stamps the snapshot in the same change. A snapshot left at the
    old major would make `check` admit every break from then on."""
    snapshot = json.loads(SNAPSHOT.read_text())
    assert snapshot["major"] == fleet_major(), (
        f"graphban-fleet is at major {fleet_major()} and the MCP contract snapshot was taken "
        f"at {snapshot['major']}. Regenerate it in this change with {UPDATE_ENV}=1.")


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
    current = live_surface()
    current["heartbeat"] = {**current["heartbeat"],
                            "params": [p for p in current["heartbeat"]["params"] if p != "agent_id"]}
    assert "parameter removed: heartbeat.agent_id" in check(snapshot, current, snapshot["major"])


# --- update mode cannot launder a break -----------------------------------------------------

def test_regenerating_refuses_a_break_on_the_same_major():
    live = {"sign_off": FROZEN["tools"]["sign_off"], "claim_work": FROZEN["tools"]["claim_next"]}
    with pytest.raises(AssertionError, match="tool removed: claim_next"):
        regenerated(FROZEN, live, {"sign_off", "claim_work"}, 1)
    live = {**FROZEN["tools"], "claim_next": {"params": ["agent_id"], "required": []}}
    with pytest.raises(AssertionError, match="parameter removed: claim_next.lease_seconds"):
        regenerated(FROZEN, live, set(live), 1)


def test_regenerating_keeps_a_tool_the_fleet_stopped_calling():
    """The frozen set today no longer names `claim_next` (gbfleet stopped calling it). The box
    still serves it, an installed fleet still calls it, so it stays in the contract."""
    live = {**FROZEN["tools"], "new_tool": {"params": ["x"], "required": []}}
    new = regenerated(FROZEN, live, {"sign_off", "new_tool"}, 1)
    assert set(new["tools"]) == {"claim_next", "sign_off", "new_tool"}
    assert check(FROZEN, new["tools"], 1) == []


def test_regenerating_after_a_major_bump_lets_a_tool_leave():
    live = {"sign_off": FROZEN["tools"]["sign_off"]}
    new = regenerated(FROZEN, live, {"sign_off"}, 2)
    assert new["major"] == 2 and set(new["tools"]) == {"sign_off"}


def _sabotaged_update(monkeypatch, tmp_path, *, now: int):
    """Run the live test in update mode against a copy of the real snapshot, with one real
    parameter gone from the manifest. Returns (the copy's path, its text before)."""
    import sys

    me = sys.modules[__name__]
    copy = tmp_path / "mcp_contract.json"
    copy.write_text(SNAPSHOT.read_text())
    live = live_surface()
    live["heartbeat"] = {**live["heartbeat"],
                         "params": [p for p in live["heartbeat"]["params"] if p != "agent_id"]}
    monkeypatch.setattr(me, "SNAPSHOT", copy)
    monkeypatch.setattr(me, "live_surface", lambda: live)
    monkeypatch.setattr(me, "fleet_major", lambda: now)
    monkeypatch.setenv(UPDATE_ENV, "1")
    return copy, copy.read_text()


def test_update_mode_refuses_a_same_major_removal_and_writes_nothing(monkeypatch, tmp_path):
    """The bounce on this item: update mode used to overwrite the snapshot BEFORE checking,
    so regenerating stamped the break into the contract and the next plain run was green."""
    stamped = json.loads(SNAPSHOT.read_text())["major"]
    copy, before = _sabotaged_update(monkeypatch, tmp_path, now=stamped)
    with pytest.raises(AssertionError, match="parameter removed: heartbeat.agent_id"):
        test_mcp_fleet_surface_matches_the_frozen_contract()
    assert copy.read_text() == before
    # and the plain run after it is still red: nothing was laundered.
    monkeypatch.delenv(UPDATE_ENV)
    with pytest.raises(AssertionError, match="parameter removed: heartbeat.agent_id"):
        test_mcp_fleet_surface_matches_the_frozen_contract()


def test_update_mode_keeps_a_frozen_tool_gbfleet_no_longer_calls(monkeypatch, tmp_path):
    """Regenerating used to rebuild from `frozen_names()` alone and drop it."""
    import sys

    me = sys.modules[__name__]
    frozen_before = set(json.loads(SNAPSHOT.read_text())["tools"])
    assert len(frozen_before) > 1
    copy = tmp_path / "mcp_contract.json"
    copy.write_text(SNAPSHOT.read_text())
    monkeypatch.setattr(me, "SNAPSHOT", copy)
    monkeypatch.setattr(me, "frozen_names", lambda: {"register_agent"})
    monkeypatch.setenv(UPDATE_ENV, "1")
    test_mcp_fleet_surface_matches_the_frozen_contract()
    assert set(json.loads(copy.read_text())["tools"]) == frozen_before


def test_update_mode_writes_the_removal_once_the_major_went_up(monkeypatch, tmp_path):
    stamped = json.loads(SNAPSHOT.read_text())["major"]
    copy, _ = _sabotaged_update(monkeypatch, tmp_path, now=stamped + 1)
    test_mcp_fleet_surface_matches_the_frozen_contract()
    written = json.loads(copy.read_text())
    assert written["major"] == stamped + 1
    assert "agent_id" not in written["tools"]["heartbeat"]["params"]
    test_the_snapshot_is_stamped_at_the_current_fleet_major()
