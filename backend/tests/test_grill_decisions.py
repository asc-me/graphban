"""AL-69: grill decisions become candidate memory shards (the preservation
principle) — flowing through the AL-49 review boundary and AL-50 clustering."""


HISTORY = [
    {"role": "agent", "text": "What is out of scope for v1?"},
    {"role": "user", "text": "Mobile and offline mode are out of scope for v1."},
    {"role": "agent", "text": "Failure mode on bad input?"},
    {"role": "user", "text": "Reject with a typed validation error and a repair hint."},
    {"role": "user", "text": "ok"},  # too short → not a decision
]


def _login(client, email="alex@ascme-labs.com"):
    r = client.post("/api/auth/login", json={"email": email, "password": "graphban"})
    return {"Authorization": f"Bearer {r.json()['access_token']}"}


def _prd(client, auth):
    return client.post("/api/prds", json={"title": "Decisions", "project_id": "core"}, headers=auth).json()


def test_grill_apply_captures_decisions_as_candidates(client, auth):
    prd = _prd(client, auth)
    r = client.post(f"/api/prds/{prd['id']}/grill/apply", json={"history": HISTORY}, headers=auth).json()
    assert r["decisions_captured"] == 2  # the two substantive answers, not "ok"

    # They're candidate shards, origin agent:grill, sourced to the PRD — and hidden
    # from the default retrieval path until a human publishes them (AL-49).
    cands = client.get("/api/memory/candidates?project_id=core", headers=auth).json()
    grill = [c for c in cands if c["source"] == f"grill: {prd['id']}"]
    assert len(grill) == 2
    assert all(c["status"] == "candidate" and c["origin"] == "agent:grill" for c in grill)
    assert any("Mobile and offline" in c["text"] for c in grill)


def test_reapply_is_deduped(client, auth):
    prd = _prd(client, auth)
    client.post(f"/api/prds/{prd['id']}/grill/apply", json={"history": HISTORY}, headers=auth)
    second = client.post(f"/api/prds/{prd['id']}/grill/apply", json={"history": HISTORY}, headers=auth).json()
    assert second["decisions_captured"] == 0  # same answers → no duplicates
    cands = client.get("/api/memory/candidates?project_id=core", headers=auth).json()
    assert len([c for c in cands if c["source"] == f"grill: {prd['id']}"]) == 2


def test_capture_is_audited(client, auth):
    prd = _prd(client, auth)
    client.post(f"/api/prds/{prd['id']}/grill/apply", json={"history": HISTORY}, headers=auth)
    actions = [e["action"] for e in client.get("/api/events?project_id=core", headers=auth).json()["results"]]
    assert "grill_capture" in actions


def test_no_answers_captures_nothing(client, auth):
    prd = _prd(client, auth)
    r = client.post(f"/api/prds/{prd['id']}/grill/apply",
                    json={"history": [{"role": "agent", "text": "a question?"}]}, headers=auth).json()
    assert r["decisions_captured"] == 0


# ---- GRPH-2246: an uncited verdict does not reopen a cited, settled one ----------------
import json  # noqa: E402

import pytest  # noqa: E402

from app.services import prds as prd_svc  # noqa: E402
from app.services.platform import Resolved  # noqa: E402


@pytest.fixture()
def grader(monkeypatch):
    """A configured (non-stub) chat grader whose reply the test sets per round."""
    reply = {"payload": "{}"}

    class _Chat:
        def chat(self, **kw):
            return reply["payload"]

    monkeypatch.setattr(prd_svc.platform_svc, "resolve_chat",
                        lambda db, pid: Resolved("anthropic", _Chat()))
    return reply


def _qa(n: int) -> list[dict]:
    out = []
    for i in range(n):
        out += [{"role": "agent", "text": f"Question {i}?"},
                {"role": "user", "text": f"A substantive answer about topic {i}."}]
    return out


def _round(client, auth, prd_id, grader, verdicts, n_answers):
    grader["payload"] = json.dumps(verdicts)
    r = client.post(f"/api/prds/{prd_id}/grill/apply", json={"history": _qa(n_answers)}, headers=auth)
    assert r.status_code == 200, r.text
    return client.get(f"/api/prds/{prd_id}/grill", headers=auth).json()["dimensions"]


_OPEN = {"failure_modes": {"outcome": "unanswered", "note": "not yet"},
         "contracts": {"outcome": "unanswered", "note": "not yet"},
         "open_decisions": {"outcome": "unanswered", "note": "not yet"}}


def test_an_uncited_settled_verdict_keeps_the_stored_cited_one(client, auth, grader):
    prd = _prd(client, auth)
    first = _round(client, auth, prd["id"], grader, {
        "scope_edges": {"outcome": "resolved", "note": "v1 is web only", "answered_by": 3},
        **_OPEN}, 3)
    assert first["scope_edges"]["outcome"] == "resolved"
    before = dict(first["scope_edges"])
    assert "from answer 3" in before["note"]

    # The grader still calls it settled but leaves out the answer number.
    after = _round(client, auth, prd["id"], grader, {
        "scope_edges": {"outcome": "resolved", "note": "settled"}, **_OPEN}, 4)
    assert after["scope_edges"] == before


def test_an_uncited_verdict_with_nothing_stored_is_unanswered(client, auth, grader):
    prd = _prd(client, auth)
    dims = _round(client, auth, prd["id"], grader, {
        "scope_edges": {"outcome": "resolved", "note": "settled", "answered_by": "three"},
        **_OPEN}, 2)
    assert dims["scope_edges"]["outcome"] == "unanswered"
    assert dims["scope_edges"]["note"].startswith("no answer cited for this dimension")


def test_an_unanswered_verdict_still_reopens_a_resolved_one(client, auth, grader):
    prd = _prd(client, auth)
    _round(client, auth, prd["id"], grader, {
        "scope_edges": {"outcome": "resolved", "note": "web only", "answered_by": 1}, **_OPEN}, 1)
    dims = _round(client, auth, prd["id"], grader, {
        "scope_edges": {"outcome": "unanswered", "note": "contradicted later"}, **_OPEN}, 2)
    assert dims["scope_edges"]["outcome"] == "unanswered"


def test_a_citation_to_a_missing_answer_is_unchanged(client, auth, grader):
    prd = _prd(client, auth)
    _round(client, auth, prd["id"], grader, {
        "scope_edges": {"outcome": "resolved", "note": "web only", "answered_by": 1}, **_OPEN}, 1)
    dims = _round(client, auth, prd["id"], grader, {
        "scope_edges": {"outcome": "resolved", "note": "web only", "answered_by": 9}, **_OPEN}, 2)
    assert dims["scope_edges"]["outcome"] == "unanswered"
    assert "cited answer 9 does not exist" in dims["scope_edges"]["note"]
