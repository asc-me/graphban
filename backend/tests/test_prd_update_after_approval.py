"""`update_prd` on an approved PRD is refused, never applied outside the baseline (GRPH-2010).

Seen on GRPH-P105: owner answers were folded one at a time — `update_prd(section)` then
`answer_grill`, per answer. The first `answer_grill` that completed the grill approved the
PRD and froze its baseline; the next three section edits returned success and changed the
live body, but the frozen v1.0 row did not contain them. Nothing in those replies said the
PRD was approved, so completeness and decompose read a baseline missing three decisions.

The way to change an approved PRD is `request_rebaseline`: it re-opens the grill, and the
edit is frozen into a new baseline when the grill completes.
"""
import json

import pytest

from app.services import prds as prd_svc

BODY = "# Spec\n\n## Decisions\n\nNone yet.\n\n## Scope\n\nThe tool.\n"
# A grill completes only on a body with an acceptance list (GRPH-2219).
BODY += "\n## Acceptance\n\n- Decisions: built as the section says.\n- Scope: built as the section says.\n"


@pytest.fixture()
def agent_key(client, auth):
    r = client.post("/api/api-keys", json={"name": "folder", "scopes": ["read", "write"]},
                    headers=auth)
    return r.json()["plaintext"]


@pytest.fixture()
def prd(client, auth):
    r = client.post("/api/prds", json={"title": "Fold", "body": BODY, "project_id": "core"},
                    headers=auth)
    assert r.status_code in (200, 201), r.text
    return r.json()["id"]


def _mcp(client, key, tool, args):
    r = client.post("/api/mcp",
                    json={"jsonrpc": "2.0", "id": 1, "method": "tools/call",
                          "params": {"name": tool, "arguments": args}},
                    headers={"X-API-Key": key})
    result = r.json()["result"]
    if result.get("isError"):
        return {"__ERR__": result["structuredContent"]["error"],
                "__TEXT__": result["content"][0]["text"]}
    return json.loads(result["content"][0]["text"])


def _get(client, auth, prd_id):
    return client.get(f"/api/prds/{prd_id}", headers=auth).json()


def _fold(client, key, prd_id, text):
    """Fold one owner answer into the body, the way the P105 session did."""
    return _mcp(client, key, "update_prd",
                {"prd_id": prd_id, "section": "Decisions", "body": text})


def _answer(client, key, prd_id, text):
    return _mcp(client, key, "answer_grill", {"prd_id": prd_id, "answer": text})


def _grill_until_one_short(client, key, prd_id):
    """Fold-then-answer until exactly one answer is left before the grill completes."""
    for i in range(len(prd_svc.DIMENSIONS) - 1):
        assert "__ERR__" not in _fold(client, key, prd_id, f"Decision {i}.")
        out = _answer(client, key, prd_id, f"Owner decision {i}, substantively.")
        assert out["complete"] is False


def _baseline_body(prd_id):
    from app.db import SessionLocal

    s = SessionLocal()
    try:
        return prd_svc.baseline_of(s, prd_svc.get_prd(s, prd_id).id).body
    finally:
        s.close()


def test_the_fold_after_the_grill_completes_is_refused_not_silently_applied(
        client, auth, agent_key, prd):
    """The P105 sequence. Answer A completes the grill; folding answer B must be refused,
    loudly, rather than land in the live body and be missing from the baseline."""
    _grill_until_one_short(client, agent_key, prd)

    # Answer A: folded while the PRD is still in review, then recorded — this completes it.
    assert "__ERR__" not in _fold(client, agent_key, prd, "Holdout: ten percent.")
    done = _answer(client, agent_key, prd, "Holdout is ten percent of runs.")
    assert done["complete"] is True
    assert _get(client, auth, prd)["status"] == "approved"
    frozen = _get(client, auth, prd)["body"]
    assert "Holdout: ten percent." in _baseline_body(prd)

    # Answer B: the fold is refused, names the status, and points at request_rebaseline.
    err = _fold(client, agent_key, prd, "Holdout: ten percent. Export: --export <path>.")
    assert err.get("__ERR__"), err
    assert err["__ERR__"]["code"] == "conflict", err
    assert "approved" in err["__TEXT__"] and "request_rebaseline" in err["__TEXT__"]

    # And nothing moved: not the live body, not the baseline.
    assert _get(client, auth, prd)["body"] == frozen
    assert "--export" not in _baseline_body(prd)


def test_rest_refuses_the_same_edit(client, auth, agent_key, prd):
    _grill_until_one_short(client, agent_key, prd)
    _answer(client, agent_key, prd, "The last answer.")
    frozen = _get(client, auth, prd)
    assert frozen["status"] == "approved"

    r = client.patch(f"/api/prds/{prd}", json={"body": BODY + "\n## Later\n\nMore.\n"},
                     headers=auth)
    assert r.status_code == 409, r.text
    assert "approved" in r.text and "request_rebaseline" in r.text
    assert _get(client, auth, prd)["body"] == frozen["body"]


def test_an_echoed_body_and_a_title_change_are_not_edits(client, auth, agent_key, prd):
    """Only a CHANGED body is outside the baseline. An unchanged echo or a rename is not."""
    _grill_until_one_short(client, agent_key, prd)
    _answer(client, agent_key, prd, "The last answer.")
    body = _get(client, auth, prd)["body"]

    r = client.patch(f"/api/prds/{prd}", json={"body": body, "title": "Renamed"},
                     headers=auth)
    assert r.status_code == 200, r.text
    assert _get(client, auth, prd)["title"] == "Renamed"


def test_after_request_rebaseline_the_fold_goes_through(client, auth, agent_key, prd):
    """The refusal names the way forward, and the way forward works."""
    _grill_until_one_short(client, agent_key, prd)
    _answer(client, agent_key, prd, "The last answer.")
    assert _get(client, auth, prd)["status"] == "approved"

    out = _mcp(client, agent_key, "request_rebaseline",
               {"prd_id": prd, "reason_type": "correction",
                "reason": "Three owner decisions were folded after the grill completed."})
    assert "__ERR__" not in out, out
    assert "__ERR__" not in _fold(client, agent_key, prd, "Export: --export <path>.")
    assert "--export <path>" in _get(client, auth, prd)["body"]
