"""GRPH-2540: the grill on a linked box quotes the project's intent and strategy."""
import pytest

from app.models import Prd, Project, RemoteSpec, SyncProject
from app.services import code_sync, project_sync_lifecycle, spec_pull
from app.services import prds as prd_svc
from app.services.platform import Resolved


@pytest.fixture()
def db(client):
    from app.db import SessionLocal

    s = SessionLocal()
    try:
        yield s
    finally:
        s.close()


def _direction(tag):
    """What a console serves one project: every project has these same three ids."""
    return [
        {"doc_id": "INTENT", "kind": "intent", "title": "Intent", "body_markdown": f"{tag}-INTENT"},
        {"doc_id": "STRATEGY", "kind": "strategy", "title": "Strategy",
         "body_markdown": f"{tag}-STRATEGY"},
        {"doc_id": "BOARD-1", "kind": "board", "title": "B", "body_markdown": f"kind: board\n# {tag}\n"},
    ]


def _second_project(db):
    db.add(Project(id="p2", name="Second", tag="PTWO"))
    db.add(SyncProject(local_project_id="core", cloud_project_id="cp"))
    db.add(SyncProject(local_project_id="p2", cloud_project_id="cp2"))
    db.commit()
    return db.get(Project, "core"), db.get(Project, "p2")


def _grill(db, monkeypatch, project_id="core"):
    prd = prd_svc.create_prd(db, title="Spec", project_id=project_id,
                             body="# Spec\n\n## Problem\n\nx\n")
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
    spec_pull._store_remote(db, db.get(Project, "core"), [
        {"prd_id": "INTENT", "kind": "intent", "title": "Intent", "body_markdown": "SHIP-FAST-INTENT"},
        {"prd_id": "STRATEGY", "kind": "strategy", "title": "Strategy", "body_markdown": "LAND-EXPAND"},
        {"prd_id": "BOARD-1", "kind": "board", "title": "B", "body_markdown": "kind: board\n"},
    ])
    ctx = _grill(db, monkeypatch)
    assert "SHIP-FAST-INTENT" in ctx and "LAND-EXPAND" in ctx
    assert db.get(RemoteSpec, "core:BOARD-1") is not None


def test_linked_grill_says_when_absent(db, monkeypatch):
    db.add(SyncProject(local_project_id="core", cloud_project_id="cp"))
    db.commit()
    ctx = _grill(db, monkeypatch)
    assert "no intent yet" in ctx and "no strategy yet" in ctx


def test_unlinked_grill_is_unchanged(db, monkeypatch):
    ctx = _grill(db, monkeypatch)
    assert "intent" not in ctx.lower()


def test_two_linked_projects_each_grill_on_their_own_intent_and_strategy(db, monkeypatch):
    """INTENT and STRATEGY are the same id in every project; neither pull takes the other's."""
    core, p2 = _second_project(db)
    assert spec_pull._store_remote(db, core, _direction("CORE")) == ["BOARD-1", "INTENT", "STRATEGY"]
    spec_pull._store_remote(db, p2, _direction("PTWO"))

    assert spec_pull.project_direction(db, "core") == {
        "intent": "CORE-INTENT", "strategy": "CORE-STRATEGY"}
    assert spec_pull.project_direction(db, "p2") == {
        "intent": "PTWO-INTENT", "strategy": "PTWO-STRATEGY"}
    ctx = _grill(db, monkeypatch)
    assert "CORE-INTENT" in ctx and "CORE-STRATEGY" in ctx and "PTWO" not in ctx
    ctx = _grill(db, monkeypatch, "p2")
    assert "PTWO-INTENT" in ctx and "PTWO-STRATEGY" in ctx and "CORE-" not in ctx
    # Each project keeps its own board too, listed under the id the console serves.
    assert "# CORE" in db.get(RemoteSpec, "core:BOARD-1").body
    assert "# PTWO" in db.get(RemoteSpec, "p2:BOARD-1").body
    assert [r["id"] for r in spec_pull.list_remote(db, "core")] == ["BOARD-1", "INTENT", "STRATEGY"]


def test_one_projects_pull_never_prunes_the_other_projects_copies(db):
    core, p2 = _second_project(db)
    spec_pull._store_remote(db, core, _direction("CORE"))
    spec_pull._store_remote(db, p2, _direction("PTWO"))

    # The console stops serving p2 anything: p2's copies go, core's stay.
    spec_pull._store_remote(db, p2, [])
    assert spec_pull.project_direction(db, "p2") == {"intent": None, "strategy": None}
    assert spec_pull.project_direction(db, "core") == {
        "intent": "CORE-INTENT", "strategy": "CORE-STRATEGY"}
    assert db.get(RemoteSpec, "core:BOARD-1") is not None

    # core loses its strategy only; a later p2 pull does not bring core's back or change it.
    spec_pull._store_remote(db, core, _direction("CORE")[:1])
    spec_pull._store_remote(db, p2, _direction("PTWO"))
    assert spec_pull.project_direction(db, "core") == {"intent": "CORE-INTENT", "strategy": None}
    assert spec_pull.project_direction(db, "p2")["strategy"] == "PTWO-STRATEGY"


def test_a_sync_pull_of_two_projects_keeps_both_directions(db, monkeypatch):
    """The whole pull, in project order: the second project does not overwrite the first."""
    _second_project(db)
    served = {"Core": _direction("CORE"), "Second": _direction("PTWO")}
    db.get(Project, "core").name = "Core"
    db.commit()

    class Resp:
        status_code, headers = 200, {}

        def __init__(self, body):
            self._body = body

        def json(self):
            return self._body

    def get(url, params=None, headers=None, timeout=None):
        if url.endswith("/api/config"):
            return Resp({"features": ["specs"]})
        return Resp({"specs": served.get(params["project"], [])})

    monkeypatch.setattr(spec_pull.httpx, "get", get)
    monkeypatch.setattr(code_sync, "link_status", lambda _db: {"linked": True})
    out = spec_pull.pull_specs(db, cloud_url="https://console.example", api_key="k")

    assert out["remote"].count("INTENT") == 2 and "failed" not in out
    assert spec_pull.project_direction(db, "core")["intent"] == "CORE-INTENT"
    assert spec_pull.project_direction(db, "p2")["intent"] == "PTWO-INTENT"


def test_a_copy_stored_under_the_bare_id_is_replaced_by_the_projects_own(db):
    """A box that pulled before the scoped key holds one bare `INTENT` row."""
    core, p2 = _second_project(db)
    db.add(RemoteSpec(prd_id="INTENT", project_id="core", title="Intent", body="OLD"))
    db.commit()
    spec_pull._store_remote(db, p2, _direction("PTWO"))
    assert db.get(RemoteSpec, "INTENT").project_id == "core"  # not p2's to rewrite or prune
    spec_pull._store_remote(db, core, _direction("CORE"))
    assert db.get(RemoteSpec, "INTENT") is None
    assert spec_pull.project_direction(db, "core")["intent"] == "CORE-INTENT"


def test_unlink_leaves_each_projects_intent_strategy_and_boards_as_pulled(db):
    core, p2 = _second_project(db)
    spec_pull._store_remote(db, core, _direction("CORE") + [
        {"doc_id": "OTHER-P7", "kind": "prd", "title": "Theirs", "body_markdown": "# Theirs"}])
    spec_pull._store_remote(db, p2, _direction("PTWO"))
    before = db.query(Prd).count()

    assert project_sync_lifecycle.keep_last_copy(db) == ["OTHER-P7"]

    assert db.query(Prd).count() == before + 1  # the PRD only: no intent, strategy or board
    assert db.get(RemoteSpec, "OTHER-P7") is None
    assert spec_pull.project_direction(db, "core")["intent"] == "CORE-INTENT"
    assert spec_pull.project_direction(db, "p2")["strategy"] == "PTWO-STRATEGY"
    assert db.get(RemoteSpec, "p2:BOARD-1") is not None
