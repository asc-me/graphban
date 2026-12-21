"""A grill asks what a per-cycle drain feature costs on each run mode (GRPH-2616).

Found on GRPH-P130: "Cross-project waits" said what a wait does but never which items a
drain checks or what that costs. `--line` and `--drain` runs have no single PRD, so the
builder walked every open item in the project every cycle (GRPH-2614), met every
acceptance clause as written, and killed the line drains.

The grader is forced to resolve every dimension on the first answer, so the only thing
that can hold these grills is the body.
"""
from __future__ import annotations

import json

import pytest

from app.services.platform import Resolved

PER_CYCLE = (
    "# Waits\n\n"
    "## D1 — Cross-project waits\n\n"
    "On every cycle the drain checks each wait in `fleet/src/gbfleet/until.py` and clears "
    "it when the other item merges.\n\n"
    "## Acceptance\n\n"
    "- D1 — Cross-project waits: a wait clears when the other item merges.\n"
)
STATED = (
    "# Waits\n\n"
    "## D1 — Cross-project waits\n\n"
    "On every cycle the drain checks each wait in `fleet/src/gbfleet/until.py` and clears "
    "it when the other item merges.\n\n"
    "Scope and cost: a `--prd` run reads that PRD's items with waits; a `--line` run reads "
    "the line's items; a `--drain` run reads the items of the scopes in the drain. One "
    "list call per cycle in each case, never a whole-project scan.\n\n"
    "## Acceptance\n\n"
    "- D1 — Cross-project waits: a wait clears when the other item merges.\n"
)
# Every run mode, and no call-count word. `_CALL_COST` is the half the other fixtures
# never isolate: PER_CYCLE names none of the modes, STATED names a call (GRPH-2645).
MODES_NO_COUNT = (
    "# Waits\n\n"
    "## D1 — Cross-project waits\n\n"
    "On every cycle the drain checks each wait in `fleet/src/gbfleet/until.py` and clears "
    "it when the other item merges.\n\n"
    "Scope: a `--prd` run reads that PRD's items with waits; a `--line` run reads "
    "the line's items; a `--drain` run reads the items of the scopes in the drain. "
    "It never walks the whole project.\n\n"
    "## Acceptance\n\n"
    "- D1 — Cross-project waits: a wait clears when the other item merges.\n"
)
NO_DRAIN = (
    "# Tokens\n\n"
    "## D1 — Tokens\n\nUse the teal accent on the board.\n\n"
    "## Acceptance\n\n"
    "- D1 — Tokens: the accent is teal.\n"
)


@pytest.fixture()
def key(client, auth):
    return client.post("/api/api-keys", json={"name": "griller"}, headers=auth).json()["plaintext"]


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


# ---- the P130 failure ----------------------------------------------------------------------
def test_grill_prd_asks_per_cycle_cost_for_each_run_mode(client, auth, key):
    from app.services import prds as prd_svc

    prd = _prd(client, auth, PER_CYCLE)
    asked = _call(client, key, "grill_prd", {"prd_id": prd["id"]})

    assert prd_svc.DRAIN_COST_QUESTION in asked["questions"]
    for mode in ("--prd", "--line", "--drain"):
        assert mode in prd_svc.DRAIN_COST_QUESTION
    assert "D1 — Cross-project waits" in asked["questions"]


def test_a_per_cycle_section_does_not_complete_until_it_states_the_cost(client, auth, key):
    from app.services import prds as prd_svc

    prd = _prd(client, auth, PER_CYCLE)
    out = _call(client, key, "answer_grill", {"prd_id": prd["id"], "answer": "All settled."})
    assert out["outstanding"] == [], "every dimension resolved — only the body holds it"
    assert out["complete"] is False
    assert any(prd_svc.DRAIN_COST_QUESTION in q for q in out["outstanding_questions"])
    assert _status(client, auth, prd) != "approved"


def test_answering_in_words_does_not_complete_it(client, auth, key):
    """Only the section stating it does: the builder reads the section, not the transcript."""
    prd = _prd(client, auth, PER_CYCLE)
    _call(client, key, "grill_prd", {"prd_id": prd["id"]})
    out = _call(client, key, "answer_grill", {
        "prd_id": prd["id"],
        "answer": "1. --prd reads the PRD, --line the line, --drain the drain; one call each."
                  "\n2. Fine.\n3. Fine.\n4. Fine.\n5. Fine."})
    assert out["complete"] is False
    assert _status(client, auth, prd) != "approved"


def test_stating_it_in_the_section_lets_it_complete(client, auth, key):
    prd = _prd(client, auth, PER_CYCLE)
    _call(client, key, "answer_grill", {"prd_id": prd["id"], "answer": "All settled."})
    r = client.patch(f"/api/prds/{prd['id']}", json={"body": STATED}, headers=auth)
    assert r.status_code == 200, r.text

    out = _call(client, key, "answer_grill", {"prd_id": prd["id"], "answer": "Cost stated."})
    assert out["complete"] is True, out
    assert out["outstanding_questions"] == []
    assert _status(client, auth, prd) == "approved"


def test_naming_the_run_modes_without_a_call_count_stays_held(client, auth, key):
    """Naming `--prd`, `--line` and `--drain` is not a call count (GRPH-2645)."""
    from app.services import prds as prd_svc

    held = prd_svc.missing_drain_cost(MODES_NO_COUNT)
    assert held.startswith(prd_svc.DRAIN_COST_QUESTION)

    prd = _prd(client, auth, MODES_NO_COUNT)
    asked = _call(client, key, "grill_prd", {"prd_id": prd["id"]})
    assert prd_svc.DRAIN_COST_QUESTION in asked["questions"]

    out = _call(client, key, "answer_grill", {"prd_id": prd["id"], "answer": "All settled."})
    assert out["outstanding"] == [], "every dimension resolved — only the body holds it"
    assert out["complete"] is False
    assert any(prd_svc.DRAIN_COST_QUESTION in q for q in out["outstanding_questions"])
    assert _status(client, auth, prd) != "approved"


# ---- not asked where there is no per-cycle drain work ---------------------------------------
def test_a_section_with_no_per_cycle_drain_work_is_not_asked(client, auth, key):
    from app.services import prds as prd_svc

    prd = _prd(client, auth, NO_DRAIN)
    asked = _call(client, key, "grill_prd", {"prd_id": prd["id"]})
    assert prd_svc.DRAIN_COST_QUESTION not in asked["questions"]

    answer = "\n".join(f"{i}. Settled." for i in range(1, len(asked["outstanding_questions"]) + 1))
    out = _call(client, key, "answer_grill", {"prd_id": prd["id"], "answer": answer})
    assert out["complete"] is True, out
    assert _status(client, auth, prd) == "approved"


@pytest.mark.parametrize("text", [
    "Touches `fleet/src/gbfleet/until_scope.py`.",
    "The supervisor.py loop re-reads it.",
    "The drain loop checks it.",
    "Each pass re-reads the waits.",
    "Re-read every cycle.",
    "A per-cycle check.",
])
def test_each_trigger_marks_the_section(text):
    from app.services import prds as prd_svc

    body = f"## D1 — Thing\n\n{text}\n"
    assert prd_svc.per_cycle_sections(body) == ["D1 — Thing"]
    assert prd_svc.missing_drain_cost(body).startswith(prd_svc.DRAIN_COST_QUESTION)


def test_a_section_missing_one_run_mode_is_still_held():
    from app.services import prds as prd_svc

    body = ("## D1 — Thing\n\nEvery cycle: `--prd` reads its items, `--line` its line's; "
            "one call each.\n")
    assert prd_svc.missing_drain_cost(body)
    assert prd_svc.missing_drain_cost(STATED) == ""
    assert prd_svc.missing_drain_cost(NO_DRAIN) == ""


def test_a_model_grill_that_forgets_it_still_asks(client, monkeypatch):
    from app.db import SessionLocal
    from app.services import prds as prd_svc

    class Chat:
        model = "fake"

        def chat(self, **_kwargs):
            return "- What happens on the failure path?"

    monkeypatch.setattr(prd_svc.platform_svc, "resolve_role",
                        lambda _db, _pid, _role: Resolved("anthropic", Chat(), model="fake"))
    db = SessionLocal()
    try:
        prd = prd_svc.create_prd(db, title="Spec", project_id="core", body=PER_CYCLE)
        text, _retried = prd_svc.grill_questions(db, prd.id)
    finally:
        db.close()
    assert text.startswith("- What happens on the failure path?")
    assert prd_svc.DRAIN_COST_QUESTION in text
