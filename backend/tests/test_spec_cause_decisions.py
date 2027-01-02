"""GRPH-3736 — a person confirms or rejects a possible cause; an agent is refused."""
from __future__ import annotations

import pytest

from app.models import Item, Line, SpecCauseDecision
from app.services import spec_causes as causes
from app.services import stack as stack_svc

from tests.test_harness_telemetry import _agent, _item, db, key, proj  # noqa: F401
from tests.test_spec_cause_trails import SHA1, SHA2, _body, _merge  # noqa: F401
from tests.test_spec_causes import (SPEC_DRAWS_API, _live_spec, _mapped,  # noqa: F401
                                    _traced_web)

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


def test_get_document_returns_the_cause_and_its_trail_for_a_live_spec(
        client, auth, key, proj, db, gap):
    r = client.get("/api/specs/documents/x", headers=auth, params={"project_id": proj}) \
        if False else None
    from app.services import documents as docs
    doc = docs.get_document(db, proj, slug="auth-flow")
    got = doc["evidence"]["causes"]
    assert got and got[0]["tag"] == "Possible PRD gap" and got[0]["trail"]["tickets"]


def test_causes_never_change_the_console_report_or_block_a_decision(
        client, auth, proj, db, gap):
    from app.services import spec_evidence as ev
    with_causes = ev.design_summary(db, proj)
    db.query(SpecCauseDecision).delete()
    db.commit()
    client.post("/api/specs/causes/decide", headers=auth, json=gap | {"decision": "rejected"})
    assert ev.design_summary(db, proj) == with_causes
    # Accepting a spec still works with a possible cause open.
    _live_spec(client, auth, proj, SPEC_DRAWS_API + "- Keep notes.\n- Keep more notes.\n")
    assert any(u["gap"]["key"] == "app:backend > app:web" for u in causes.undecided(db, proj))
