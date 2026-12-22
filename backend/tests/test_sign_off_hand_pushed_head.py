"""GRPH-2739 — a hand-opened PR's branch head is a known head once CI greened it.

On GRPH-2551 the planner merged origin/main into gb/line-113 and opened PR #3516
by hand. The URL receipt names no commit. No `gbfleet: head is` note names
c662ffe52. CI's `suite_green` records the run's commit (often a merge ref) and
lists the branch head in `range`. `known_heads` read the commit and not the
range, so sign_off at the branch head was refused.

Sabotage: delete the `hand_pushed_heads` call in `fleet.known_heads`.
`test_a_hand_pushed_pr_head_with_suite_green_is_the_head` is refused at HEAD.
The two refusal tests stay refused.
"""
import pytest

from app.models import Item
from app.services import keys as keys_svc

BASE = "7ea90ebebe2b88d263dcae8ca77f84b69cb00300"
OLD = "d959c3a14e61fbda072ecac1cd4271c363913946"   # the head a gbfleet note names
# The run's commit: a merge ref, not the branch head the reviewer checked out.
MERGE_REF = "a11ce00011112222333344445555666677778888"
# The branch head. No gbfleet note names it. CI covered it in the run's range.
HEAD = "c662ffe52ddb0ea4a17e1bb875ed9015db08b0ff"
BRANCH = "gb/head-1"
PR = "https://github.com/asc-me/graphban/pull/3516"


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


@pytest.fixture()
def db(_clean_database):
    from app.db import SessionLocal

    s = SessionLocal()
    try:
        yield s
    finally:
        s.close()


@pytest.fixture()
def key(client, auth):
    proj = client.post("/api/projects", json={"name": "HandPushed"}, headers=auth).json()["id"]
    return client.post("/api/api-keys", json={"name": "head", "project_id": proj},
                       headers=auth).json()["plaintext"]


def _in_review(client, key):
    """An item in review whose only gbfleet-recorded head is OLD, on BRANCH."""
    worker = _ok(client, key, "register_agent",
                 {"branch": BRANCH, "label": "w", "capabilities": {"instance": "w"}})
    _ok(client, key, "create_item", {"title": "a slice", "status": "next", "effort": 1})
    item = _ok(client, key, "claim_next", {"agent_id": worker["agent_id"]})["item"]["id"]
    _ok(client, key, "update_item", {
        "id": item, "agent_id": worker["agent_id"],
        "evidence": [
            {"kind": "note", "detail": f"gbfleet: branch cut from {BASE} (`{BRANCH}`)"},
            {"kind": "note", "detail":
             f"gbfleet: committed {OLD} on `{BRANCH}` by {worker['agent_id']}"},
        ],
    })
    _ok(client, key, "update_item",
        {"id": item, "status": "review", "agent_id": worker["agent_id"]})
    reviewer = _ok(client, key, "register_agent",
                   {"branch": BRANCH, "label": "r", "capabilities": {"instance": "r"}})
    return item, reviewer


def _stamp(db, item_id, *rows):
    row = db.get(Item, keys_svc.resolve_item(db, item_id))
    row.evidence = list(row.evidence or []) + list(rows)
    db.commit()
    return row


def _pr():
    return {"kind": "url", "url": PR,
            "detail": "Planner opened the PR by hand after merging origin/main"}


def _green(*, branch=BRANCH, commit=MERGE_REF, covered=(HEAD, OLD)):
    """A passing suite_green. `commit` is the run's sha; `covered` is its range."""
    return {
        "kind": "attestation", "adapter": "github-actions", "commit": commit,
        "branch": branch,
        "predicates": [{"name": "suite_green", "passed": True,
                        "detail": f"CI passed on {branch}"}],
        "range": list(covered),
    }


def _predicate(client, key, item):
    got = _ok(client, key, "get_item_details", {"id": item})
    signed = [e for e in got["evidence"]
              if e.get("kind") == "attestation" and e.get("adapter") == "fleet.sign_off"]
    return {p["name"]: p for p in signed[-1]["predicates"]}["commit_is_the_head"]


def test_a_hand_pushed_pr_head_with_suite_green_is_the_head(client, key, db):
    """THE criterion. A PR URL, a passing suite_green on the item's branch whose
    range lists a commit no gbfleet note names, and sign_off at that commit passes
    commit_is_the_head."""
    item, reviewer = _in_review(client, key)
    row = _stamp(db, item, _pr(), _green())
    assert row.branch == BRANCH
    notes = " ".join(str(e.get("detail") or "") for e in row.evidence
                     if isinstance(e, dict) and e.get("kind") == "note")
    assert f"gbfleet: head is {HEAD}" not in notes
    assert f"gbfleet: committed {HEAD}" not in notes

    out = _ok(client, key, "sign_off",
              {"id": item, "agent_id": reviewer["agent_id"], "commit": HEAD})

    assert out["status"] == "done"
    pred = _predicate(client, key, item)
    assert pred["passed"] is True and pred["compared"] is True
    assert HEAD[:12] in pred["detail"]


def test_a_head_on_another_branch_is_still_refused(client, key, db):
    """A passing suite_green whose branch is not the item's does not make its
    range a known head, even when the item carries a PR URL."""
    item, reviewer = _in_review(client, key)
    _stamp(db, item, _pr(), _green(branch="gb/elsewhere"))

    res = _rpc(client, key, "sign_off",
               {"id": item, "agent_id": reviewer["agent_id"], "commit": HEAD})

    assert res.get("isError")
    err = res["structuredContent"]["error"]
    assert err["code"] == "conflict"
    assert HEAD[:12] in err["message"]


def test_a_pr_with_no_passing_suite_green_is_still_refused(client, key, db):
    """The PR URL alone is not a head. A failed suite_green is not one either."""
    item, reviewer = _in_review(client, key)
    failed = _green()
    failed["predicates"] = [{"name": "suite_green", "passed": False,
                             "detail": "CI failed"}]
    _stamp(db, item, _pr(), failed)

    res = _rpc(client, key, "sign_off",
               {"id": item, "agent_id": reviewer["agent_id"], "commit": HEAD})

    assert res.get("isError")
    assert res["structuredContent"]["error"]["code"] == "conflict"

    # And a PR with no CI receipt at all.
    item2, reviewer2 = _in_review(client, key)
    _stamp(db, item2, _pr())
    res2 = _rpc(client, key, "sign_off",
                {"id": item2, "agent_id": reviewer2["agent_id"], "commit": HEAD})
    assert res2.get("isError")
    assert res2["structuredContent"]["error"]["code"] == "conflict"
