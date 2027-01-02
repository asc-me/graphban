"""GRPH-2998 — the Spec reader's read of one reference document.

`GET /api/specs/documents/{doc_id}?project_id=` returns the body, its state and the versions
of the title. A body that is pending, or that the row's sections do not rebuild, is said as
that state with `body` null — never an empty string, which a reader draws as an empty
document.
"""
from __future__ import annotations

import pytest
from sqlalchemy import select

from app.hashing import content_hash
from app.models import Document, Project
from app.services import documents as doc_svc
from app.services import specs as specs_svc

KEY = "key:alex"
# The shape an author usually writes: a blank line under each heading. `extract` keeps the
# sections and drops that spacing, so the row's chunks alone do not spell this text.
SPACED = (
    "# Runbook\n\nWho to call.\n\n## Paging\n\nPage the owner first.\n\n"
    "```mermaid\nflowchart LR\n  Alert --> Owner\n```\n\n## After\n\nWrite it up."
)


@pytest.fixture()
def db(client):
    from app.db import SessionLocal

    s = SessionLocal()
    try:
        yield s
    finally:
        s.close()


@pytest.fixture()
def pid(db):
    return db.scalars(select(Project.id)).first()


def _get(client, auth, pid, doc_id):
    return client.get(f"/api/specs/documents/{doc_id}", params={"project_id": pid}, headers=auth)


def test_reference_document_returns_body_state_and_versions(client, auth, db, pid):
    first = doc_svc.put_reference(db, project_id=pid, title="Runbook", body="first text",
                                  created_by=KEY)
    second = doc_svc.put_reference(db, project_id=pid, title="Runbook", body=SPACED,
                                   created_by=KEY)
    doc_svc.put_reference(db, project_id=pid, title="Glossary", body="other title")

    r = _get(client, auth, pid, second["id"])
    assert r.status_code == 200, r.text
    out = r.json()
    assert out["id"] == second["id"] and out["kind"] == "reference"
    assert out["title"] == "Runbook" and out["version"] == 2
    assert out["content_hash"] == content_hash(SPACED) and out["created_by"] == KEY
    # The text as written, mermaid fence included, because it hashes to the row.
    assert out["body_state"] == "stored" and out["body"] == SPACED
    assert [s["heading"] for s in out["sections"]] == ["", "Paging", "After"]
    # Every version of this title and no other title's, oldest first. A reference row
    # carries its row status and an empty spec number (GRPH-3261).
    assert out["history"] == [
        {"id": first["id"], "version": 1, "content_hash": content_hash("first text"),
         "created_by": KEY, "current": False, "status": "active", "spec_version": ""},
        {"id": second["id"], "version": 2, "content_hash": content_hash(SPACED),
         "created_by": KEY, "current": True, "status": "active", "spec_version": ""},
    ]
    # An older version is read by its id, and is not marked current.
    old = _get(client, auth, pid, first["id"]).json()
    assert old["version"] == 1 and old["body_state"] == "stored" and old["body"] == "first text"
    assert [h["current"] for h in old["history"]] == [False, True]


def test_heading_directly_over_its_text_is_stored_too(client, auth, db, pid):
    body = "Intro.\n\n## A\nOne.\n\n## B\nTwo."
    doc = doc_svc.put_reference(db, project_id=pid, title="Tight", body=body)
    out = _get(client, auth, pid, doc["id"]).json()
    assert out["body_state"] == "stored" and out["body"] == body


def test_long_section_cut_into_pieces_is_rebuilt(client, auth, db, pid, monkeypatch):
    from app.config import settings

    monkeypatch.setattr(settings, "embed_max_chars", 40)
    body = "## Long\n\n" + "\n\n".join(f"Paragraph number {i} of the section." for i in range(4))
    doc = doc_svc.put_reference(db, project_id=pid, title="Long", body=body)
    out = _get(client, auth, pid, doc["id"]).json()
    assert len(out["sections"]) > 1 and {s["heading"] for s in out["sections"]} == {"Long"}
    assert out["body_state"] == "stored" and out["body"] == body


def test_pending_body_is_pending_not_empty(client, auth, db, pid):
    doc = doc_svc.put_reference(db, project_id=pid, title="Runbook", body="first text")
    row = db.get(Document, doc["id"])
    row.blob_status = "pending"
    db.commit()
    out = _get(client, auth, pid, doc["id"]).json()
    assert out["body_state"] == "pending"
    # null, not "": an empty string is what a reader would draw as an empty document.
    assert out["body"] is None
    assert [h["version"] for h in out["history"]] == [1]


def test_sections_that_do_not_rebuild_the_hash_are_unreadable_with_the_sections(client, auth, db, pid):
    # Two blank lines between sections: neither shape the reader tries spells this.
    doc = doc_svc.put_reference(db, project_id=pid, title="Odd", body="Intro.\n\n\n## A\nOne.")
    out = _get(client, auth, pid, doc["id"]).json()
    assert out["body_state"] == "unreadable" and out["body"] is None
    assert out["sections"] == [{"heading": "", "text": "Intro."}, {"heading": "A", "text": "One."}]


def test_document_in_another_project_is_404(client, auth, db, pid):
    db.add(Project(id="prj_other", name="Other", tag="OTH"))
    db.commit()
    theirs = doc_svc.put_reference(db, project_id="prj_other", title="Theirs", body="private")
    # The reader's own project does not serve another project's document.
    r = _get(client, auth, pid, theirs["id"])
    assert r.status_code == 404 and "private" not in r.text
    # And the service refuses the same pairing, so the 404 is not only the router's guard.
    with pytest.raises(Exception) as e:
        specs_svc.reference_view(db, pid, theirs["id"])
    assert "not found" in str(e.value)
    assert _get(client, auth, pid, "doc_nope").status_code == 404


def test_person_who_cannot_read_the_project_is_404(client, auth, db, pid):
    doc = doc_svc.put_reference(db, project_id=pid, title="Runbook", body="first text")
    assert _get(client, auth, pid, doc["id"]).status_code == 200
    stranger = client.post("/api/auth/register", json={
        "accept_license": True, "name": "Sam Lee", "email": "sam-reference@example.com",
        "handle": "samreference", "password": "pw123456"})
    assert stranger.status_code == 201, stranger.text
    hdr = {"Authorization": f"Bearer {stranger.json()['access_token']}"}
    r = _get(client, hdr, pid, doc["id"])
    assert r.status_code == 404 and "first text" not in r.text


def test_other_kinds_are_not_served_here(client, auth, db, pid):
    """A contract is read through its link and the preamble through its own view."""
    from app.services import project_links as links_svc

    db.add(Project(id="prj_partner", name="Partner", tag="PTN"))
    db.commit()
    links_svc.create(db, from_project_id="prj_partner", to_project_id=pid, key_id=KEY)
    put = links_svc.store_contract(db, home_project_id=pid, counterparty_project_id="prj_partner",
                                 body="We answer within a day.")
    r = _get(client, auth, pid, put["contract"]["id"])
    assert r.status_code == 404 and "We answer" not in r.text
