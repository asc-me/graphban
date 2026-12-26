"""GRPH-2815: GRPH-P141's fleet-behaviour sections get `fleet/` touchpoints, and a
source file brings at most three sibling tests.
"""
from __future__ import annotations

import pytest

from app.services import prds as prd_svc
from tests.decompose_rules import check_sibling_tests
from tests.test_decompose_example_symbols import _describe, _quiet_search
from tests.decompose_call import decompose

# GRPH-P141 (body_hash ce0cbf2a3a46e43d): the four sections the bug names, verbatim,
# with their clauses.
_P141 = """# Build PRDs in blocks

## The block parent

1. A drain delegates a block to one child at tier frontier or higher. The child is the block parent: it holds the block's branch and worktree, its reservation and its claim.
2. The parent builds the cross-cutting pieces itself and delegates the rest. It decides the order, and it may take back a piece a subagent failed.
3. The parent's wall clock is longer than an item child's and is set per block from its size. A block parent that stops (wall clock, crash) is salvaged like any child, and the next parent resumes from the branch with the record of which pieces are done.

## Subagents

1. A subagent gets one piece: its job, its few `file::symbol` touchpoints, the block's relevant acceptance clauses, and the parent's notes. It works in the block's worktree and commits to the block's branch.
2. Pieces that run at the same time have disjoint touchpoints, using the same collision check that keeps items apart (`collision_clusters`). Pieces that share a symbol run one after another.
3. A subagent runs at tier cheap unless the parent marks the piece for a higher tier.
4. A subagent that edits outside its piece's touchpoints is stopped and its piece goes back to the parent. That is the same gate that holds a PR today, applied inside the block.
5. The code-graph neighbours in a piece's brief are read-only context. A subagent that finds a neighbour must change for its piece to work does not edit it: it stops, and the piece goes back to the parent under item 4. The parent then widens the piece or makes that change itself. The block branch is not gated between pieces. Only the block's final head is, by CI and review (Review and merge, item 4).

## Review and merge

1. A block opens one PR when every piece is done and the parent hands it to review.
2. The reviewer reviews the block against the block's acceptance clauses, and each piece's child item names the commits that delivered it, so the reviewer can read piece by piece.
3. A bounce names the pieces it applies to. The parent reworks those pieces or hands them back to subagents; finished pieces are not redone.
4. Consistency after a bounce comes from the existing merge gate, not from re-running finished pieces. CI's `suite_green` and the reviewer's sign-off attest the block's final head, so a reworked piece that breaks a finished one fails CI or review on that head and is bounced again. Finished pieces are re-run only when a bounce names them.

## Ledger and telemetry

1. Each piece is a child item of its block: its own touchpoints, tier, model, attempts, tokens and outcome. A block item is done when its review signs off; its pieces close with it.
2. The tier scorer's measured cells keep coming from pieces, so a cheap model's record on "add a schema field" is measured on that work, not on the whole block.
3. The drain log and the item page show a block's pieces and which are done, running or waiting.

## Acceptance

### The block parent
- A drain delegates a block to one child at tier frontier or above, which holds the block's branch, claim and reservation.
- A block parent that is stopped by its wall clock is salvaged, and the next parent resumes from the branch with finished pieces left done.

### Subagents
- Two pieces with disjoint touchpoints run at the same time in one block; two that share a symbol run one after another.
- A subagent runs at tier cheap unless its piece is marked for a higher tier.
- A subagent that edits a file outside its piece's touchpoints is stopped, and the piece returns to the parent.

### Review and merge
- A block opens one PR when all its pieces are done, and its review is against the block's acceptance clauses.
- A bounce names its pieces, and only those pieces are reworked.

### Ledger and telemetry
- Each piece is recorded as a child item with its own tier, model, attempts, tokens and outcome, and closes when its block is signed off.
- The tier scorer records measured cells for pieces, not for the block as a whole.
- The item page and the drain log show each block's pieces as done, running or waiting.
"""

_FLEET_PY = "backend/app/services/fleet.py"
_FLEET_TESTS = [f"backend/tests/test_{name}.py" for name in (
    "fleet_adversarial_gate",
    "fleet_allocation",
    "fleet_base_commit_gate",
    "fleet_blocker_contract",
    "fleet_bounce",
    "fleet_ceiling",
    "fleet_data_model",
    "fleet_divvy",
    "fleet_enrolment",
    "fleet_gate",
    "fleet_holding_phase",
    "fleet_longpoll",
    "fleet_matrix",
    "fleet_measured",
    "fleet_observations",
    "fleet_policy_roundtrip",
    "fleet_posture",
    "fleet_presence",
    "fleet_profiles",
    "fleet_registry",
    "fleet_retire_wave",
    "fleet_review",
    "fleet_review_diversity",
    "fleet_role_gate",
    "fleet_roles",
    "fleet_roster",
    "fleet_roster_bound",
    "fleet_spawn_independence",
    "fleet_status_line_unready",
    "fleet_status_view",
    "fleet_subagent_independence",
    "fleet_tier_map",
    "fleet_view",
    "fleet_watcher_attempts",
)]


def _file(path, summary=""):
    return {"path": path, "kind": "file", "summary": summary}


def _owns(path, *names):
    return [{"src": path, "dst": f"{path}::{name}", "type": "owns"} for name in names]


_GB = "fleet/src/gbfleet"
_NODES = [
    _file(f"{_GB}/supervisor.py", "`gbfleet up`: spawns a child per seat in its own worktree."),
    _file(f"{_GB}/spawn.py", "Launching a child on a seat and killing it."),
    _file(f"{_GB}/adopt.py", "Live children, so a crashed supervisor can adopt."),
    _file(f"{_GB}/touchpoints.py", "What a worker changed, measured off its worktree."),
    _file(f"{_GB}/drain_outcome.py", "Why a drain ended."),
    _file(f"{_GB}/github_rate.py", "GitHub rate limit."),
    _file("fleet/tests/test_until.py", "salvage, wall clock, spawn, subagent, drain log"),
    _file(_FLEET_PY, "Agents, roles and presence."),
    _file("backend/app/routers/items.py", "`collision_clusters` and item routes."),
    *[_file(path) for path in _FLEET_TESTS],
]
_EDGES = [
    *_owns(f"{_GB}/supervisor.py", "Limits", "child_wall_clock", "salvage"),
    *_owns(f"{_GB}/spawn.py", "spawn_child"),
    *_owns(f"{_GB}/adopt.py", "Salvaged"),
    *_owns(f"{_GB}/touchpoints.py", "measure"),
]


@pytest.fixture
def proposals(client, auth, monkeypatch):
    _quiet_search(monkeypatch)
    prd = client.post("/api/prds", json={"title": "Blocks", "body": _P141},
                      headers=auth).json()
    _describe(prd["id"], _NODES, _EDGES)
    dry = decompose(client, auth, prd["id"])
    return {p["section"]: p for p in dry["proposals"]}


def _supervisor_paths(proposal):
    return [t for t in proposal["touchpoints"] if t.startswith(f"{_GB}/")]


@pytest.mark.parametrize("section", ["The block parent", "Subagents", "Ledger and telemetry"])
def test_a_fleet_behaviour_section_gets_a_fleet_path_and_is_not_blocked(proposals, section):
    """Sabotage: do not call `_supervisor_files` from `propose_touchpoints`."""
    proposal = proposals[section]
    assert _supervisor_paths(proposal), proposal["touchpoint_evidence"]
    assert "no touchpoints" not in (proposal.get("blocker") or ""), proposal["blocker"]


def test_no_proposal_adds_more_than_three_sibling_tests(proposals):
    for section, proposal in proposals.items():
        for row in [proposal, *(proposal.get("sub_items") or [])]:
            tests = [t for t in row["touchpoints"] if t in _FLEET_TESTS]
            assert len(tests) <= 3, (section, tests)


def test_a_source_with_many_prefix_tests_brings_three():
    """Its own test first, then the one the text's words name. Sabotage: drop the slice."""
    files = {_FLEET_PY, *_FLEET_TESTS, "backend/tests/test_fleet.py"}
    assert len(_FLEET_TESTS) > 3
    named = _FLEET_TESTS[-1]
    words = named[len("backend/tests/test_fleet_"):-len(".py")].replace("_", " ")
    out = prd_svc._sibling_tests(_FLEET_PY, files, f"Change the {words}.")
    assert len(out) == 3, out
    assert out[0] == "backend/tests/test_fleet.py"
    assert named in out


def test_one_passing_subagent_mention_places_no_supervisor_file():
    node = type("N", (), {"path": f"{_GB}/spawn.py", "summary": "spawn"})()
    said = "It never hands the piece to a cheap subagent."
    assert prd_svc._supervisor_files([node], [], "Blocks", said) == []
    assert prd_svc._supervisor_files([node], [], "Subagents", "A piece each.")[0][0] == node.path


def test_rule_8_names_a_source_that_brings_more_than_three_tests():
    rows = [{"path": path, "evidence": f"sibling test of `{_FLEET_PY}`"}
            for path in _FLEET_TESTS[:4]]
    found = check_sibling_tests({"section": "Review and merge", "touchpoint_evidence": rows})
    assert [f.rule for f in found] == ["8"], found
    assert check_sibling_tests({"section": "x", "touchpoint_evidence": rows[:3]}) == []
