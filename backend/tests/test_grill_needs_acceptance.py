"""A grill does not complete on a body decompose can read no acceptance from (GRPH-2219).

Found on GRPH-P112: acceptance was written inline in each section as "Acceptance: ..."
prose, with no `## Acceptance` section. The grill completed and froze v1.0. Then
`decompose_prd` filed all five sections `no_acceptance`, `update_prd(section="Acceptance")`
was refused (no such section), a whole-body replace was refused (approved), and a
rebaseline cannot add sections. Nothing could add the list after approval, so the grill
has to hold for it while the body can still be edited.

The grader is forced to resolve every dimension on the first answer, so the only thing
that can hold these grills is the body.
"""
from __future__ import annotations

import json

import pytest

from app.services.platform import Resolved

INLINE = (
    "# A spec\n\n"
    "## D1 — the scanner\n\nRun semgrep over the tree.\n\n"
    "Acceptance: findings land in the finding shape.\n\n"
    "## D2 — the report\n\nList each finding once.\n\n"
    "**Acceptance:** a finding is never listed twice.\n"
)
LISTED = (
    "# A spec\n\n"
    "## D1 — the scanner\n\nRun semgrep over the tree.\n\n"
    "## D2 — the report\n\nList each finding once.\n\n"
    "## Acceptance\n\n"
    "- D1 — the scanner: findings land in the finding shape.\n"
    "- D2 — the report: a finding is never listed twice.\n"
)


@pytest.fixture()
def key(client, auth):
    return client.post("/api/api-keys", json={"name": "griller"}, headers=auth).json()["plaintext"]


@pytest.fixture()
def db(client):
    from app.db import SessionLocal

    s = SessionLocal()
    try:
        yield s
    finally:
        s.close()


@pytest.fixture(autouse=True)
def lenient_grader(monkeypatch):
    """Every dimension resolved from the first answer on."""
    from app.services import prds as prd_svc

    monkeypatch.setattr(prd_svc, "_stub_classification", lambda answers: {
        name: {"outcome": "resolved", "answered_by": 1, "note": "settled"}
        for name in prd_svc.DIMENSIONS
    } if answers else {})


def _prd(client, auth, body):
    r = client.post("/api/prds", json={"title": "Spec", "project_id": "core", "body": body},
                    headers=auth)
    assert r.status_code == 201, r.text
    return r.json()


def _call(client, key, tool, args):
    r = client.post("/api/mcp", json={"jsonrpc": "2.0", "id": 1, "method": "tools/call",
                                      "params": {"name": tool, "arguments": args}},
                    headers={"X-API-Key": key}).json()["result"]
    assert not r.get("isError"), r
    return json.loads(r["content"][0]["text"])


def _status(client, auth, prd):
    return client.get(f"/api/prds/{prd['id']}", headers=auth).json()["status"]


# ---- the P112 failure ---------------------------------------------------------------------
def test_answer_grill_does_not_complete_without_an_acceptance_list(client, auth, key):
    from app.services import prds as prd_svc

    prd = _prd(client, auth, INLINE)
    out = _call(client, key, "answer_grill", {"prd_id": prd["id"], "answer": "All settled."})

    assert out["outstanding"] == [], "every dimension resolved — only the body holds it"
    assert out["complete"] is False
    assert any(q.startswith(prd_svc.ACCEPTANCE_QUESTION) for q in out["outstanding_questions"])
    assert _status(client, auth, prd) != "approved"


def test_grill_prd_asks_for_the_list_and_names_the_inline_lines(client, auth, key):
    from app.services import prds as prd_svc

    prd = _prd(client, auth, INLINE)
    asked = _call(client, key, "grill_prd", {"prd_id": prd["id"]})

    assert prd_svc.ACCEPTANCE_QUESTION in asked["questions"]
    assert "D1 — the scanner" in asked["questions"]
    assert "D2 — the report" in asked["questions"]
    assert prd_svc.ACCEPTANCE_QUESTION in asked["outstanding_questions"][-1]


def test_a_model_grill_that_forgets_it_still_asks(db, monkeypatch):
    """The model reads the body and may not notice what decompose cannot read."""
    from app.services import prds as prd_svc

    prd = prd_svc.create_prd(db, title="Spec", project_id="core", body=INLINE)

    class Chat:
        model = "fake"

        def chat(self, **_kwargs):
            return "- What happens on the failure path?"

    monkeypatch.setattr(prd_svc.platform_svc, "resolve_role",
                        lambda _db, _pid, _role: Resolved("anthropic", Chat(), model="fake"))
    text, _retried = prd_svc.grill_questions(db, prd.id)

    assert text.startswith("- What happens on the failure path?")
    assert prd_svc.ACCEPTANCE_QUESTION in text
    assert "D1 — the scanner" in text


def test_answering_the_question_in_words_does_not_complete_it(client, auth, key):
    """Only a body with the list does. An answer is not a section decompose can read."""
    prd = _prd(client, auth, INLINE)
    _call(client, key, "grill_prd", {"prd_id": prd["id"]})
    out = _call(client, key, "answer_grill",
                {"prd_id": prd["id"], "answer": "1. Fine.\n2. Fine.\n3. Fine.\n4. Fine.\n5. Fine."})
    assert out["complete"] is False
    assert _status(client, auth, prd) != "approved"


def test_adding_the_list_before_approval_lets_it_complete(client, auth, key):
    prd = _prd(client, auth, INLINE)
    _call(client, key, "answer_grill", {"prd_id": prd["id"], "answer": "All settled."})
    r = client.patch(f"/api/prds/{prd['id']}", json={"body": LISTED}, headers=auth)
    assert r.status_code == 200, r.text

    out = _call(client, key, "answer_grill", {"prd_id": prd["id"], "answer": "List added."})
    assert out["complete"] is True, out
    assert out["outstanding_questions"] == []
    assert _status(client, auth, prd) == "approved"


# ---- completes as before -------------------------------------------------------------------
def test_an_acceptance_list_mapping_every_section_completes_as_before(client, auth, key):
    from app.services import prds as prd_svc

    prd = _prd(client, auth, LISTED)
    asked = _call(client, key, "grill_prd", {"prd_id": prd["id"]})
    assert prd_svc.ACCEPTANCE_QUESTION not in asked["questions"]

    # One numbered answer per question the round asked (GRPH-2184).
    answer = "\n".join(f"{i}. Settled." for i in range(1, len(asked["outstanding_questions"]) + 1))
    out = _call(client, key, "answer_grill", {"prd_id": prd["id"], "answer": answer})
    assert out["complete"] is True, out
    assert out["outstanding_questions"] == []
    assert _status(client, auth, prd) == "approved"


def test_a_readable_inline_list_is_acceptance_decompose_files(client, auth, key):
    """`### Acceptance` with list items inside a section is read by decompose."""
    body = ("## Tokens\nUse the teal accent.\n\n### Acceptance\n- the accent is teal\n\n"
            "## Spacing\nEight point grid.\n\n### Acceptance\n- spacing snaps to the grid\n")
    prd = _prd(client, auth, body)
    out = _call(client, key, "answer_grill", {"prd_id": prd["id"], "answer": "All settled."})
    assert out["complete"] is True, out


def test_a_body_with_nothing_to_build_is_not_held(db):
    from app.services import prds as prd_svc

    framing = "# Spec\n\n## Problem\n\nAgents need the git model named.\n"
    assert prd_svc.missing_acceptance(framing) == ""
    assert prd_svc.missing_acceptance(prd_svc.TEMPLATES["standard"]) == ""


def test_a_walk_clause_alone_is_not_build_acceptance():
    from app.services import prds as prd_svc

    body = ("## D1 — the scanner\n\nRun semgrep over the tree.\n\n"
            "## Acceptance\n\n- Walk: the owner runs it on a real repo.\n")
    assert prd_svc.missing_acceptance(body).startswith(prd_svc.ACCEPTANCE_QUESTION)


def test_the_acceptance_heading_is_not_work(db):
    """It says how the other sections are judged. Read as work it was a gap no item could
    close, and a section `close_prd` demanded a disposition for."""
    from app.services import prds as prd_svc

    assert prd_svc.is_implementable_section("Acceptance", "- D1: it works.") is False
    assert prd_svc.is_implementable_section("Acceptance criteria", "- D1: it works.") is False


def test_a_rebaseline_is_not_held(db):
    """A rebaseline cannot add a section, so a PRD approved before this rule without a
    list would otherwise be one no rebaseline could ever complete."""
    from app.services import prds as prd_svc
    from tests.prd_approve import approve

    prd = approve(db, prd_svc.create_prd(db, title="Spec", project_id="core", body=LISTED))
    assert prd.status == "approved"
    prd.body = INLINE  # a legacy body, approved before the rule
    db.commit()
    assert prd_svc.missing_acceptance(prd.body)
    assert prd_svc.acceptance_outstanding(db, prd) == ""
