"""GRPH-2429 — a merge-from-main commit becomes a known head, so sign_off at it passes.

Seen on drain GBC-L1 (2026-12-06): GBC-417 was sent back because its PR conflicted with
main. The next child merged main as 620cfe8, pushed, and handed off; CI attested 620cfe8
green and the reviewer found nothing wrong, but `sign_off` was refused — the only head the
ledger knew was d2db79c, the pre-merge commit. The merge landed between two lease beats, so
no `gbfleet: committed` note named it, and the two supervisor records that did name it —
the reap's `build_outcome` and the supervisor's own `merged_trunk` — were never read as heads.

Sabotage: delete the `recorded_heads` loop in `fleet.known_heads`.
`test_a_branch_reopened_for_a_conflict_signs_off_at_its_merge_commit` and
`test_the_supervisors_own_trunk_merge_is_a_known_head` are refused at the merge commit.
Restoring `committed_by(evidence, who)` in `_record_lease` fails
`test_a_second_commit_by_the_same_child_is_recorded`.
"""
import pytest

from app.models import Item
from app.services import fleet as fleet_svc
from app.services.items import COMMITTED_MARKER, HEAD_MARKER, recorded_heads

BASE = "7ea90ebebe2b88d263dcae8ca77f84b69cb00300"
OLD = "d2db79c0aa11bb22cc33dd44ee55ff6677889900"     # the head that conflicts with main
MERGE = "620cfe81122334455667788990aabbccddeeff00"   # main merged in, CI green, reviewed


def _rpc(client, key, tool, args=None):
    return client.post(
        "/api/mcp",
        json={"jsonrpc": "2.0", "id": 1, "method": "tools/call",
              "params": {"name": tool, "arguments": args or {}}},
        headers={"X-API-Key": key},
    ).json()["result"]


def _ok(client, key, tool, args=None):
    res = _rpc(client, key, tool, args)
    assert not res.get("isError"), res
    return res["structuredContent"]


def _post(client, key, **body):
    got = client.post("/api/fleet/observations", json=body, headers={"X-API-Key": key})
    assert got.status_code == 200, got.text
    return got.json()


@pytest.fixture()
def db(_clean_database):
    from app.db import SessionLocal

    s = SessionLocal()
    try:
        yield s
    finally:
        s.close()


def _wave(client, auth, db):
    """A project, a hand key, a wave planner key, and an item a wave seat is bound to."""
    proj = client.post("/api/projects", json={"name": "HeadsAfterMerge"},
                       headers=auth).json()["id"]
    hand = client.post("/api/api-keys", json={"name": "hand", "project_id": proj},
                       headers=auth).json()["plaintext"]
    minted = client.post("/api/fleet/keys",
                         json={"project_id": proj, "role": "planner", "wave": "wave-1"},
                         headers=auth)
    assert minted.status_code == 201, minted.text
    planner = minted.json()["plaintext"]
    item = _ok(client, hand, "create_item",
               {"title": "a conflicting slice", "status": "next", "effort": 1})["id"]
    fleet_svc.issue_enrolment(db, project_id=proj, role="worker", wave="wave-1",
                              item_id=item)
    return hand, planner, item


def _agent(client, hand, name):
    return _ok(client, hand, "register_agent",
               {"label": name, "branch": "gb/c", "capabilities": {"instance": name}})["agent_id"]


def _built_at_old(client, hand, planner, item):
    """First attempt: built at OLD (the lease named it), moved to review."""
    first = _agent(client, hand, "first")
    assert _ok(client, hand, "claim_next", {"agent_id": first})["item"]["id"] == item
    _post(client, planner, item_id=item, kind="cut_from", branch="gb/c", base=BASE)
    _post(client, planner, item_id=item, kind="lease", branch="gb/c", agent_id=first,
          commit=OLD)
    _ok(client, hand, "update_item", {"id": item, "status": "review", "agent_id": first})
    return first


def _heads(db, item):
    db.expire_all()
    return fleet_svc.known_heads(db.get(Item, item))


def test_a_branch_reopened_for_a_conflict_signs_off_at_its_merge_commit(client, auth, db):
    """THE criterion. Sent back for a conflict, rebuilt as a merge from main that no lease
    beat saw, recorded by the reap's build outcome — and signed off at that commit."""
    hand, planner, item = _wave(client, auth, db)
    _built_at_old(client, hand, planner, item)
    _post(client, planner, item_id=item, kind="behind_conflict", branch="gb/c",
          reason="Branch gb/c conflicts with origin/main (a.txt).")
    db.expire_all()
    assert db.get(Item, item).status == "next"

    second = _agent(client, hand, "second")
    assert _ok(client, hand, "claim_next", {"agent_id": second})["item"]["id"] == item
    # The child merged main and handed off inside one beat interval: no lease names MERGE.
    _ok(client, hand, "update_item", {"id": item, "status": "review", "agent_id": second})
    assert MERGE not in _heads(db, item), "precondition: only the reap can name the merge"
    _post(client, planner, item_id=item, kind="build_outcome", branch="gb/c",
          outcome="committed", commit=MERGE)
    assert MERGE in _heads(db, item)

    reviewer = _agent(client, hand, "reviewer")
    out = _ok(client, hand, "sign_off", {"id": item, "agent_id": reviewer, "commit": MERGE})
    assert out["status"] == "done"
    got = _ok(client, hand, "get_item_details", {"id": item})
    signed = [e for e in got["evidence"]
              if e.get("kind") == "attestation" and e.get("adapter") == "fleet.sign_off"]
    head = {p["name"]: p for p in signed[-1]["predicates"]}["commit_is_the_head"]
    assert head["passed"] is True and head["compared"] is True


def test_the_supervisors_own_trunk_merge_is_a_known_head(client, auth, db):
    """`propose_branch` merges the trunk into a behind branch and pushes the merge commit.
    The `merged_trunk` note names it, so the reviewer can attest what the PR now carries."""
    hand, planner, item = _wave(client, auth, db)
    _built_at_old(client, hand, planner, item)
    why = ("merged origin/main@0123456789ab into the branch before proposing "
           "(1 behind; shared files: a.txt)")
    _post(client, planner, item_id=item, kind="merged_trunk", branch="gb/c", reason=why,
          commit=MERGE)
    notes = [e["detail"] for e in _ok(client, hand, "get_item_details", {"id": item})["evidence"]
             if e.get("kind") == "note"]
    assert f"gbfleet: `gb/c`: {why}; {HEAD_MARKER}{MERGE}" in notes
    assert _heads(db, item)[-1] == MERGE

    reviewer = _agent(client, hand, "reviewer")
    out = _ok(client, hand, "sign_off", {"id": item, "agent_id": reviewer, "commit": MERGE})
    assert out["status"] == "done"


def test_a_commit_nobody_recorded_is_still_refused(client, auth, db):
    """The fix widens what is recorded, not what is accepted: an unrecorded sha is refused."""
    hand, planner, item = _wave(client, auth, db)
    _built_at_old(client, hand, planner, item)
    _post(client, planner, item_id=item, kind="merged_trunk", branch="gb/c",
          reason="merged origin/main@0123456789ab into the branch before proposing",
          commit=MERGE)
    reviewer = _agent(client, hand, "reviewer")
    res = _rpc(client, hand, "sign_off",
               {"id": item, "agent_id": reviewer, "commit": "f" * 40})
    assert res.get("isError")
    assert res["structuredContent"]["error"]["code"] == "conflict"


def test_a_stranded_build_does_not_name_a_head(client, auth, db):
    """A salvage nobody proposes is not a head: attesting it would vouch for an unproposed
    branch. Only `committed` carries the marker."""
    hand, planner, item = _wave(client, auth, db)
    _built_at_old(client, hand, planner, item)
    _post(client, planner, item_id=item, kind="build_outcome", branch="gb/c-salvage",
          outcome="stranded", commit=MERGE, reason="salvaged by gbfleet")
    assert MERGE not in _heads(db, item)
    assert recorded_heads(_ok(client, hand, "get_item_details", {"id": item})["evidence"]) == []


def test_a_second_commit_by_the_same_child_is_recorded(client, auth, db):
    """The lease note was written once per agent, so a child that merged main after its
    first commit never had the merge named. Now each new sha is named once."""
    hand, planner, item = _wave(client, auth, db)
    child = _agent(client, hand, "child")
    _ok(client, hand, "claim_next", {"agent_id": child})
    _post(client, planner, item_id=item, kind="cut_from", branch="gb/c", base=BASE)
    for sha in (OLD, OLD, MERGE, MERGE):
        assert _post(client, planner, item_id=item, kind="lease", branch="gb/c",
                     agent_id=child, commit=sha)["extended"] is True
    notes = [e["detail"] for e in _ok(client, hand, "get_item_details", {"id": item})["evidence"]
             if COMMITTED_MARKER in str(e.get("detail") or "")]
    assert notes == [f"{COMMITTED_MARKER}{OLD} on `gb/c` by {child}",
                     f"{COMMITTED_MARKER}{MERGE} on `gb/c` by {child}"]
    assert MERGE in _heads(db, item)
