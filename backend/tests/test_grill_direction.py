"""GRPH-2540: the grill on a linked box quotes the project's intent and strategy."""
import pytest

from app.models import RemoteSpec, SyncProject
from app.services import prds as prd_svc
from app.services import spec_pull
from app.services.platform import Resolved


@pytest.fixture()
def db(client):
    from app.db import SessionLocal

    s = SessionLocal()
    try:
        yield s
    finally:
        s.close()


def _grill(db, monkeypatch):
    prd = prd_svc.create_prd(db, title="Spec", project_id="core", body="# Spec\n\n## Problem\n\nx\n")
    captured: dict = {}

    class Chat:
        model = "fake"

        def chat(self, **kwargs):
            captured.update(kwargs)
            return "- Q?"

    monkeypatch.setattr(prd_svc.platform_svc, "resolve_role",
                        lambda _d, _p, _r: Resolved("anthropic", Chat(), model="fake"))
    prd_svc.grill_questions(db, prd.id)
    return captured["context"]


def test_linked_grill_quotes_intent_and_strategy(db, monkeypatch):
    db.add(SyncProject(local_project_id="core", cloud_project_id="cp"))
    spec_pull._store_remote(db, db.get(__import__("app.models", fromlist=["Project"]).Project, "core"), [
        {"prd_id": "INTENT", "kind": "intent", "title": "Intent", "body_markdown": "SHIP-FAST-INTENT"},
        {"prd_id": "STRATEGY", "kind": "strategy", "title": "Strategy", "body_markdown": "LAND-EXPAND"},
        {"prd_id": "BOARD-1", "kind": "board", "title": "B", "body_markdown": "kind: board\n"},
    ])
    ctx = _grill(db, monkeypatch)
    assert "SHIP-FAST-INTENT" in ctx and "LAND-EXPAND" in ctx
    assert db.get(RemoteSpec, "BOARD-1") is not None


def test_linked_grill_says_when_absent(db, monkeypatch):
    db.add(SyncProject(local_project_id="core", cloud_project_id="cp"))
    db.commit()
    ctx = _grill(db, monkeypatch)
    assert "no intent yet" in ctx and "no strategy yet" in ctx


def test_unlinked_grill_is_unchanged(db, monkeypatch):
    ctx = _grill(db, monkeypatch)
    assert "intent" not in ctx.lower()
