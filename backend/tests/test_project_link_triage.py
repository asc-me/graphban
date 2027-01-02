"""GRPH-3496: a project-link request reaches the linked project's Triage.

The owner sees the request where questions for them already appear. Accepting
or declining removes the row. The asking project's Triage does not carry it.
"""
import pytest

from app.db import SessionLocal
from app.models import User
from app.services import triage as triage_svc

from tests.test_project_link_consent import _person, _world

pytestmark = pytest.mark.link_consent


def test_a_request_puts_a_row_on_the_linked_projects_triage(client, auth):
    source, target, key, link = _world(client, auth, "tri")
    owner_headers, owner_id = _person(target, "owner")
    s = SessionLocal()
    try:
        owner = s.get(User, owner_id)
        feed = triage_svc.feed(s, target, owner)
        row = next(r for r in feed["rows"] if r["id"] == link["id"])
        assert row["kind"] == "project_link"
        assert row["from"]["id"] == source and row["to"]["id"] == target
        assert row["can_decide"] is True
        assert "read the other project" in row["reason"]
        assert row["view"] == "needs_you"
        assert feed["failed_sources"] == []
        assert feed["counts"]["needs_you"] >= 1
        # the asking project's owner has to agree too (GRPH-3740), so its Triage carries it
        assert any(r["id"] == link["id"] for r in triage_svc.feed(s, source)["rows"])
        writer_headers, writer_id = _person(target, "member", "write")
        writer = s.get(User, writer_id)
        writer_row = next(r for r in triage_svc.feed(s, target, writer)["rows"] if r["id"] == link["id"])
        assert writer_row["can_decide"] is False
        assert triage_svc.waiting_count(s, target) == feed["counts"]["needs_you"]
    finally:
        s.close()
    assert client.post(f"/api/project-links/{link['id']}/accept",
                       headers=owner_headers).status_code == 200
    s = SessionLocal()
    try:
        assert all(r["id"] != link["id"] for r in triage_svc.feed(s, target)["rows"])
    finally:
        s.close()
    # silence unused: the key asked; the writer cannot decide
    assert key and writer_headers


def test_a_failed_project_link_source_is_named_and_the_others_still_answer(client, auth, monkeypatch):
    source, target, key, link = _world(client, auth, "fail")
    s = SessionLocal()
    try:
        def boom(*a, **k):
            raise RuntimeError("project link source down")

        monkeypatch.setattr(triage_svc, "_project_link_rows", boom)
        feed = triage_svc.feed(s, target)
        assert "project_links" in feed["failed_sources"]
        assert all(r["kind"] != "project_link" for r in feed["rows"])
    finally:
        s.close()
    assert source and key and link
