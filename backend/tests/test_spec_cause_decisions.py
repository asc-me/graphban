"""GRPH-3736 — a person confirms or rejects a possible cause; an agent is refused."""
from __future__ import annotations

import pytest

from app.models import Item, Line, SpecCauseDecision
from app.services import fleet as fleet_svc
from app.services import items as items_svc
from app.services import prds as prd_svc
from app.services import spec_causes as causes
from app.services import stack as stack_svc

from tests.prd_approve import approve
from tests.test_harness_telemetry import _agent, _item, db, key, proj  # noqa: F401
from tests.test_spec_cause_trails import SHA1, SHA2, _body, _merge  # noqa: F401
from tests.test_spec_causes import (SPEC_DRAWS_API, _live_spec, _mapped,  # noqa: F401
                                    _traced_web)

PRD_BODY = (
    "## Tokens\nUse the teal accent everywhere.\n\n### Acceptance\n- the accent is teal\n"
)

GAP = {"project_id": None, "kind": "part", "key": "app:web"}


@pytest.fixture(autouse=True)
def _typed_items(monkeypatch):
    """This file runs with the task-type check on (as production does), so the borrowed
    item helper files a typed task."""
    from tests import test_spec_causes as borrowed

    monkeypatch.setattr(borrowed, "_item", lambda *a, **kw: _item(*a, kind="chore", **kw))


@pytest.fixture
def gap(client, auth, key, proj, db, monkeypatch):
    """A live spec, a traced web part with no mention anywhere: a possible PRD gap."""
    _mapped(monkeypatch)
    _live_spec(client, auth, proj, SPEC_DRAWS_API + "- Keep notes.\n")
    _traced_web(client, key, proj, db, section="Add a web.", ticket="build it",
                instructions="build the web")
    return GAP | {"project_id": proj}


def _prompt_issue(monkeypatch, client, auth, key, proj, db):
    monkeypatch.setattr(causes, "limit_prompt_issues", lambda *a, **k: None)
    _mapped(monkeypatch)
    _live_spec(client, auth, proj, SPEC_DRAWS_API + "- Keep auth-flow current.\n")
    _traced_web(client, key, proj, db, section="Add a web.", ticket="draw auth-flow",
                instructions="build the web")
    return GAP | {"project_id": proj}


def _trail(db, proj):
    return next(t for t in causes.summary(db, proj)["trails"]
                if t["gap"] == {"kind": "part", "key": "app:web"})


def test_the_tag_carries_the_cause_and_the_trail(db, proj, gap):
    t = _trail(db, proj)
    assert t["possible_cause"]["tag"] == "Possible PRD gap"
    assert t["possible_cause"]["hidden"] is False and t["decision"] is None
    assert [x["id"] for x in t["tickets"]] and t["prd_section"]["recorded"]


def test_a_person_confirms_and_rejects_and_an_agent_is_refused_both(
        client, auth, key, proj, db, gap):
    for decision in ("confirmed", "rejected"):
        r = client.post("/api/specs/causes/decide", headers={"X-API-Key": key},
                        json=gap | {"decision": decision})
        assert r.status_code == 401, r.text
    assert db.query(SpecCauseDecision).count() == 0
    r = client.post("/api/specs/causes/decide", headers=auth, json=gap | {"decision": "confirmed"})
    assert r.status_code == 200, r.text
    assert r.json()["decision"]["decision"] == "confirmed"
    r = client.post("/api/specs/causes/decide", headers=auth, json=gap | {"decision": "rejected"})
    assert r.json()["decision"]["decision"] == "rejected"


def test_a_rejected_cause_stays_hidden_until_its_trail_changes(client, auth, proj, db, gap):
    client.post("/api/specs/causes/decide", headers=auth, json=gap | {"decision": "rejected"})
    t = _trail(db, proj)
    assert t["possible_cause"]["hidden"] is True and t["decision"]["by"].startswith("user:")
    assert all(u["gap"]["key"] != "app:web" for u in causes.undecided(db, proj))
    assert client.get("/api/specs/causes", params={"project_id": proj},
                      headers=auth).json()["counts"]["rejected"] == 1
    # The ticket's text changes: the trail hashes differently and the tag returns.
    row = db.query(SpecCauseDecision).one()
    row.trail_hash = "0" * 64
    db.commit()
    t = _trail(db, proj)
    assert t["possible_cause"]["hidden"] is False and t["decision"]["current"] is False
    assert any(u["gap"]["key"] == "app:web" for u in causes.undecided(db, proj))


def test_an_agent_is_refused_filing_from_an_unconfirmed_cause(
        client, auth, key, proj, db, gap, monkeypatch):
    r = client.post("/api/specs/causes/file", headers={"X-API-Key": key}, json=gap)
    assert r.status_code == 401
    # Even a person cannot file a cause nobody has confirmed, nor a PRD gap here.
    r = client.post("/api/specs/causes/file", headers=auth, json=gap)
    assert r.status_code == 422
    with pytest.raises(Exception):
        causes.file_prompt_issue(db, proj, "part", "app:web", "agent:x")


def test_a_person_files_a_confirmed_prompt_issue_on_the_maintenance_line(
        client, auth, key, proj, db, monkeypatch):
    gap = _prompt_issue(monkeypatch, client, auth, key, proj, db)
    assert _trail(db, proj)["possible_cause"]["cause"] == causes.PROMPT_ISSUE
    db.add(Line(id="LINE-1", project_id=proj, number=1, title="Maintenance"))
    db.commit()
    assert client.post("/api/specs/causes/file", headers=auth, json=gap).status_code == 422
    client.post("/api/specs/causes/decide", headers=auth, json=gap | {"decision": "confirmed"})
    r = client.post("/api/specs/causes/file", headers=auth, json=gap)
    if r.status_code == 200 and r.json().get("filed") is False:  # a Graphban skill: offered
        r = client.post("/api/specs/causes/file", headers=auth, json=gap | {"local": True})
    assert r.status_code == 200 and r.json()["filed"] is True, r.text
    item = db.get(Item, r.json()["item_id"])
    assert item.kind == "fix" and item.line_id == "LINE-1" and "app:web" in item.description
    again = client.post("/api/specs/causes/file", headers=auth, json=gap)
    assert again.json()["item_id"] == item.id


def test_the_report_is_offered_and_sent_only_as_the_person_read_it(
        client, auth, key, proj, db, monkeypatch):
    gap = _prompt_issue(monkeypatch, client, auth, key, proj, db)
    client.post("/api/specs/causes/decide", headers=auth, json=gap | {"decision": "confirmed"})
    sent = []
    from app.services import upstream as up
    monkeypatch.setattr(up, "submit_upstream",
                        lambda **kw: sent.append(kw) or {"request": {"id": "REQ-1"}})
    monkeypatch.setattr(causes, "report_offer", lambda pid, t: {
        "component": "grph", "type": "feedback", "title": "T", "detail": "D"})
    r = client.post("/api/specs/causes/file", headers=auth, json=gap)
    assert r.json()["filed"] is False and r.json()["report_offer"]["title"] == "T"
    assert sent == []
    r = client.post("/api/specs/causes/report", headers={"X-API-Key": key},
                    json=gap | {"title": "x"})
    assert r.status_code == 401
    r = client.post("/api/specs/causes/report", headers=auth,
                    json=gap | {"title": "T edited", "detail": "D edited"})
    assert r.status_code == 200 and sent[0]["title"] == "T edited" and sent[0]["detail"] == "D edited"


def test_a_second_report_returns_the_first_result_and_does_not_send_again(
        client, auth, key, proj, db, monkeypatch):
    gap = _prompt_issue(monkeypatch, client, auth, key, proj, db)
    client.post("/api/specs/causes/decide", headers=auth, json=gap | {"decision": "confirmed"})
    sent = []
    from app.services import upstream as up
    monkeypatch.setattr(up, "submit_upstream",
                        lambda **kw: sent.append(kw) or {"request": {"id": "REQ-1"}})
    monkeypatch.setattr(causes, "report_offer", lambda pid, t: {
        "component": "grph", "type": "feedback", "title": "T", "detail": "D"})
    first = client.post("/api/specs/causes/report", headers=auth,
                        json=gap | {"title": "T", "detail": "D"})
    assert first.status_code == 200 and first.json()["request_id"] == "REQ-1"
    second = client.post("/api/specs/causes/report", headers=auth,
                         json=gap | {"title": "T again", "detail": "D again"})
    assert second.status_code == 200 and second.json() == first.json()
    assert len(sent) == 1
    offered = client.post("/api/specs/causes/file", headers=auth, json=gap)
    assert offered.status_code == 200 and offered.json().get("report_offer") is None
    assert offered.json().get("sent") is True and offered.json().get("request_id") == "REQ-1"
    evidence = client.get("/api/specs/auth-flow/evidence", params={"project_id": proj},
                          headers=auth)
    # The saved decision is what the page reads after a reload.
    row = db.query(SpecCauseDecision).one()
    assert row.reported_request_id == "REQ-1"
    causes_out = evidence.json().get("causes") or []
    saved = next(c for c in causes_out if c["gap"] == {"kind": "part", "key": "app:web"})
    assert saved["decision"]["reported_request_id"] == "REQ-1"


def test_get_document_returns_the_cause_and_its_trail_for_a_live_spec(
        client, auth, key, proj, db, gap):
    from app.services import documents as docs
    doc = docs.get_document(db, proj, slug="auth-flow")
    got = doc["evidence"]["causes"]
    assert got and got[0]["tag"] == "Possible PRD gap" and got[0]["trail"]["tickets"]


def test_the_console_report_is_the_same_with_and_without_causes(db, proj, gap, monkeypatch):
    from app.services import spec_evidence as ev
    assert any(t["possible_cause"].get("possible") for t in causes.summary(db, proj)["trails"])
    with_causes = ev.design_summary(db, proj)["sent"]
    monkeypatch.setattr(causes, "gap_needs", lambda *a, **k: {})
    monkeypatch.setattr(causes, "visible_causes", lambda *a, **k: [])
    monkeypatch.setattr(causes, "summary", lambda *a, **k: {
        "trails": [],
        "counts": {"trails": 0, "with_missing_step": 0},
    })
    assert causes.summary(db, proj)["trails"] == []
    assert ev.design_summary(db, proj)["sent"] == with_causes


@pytest.mark.parametrize("decision", [None, "confirmed"])
def test_an_open_or_confirmed_cause_does_not_block_accept_approve_or_sign_off(
        client, auth, key, proj, db, gap, decision):
    if decision:
        r = client.post("/api/specs/causes/decide", headers=auth,
                        json=gap | {"decision": decision})
        assert r.status_code == 200, r.text
        assert _trail(db, proj)["decision"]["decision"] == "confirmed"
    else:
        assert any(u["gap"]["key"] == "app:web" for u in causes.undecided(db, proj))

    _live_spec(client, auth, proj, SPEC_DRAWS_API + "- Keep notes.\n- Keep more notes.\n")

    prd = prd_svc.create_prd(db, title="Cause does not block approval",
                             project_id=proj, body=PRD_BODY)
    approve(db, prd)
    db.refresh(prd)
    assert prd.status == "approved"

    item = items_svc.create_item(db, title="ticket under review", project_id=proj,
                                 kind="chore", status="review")
    item.built_by = "builder-agent"
    db.commit()
    reviewer = _agent(client, key, "reviewer")
    signed = fleet_svc.sign_off(db, item_id=item.id, agent_id=reviewer,
                                evidence=[{"kind": "test", "detail": "ok",
                                           "passed": 1, "failed": 0}])
    assert signed.status == "done"


# ── GRPH-3735: file as a PRD gap ────────────────────────────────────────────

def _confirm(client, auth, gap):
    r = client.post("/api/specs/causes/decide", headers=auth, json=gap | {"decision": "confirmed"})
    assert r.status_code == 200, r.text


def test_a_prd_gap_on_an_open_prd_is_a_ticket_on_its_section(client, auth, key, proj, db, gap):
    assert _trail(db, proj)["possible_cause"]["tag"] == "Possible PRD gap"
    assert client.post("/api/specs/causes/file-prd", headers={"X-API-Key": key},
                       json=gap).status_code == 401
    assert client.post("/api/specs/causes/file-prd", headers=auth, json=gap).status_code == 422
    _confirm(client, auth, gap)
    r = client.post("/api/specs/causes/file-prd", headers=auth, json=gap)
    assert r.status_code == 200 and r.json()["filed"] is True, r.text
    item = db.get(Item, r.json()["item_id"])
    assert item.prd_section == "The web" and item.prd_id == "GRPH-P1" and not item.line_id
    assert "app:web" in item.description
    again = client.post("/api/specs/causes/file-prd", headers=auth, json=gap)
    assert again.json()["item_id"] == item.id


def test_a_prd_gap_on_a_closed_prd_is_a_fix_on_the_maintenance_line(
        client, auth, key, proj, db, gap):
    from app.models import Prd

    db.add(Line(id="LINE-1", project_id=proj, number=1, title="Maintenance"))
    db.get(Prd, (proj, "GRPH-P1")).status = "closed"
    db.commit()
    _confirm(client, auth, gap)
    r = client.post("/api/specs/causes/file-prd", headers=auth, json=gap)
    assert r.status_code == 200 and r.json()["closed"] is True, r.text
    item = db.get(Item, r.json()["item_id"])
    assert item.kind == "fix" and item.line_id == "LINE-1" and not item.prd_id
    assert r.json()["prd"] in item.title and "closed" in item.description


def test_the_trail_names_the_prd_by_the_id_people_see(db, proj, gap):
    from app.models import Prd

    t = _trail(db, proj)
    shown = db.get(Prd, (proj, "GRPH-P1")).key
    assert t["prd_section"]["prd_key"] == shown


def test_a_prd_whose_stored_and_shown_ids_differ_is_named_by_the_shown_one(db, proj, gap):
    from app.models import Prd, PrdVersion

    db.add(Prd(id="PRD-176", project_id=proj, number=176, title="q", body="## The web\n\nx\n"))
    db.add(PrdVersion(prd_id="PRD-176", project_id=proj, version="1.0",
                      body="## The web\n\nAdd a web.\n"))
    item = db.get(Item, _trail(db, proj)["tickets"][0]["id"])
    item.prd_id = "PRD-176"
    db.commit()
    shown = db.get(Prd, (proj, "PRD-176")).key
    step = _trail(db, proj)["prd_section"]
    assert step["prd_id"] == "PRD-176" and step["prd_key"] == shown != "PRD-176"
    assert shown in causes._trail_text(_trail(db, proj))
