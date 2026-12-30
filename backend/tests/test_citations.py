"""GRPH-3011 — write feedback: `diagram_problems` and `unresolved_citations` on every write
that carries a body, over MCP as a real client sees them."""
from __future__ import annotations

import pytest

from app.services.citations import citation_tokens

BODY = "## Goals\n\nShip it.\n"
NO_SHAPES = "```sketch\n{\"arrows\": []}\n```\n"


@pytest.fixture()
def mcp_key(client, auth):
    return client.post("/api/api-keys", json={"name": "feedback"},
                       headers=auth).json()["plaintext"]


def _call(client, key, name, **args):
    res = client.post(
        "/api/mcp",
        json={"jsonrpc": "2.0", "id": 1, "method": "tools/call",
              "params": {"name": name, "arguments": args}},
        headers={"X-API-Key": key},
    ).json()["result"]
    assert not res.get("isError"), res
    return res["structuredContent"]


def _prd(client, key):
    return _call(client, key, "create_prd", title="P", body=BODY, project_id="core")


def test_tokens_are_read_like_the_reader_reads_them():
    body = ("Prose cites @item:GRPH-1 and @prd:GRPH-P2#Goals. Then more.\n"
            "A `@item:GRPH-3` code span and a [@item:GRPH-4](https://x.test) link are not read.\n"
            "<!-- @item:GRPH-5 -->\n"
            "```python\n@item:GRPH-6\n```\n"
            "```mermaid\nflowchart LR\n  A[\"@code:app/x.py\"] --> B\n%% @item:GRPH-7\n```\n"
            "- list @stack:redis\n- again @item:GRPH-1\n")
    assert citation_tokens(body) == [
        "@item:GRPH-1", "@prd:GRPH-P2#Goals", "@code:app/x.py", "@stack:redis"]


def test_update_prd_sketch_missing_shapes_is_reported_and_the_body_is_stored(client, mcp_key):
    prd = _prd(client, mcp_key)
    out = _call(client, mcp_key, "update_prd", prd_id=prd["id"], section="Goals",
                body="Ship it.\n\n" + NO_SHAPES)
    assert out["diagram_problems"] == [
        {"block": 1, "lang": "sketch", "reason": "did not render: missing shapes"}]
    assert out["unresolved_citations"] == []
    stored = _call(client, mcp_key, "get_prd", prd_id=prd["id"])["body"]
    assert NO_SHAPES.strip() in stored


def test_update_prd_mermaid_with_no_known_type_is_one_problem(client, mcp_key):
    prd = _prd(client, mcp_key)
    out = _call(client, mcp_key, "update_prd", prd_id=prd["id"], section="Goals",
                body="```mermaid\nboxes LR\n  A-->B\n```\n")
    assert len(out["diagram_problems"]) == 1
    assert out["diagram_problems"][0]["block"] == 1
    assert out["diagram_problems"][0]["lang"] == "mermaid"


def test_a_plain_body_answers_both_fields_as_empty_lists(client, mcp_key):
    """Empty means checked and clean. Absent would mean not checked: the sabotage that drops
    the fields from the reply fails the `in` checks here."""
    prd = _prd(client, mcp_key)
    assert prd["diagram_problems"] == [] and prd["unresolved_citations"] == []
    out = _call(client, mcp_key, "update_prd", prd_id=prd["id"], section="Goals",
                body="Plain words.\n")
    assert "diagram_problems" in out and "unresolved_citations" in out
    assert out["diagram_problems"] == [] and out["unresolved_citations"] == []
    doc = _call(client, mcp_key, "put_document", kind="reference", title="R",
                body="Nothing cited.\n", project_id="core")
    assert doc["diagram_problems"] == [] and doc["unresolved_citations"] == []


def test_put_document_over_mcp_names_a_missing_item(client, mcp_key):
    doc = _call(client, mcp_key, "put_document", kind="reference", title="R",
                body="See @item:GRPH-999999.\n", project_id="core")
    assert doc["unresolved_citations"] == [{"token": "@item:GRPH-999999", "reason": "no such item"}]


def test_item_description_writes_carry_feedback(client, mcp_key):
    item = _call(client, mcp_key, "create_item", title="T", project_id="core",
                 description="Needs @item:GRPH-999999.\n\n" + NO_SHAPES)
    assert item["unresolved_citations"] == [{"token": "@item:GRPH-999999", "reason": "no such item"}]
    assert item["diagram_problems"][0]["block"] == 1
    upd = _call(client, mcp_key, "update_item", id=item["id"], description="Clean now.\n")
    assert upd["diagram_problems"] == [] and upd["unresolved_citations"] == []
    # A write with no description has no body to check.
    plain = _call(client, mcp_key, "update_item", id=item["id"], title="T2")
    assert "diagram_problems" not in plain


# --- Stored citations (GRPH-3007) ------------------------------------------------------

import importlib.util  # noqa: E402
from pathlib import Path  # noqa: E402

from sqlalchemy import delete, select  # noqa: E402

from app.hashing import content_hash  # noqa: E402
from app.models import Citation, CitationIndexState, Document  # noqa: E402
from app.services import citations as citations_svc  # noqa: E402
from app.services import documents as documents_svc  # noqa: E402
from app.services import items as items_svc  # noqa: E402
from app.services import prds as prds_svc  # noqa: E402


@pytest.fixture()
def db(client):
    from app.db import SessionLocal
    s = SessionLocal()
    try:
        yield s
    finally:
        s.close()


def _rows(db, kind, source_id):
    return list(db.scalars(select(Citation).where(
        Citation.source_kind == kind, Citation.source_id == source_id).order_by(Citation.id)))


def _three(db):
    item = items_svc.create_item(db, project_id="core", title="cited")
    other = prds_svc.create_prd(db, title="Other", project_id="core", body="## Goals\n\nx\n")
    return item, other, (f"## Goals\n\nSee @item:{item.key} and @prd:{other.key}#Goals.\n\n"
                         "Also @code:no/such/file.py here.\n")


def test_a_prd_save_writes_one_row_per_citation_and_a_resave_replaces_them(db):
    item, other, body = _three(db)
    prd = prds_svc.create_prd(db, title="Cites", project_id="core", body="## Goals\n\nnone\n")
    assert _rows(db, "prd", prd.id) == []
    prds_svc.update_prd(db, prd.id, body=body)
    rows = _rows(db, "prd", prd.id)
    assert [r.token for r in rows] == [
        f"@item:{item.key}", f"@prd:{other.key}#Goals", "@code:no/such/file.py"]
    assert [(r.target_kind, r.target_ref, r.target_section) for r in rows] == [
        ("item", item.key, ""), ("prd", other.key, "Goals"), ("code", "no/such/file.py", "")]
    assert [r.status for r in rows] == ["resolved", "resolved", "unresolved"]
    assert rows[2].reason and rows[2].checked_at is not None
    assert {r.source_hash for r in rows} == {content_hash(body)}
    assert {r.project_id for r in rows} == {"core"}

    trimmed = body.replace(f" and @prd:{other.key}#Goals", "")
    prds_svc.update_prd(db, prd.id, body=trimmed)
    rows = _rows(db, "prd", prd.id)
    assert [r.token for r in rows] == [f"@item:{item.key}", "@code:no/such/file.py"]
    assert {r.source_hash for r in rows} == {content_hash(trimmed)}


def test_create_prd_and_item_descriptions_write_rows(db):
    item, other, body = _three(db)
    prd = prds_svc.create_prd(db, title="Imported", project_id="core", body=body)
    assert len(_rows(db, "prd", prd.id)) == 3
    it = items_svc.create_item(db, project_id="core", title="t",
                               description=f"needs @prd:{other.key}")
    assert [r.token for r in _rows(db, "item", it.id)] == [f"@prd:{other.key}"]
    items_svc.update_item(db, it.id, description="no citations now")
    assert _rows(db, "item", it.id) == []


def test_a_new_reference_version_replaces_the_older_versions_rows(db):
    item, other, _ = _three(db)
    v1 = documents_svc.put_document(db, project_id="core", kind="reference", prd_id=None,
                                    title="Review", body=f"cites @item:{item.key}",
                                    created_by="key:t")
    assert [r.token for r in _rows(db, "reference", v1["id"])] == [f"@item:{item.key}"]
    v2 = documents_svc.put_document(db, project_id="core", kind="reference", prd_id=None,
                                    title="Review", body=f"now @prd:{other.key}",
                                    created_by="key:t")
    assert v2["id"] != v1["id"]
    assert _rows(db, "reference", v1["id"]) == []
    assert [r.token for r in _rows(db, "reference", v2["id"])] == [f"@prd:{other.key}"]


def test_a_contract_version_writes_rows(db):
    item, _, _ = _three(db)
    doc, wrote = documents_svc.write_contract_version(
        db, project_id="core", set_id="link-1", body=f"## Terms\n\nSee @item:{item.key}\n",
        created_by="key:t")
    db.commit()
    assert wrote and [r.token for r in _rows(db, "contract", doc.id)] == [f"@item:{item.key}"]


def test_a_failure_writing_rows_never_refuses_the_save(db, monkeypatch):
    _, _, body = _three(db)
    prd = prds_svc.create_prd(db, title="Cites", project_id="core", body="## Goals\n\nx\n")

    def boom(*a, **k):
        raise RuntimeError("citation table unavailable")

    monkeypatch.setattr(citations_svc, "_replace", boom)
    saved = prds_svc.update_prd(db, prd.id, body=body)
    db.expire_all()
    assert saved.body == body
    assert prds_svc.get_prd(db, prd.id).body == body


def test_a_save_while_not_built_is_stored_writes_rows_and_leaves_not_built(db):
    _, _, body = _three(db)
    prd = prds_svc.create_prd(db, title="Cites", project_id="core", body="## Goals\n\nx\n")
    citations_svc.set_state(db, citations_svc.NOT_BUILT, "rebuild in progress")
    db.commit()
    prds_svc.update_prd(db, prd.id, body=body)
    db.expire_all()
    assert prds_svc.get_prd(db, prd.id).body == body
    assert len(_rows(db, "prd", prd.id)) == 3
    assert citations_svc.cited_by_state(db) == "not_built"


def test_no_state_row_reads_not_built_and_a_rebuild_reads_built(db):
    _, _, body = _three(db)
    prd = prds_svc.create_prd(db, title="Cites", project_id="core", body=body)
    db.execute(delete(CitationIndexState))  # a failed backfill writes no `built` row
    db.commit()
    assert citations_svc.cited_by_state(db) == "not_built"
    db.execute(delete(Citation))
    db.commit()
    out = citations_svc.rebuild(db)
    assert out["cited_by_state"] == "built" and citations_svc.cited_by_state(db) == "built"
    assert len(_rows(db, "prd", prd.id)) == 3


def test_saves_between_two_steps_of_a_rebuild_keep_their_rows_and_it_finishes_built(
        db, monkeypatch):
    """P142 part 5: a save during a rebuild is never blocked and keeps its rows. The rebuild
    replaces rows one source at a time, never the table, and reads each body when it gets
    to it, so neither a PRD saved after its step nor a document version saved before its
    step is overwritten with what was stored when the rebuild began."""
    item, other, body = _three(db)
    item_b = items_svc.create_item(db, project_id="core", title="second",
                                   description="Plain.")
    items_svc.update_item(db, item.id, description="Also plain.")
    prd = prds_svc.create_prd(db, title="Saved mid-rebuild", project_id="core",
                              body="## Goals\n\nnone\n")
    documents_svc.put_document(db, project_id="core", kind="reference", prd_id=None,
                               title="Ref", created_by="tester",
                               body="Old reference, cites nothing.")
    ref_body = f"New reference cites @item:{item.key} and @prd:{other.key}#Goals."

    real_record, saved = citations_svc.record, []

    def record_then_save(db_, **kw):
        out = real_record(db_, **kw)
        # Between two item steps: the PRD step is over and the document step is to come.
        if kw["source_kind"] == "item" and not saved:
            saved.append(True)
            prds_svc.update_prd(db_, prd.id, body=body)
            documents_svc.put_document(db_, project_id="core", kind="reference",
                                       prd_id=None, title="Ref", created_by="tester",
                                       body=ref_body)
            assert citations_svc.cited_by_state(db_) == "not_built"
        return out

    monkeypatch.setattr(citations_svc, "record", record_then_save)
    out = citations_svc.rebuild(db)
    monkeypatch.undo()
    db.expire_all()

    assert saved and item_b.id  # the save ran mid-rebuild and was not refused
    assert out["cited_by_state"] == "built" and citations_svc.cited_by_state(db) == "built"
    assert [r.token for r in _rows(db, "prd", prd.id)] == [
        f"@item:{item.key}", f"@prd:{other.key}#Goals", "@code:no/such/file.py"]
    newest = db.scalars(select(Document).where(
        Document.project_id == "core", Document.kind == "reference",
    ).order_by(Document.version.desc())).first()
    assert ref_body in documents_svc.body_text(newest)
    assert [r.token for r in _rows(db, "reference", newest.id)] == [
        f"@item:{item.key}", f"@prd:{other.key}#Goals"]
    assert {r.source_id for r in db.scalars(select(Citation).where(
        Citation.source_kind == "reference"))} == {newest.id}
    assert citations_svc.cited_by_prd(db, other)["cited_by_state"] == "built"



def _migration():
    path = Path(__file__).resolve().parents[1] / "alembic" / "versions" / "0318_citations.py"
    spec = importlib.util.spec_from_file_location("migration_0318", path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def test_the_migration_backfills_prds_reference_documents_and_item_descriptions(db):
    item, other, body = _three(db)
    prd = prds_svc.create_prd(db, title="Old", project_id="core", body=body)
    ref = documents_svc.put_document(db, project_id="core", kind="reference", prd_id=None,
                                     title="Old review", body=f"## Notes\n\n@prd:{other.key}\n",
                                     created_by="key:t")
    it = items_svc.create_item(db, project_id="core", title="old",
                               description=f"see @item:{item.key}")
    # Stored before the table existed: no rows.
    db.execute(delete(Citation))
    db.commit()
    mod = _migration()
    with db.get_bind().begin() as conn:
        written = mod.backfill(conn)
        mod.set_state(conn, "built")
    assert written >= 5
    db.expire_all()
    prd_rows = _rows(db, "prd", prd.id)
    assert [r.token for r in prd_rows] == [
        f"@item:{item.key}", f"@prd:{other.key}#Goals", "@code:no/such/file.py"]
    assert {r.status for r in prd_rows} == {"unchecked"}
    assert {r.source_hash for r in prd_rows} == {content_hash(body)}
    assert [(r.target_kind, r.target_ref) for r in _rows(db, "reference", ref["id"])] == [
        ("prd", other.key)]
    assert [r.token for r in _rows(db, "item", it.id)] == [f"@item:{item.key}"]
    assert citations_svc.cited_by_state(db) == "built"
    # Idempotent: a second run replaces rather than duplicates.
    with db.get_bind().begin() as conn:
        assert mod.backfill(conn) == written
    db.expire_all()
    assert len(_rows(db, "prd", prd.id)) == 3


# ---------------------------------------------------------------------------------------
# GRPH-3008 — the three reads: `cited_by`, `broken_citations` on a save.
# ---------------------------------------------------------------------------------------


def _built(db):
    citations_svc.set_state(db, citations_svc.BUILT)
    db.commit()


def test_get_prd_returns_a_section_citation_in_cited_by_and_an_uncited_prd_reads_empty(
        db, client, auth, mcp_key):
    _built(db)
    target = prds_svc.create_prd(db, title="Target", project_id="core", body="## Goals\n\nx\n")
    source = prds_svc.create_prd(db, title="Source", project_id="core",
                                 body=f"## Why\n\nSee @prd:{target.key}#Goals.\n")
    lonely = prds_svc.create_prd(db, title="Lonely", project_id="core", body="## Goals\n\nx\n")
    want = [{"source_kind": "prd", "source_id": source.key, "title": "Source",
             "token": f"@prd:{target.key}#Goals"}]

    rest = client.get(f"/api/prds/{target.key}", headers=auth).json()
    assert rest["cited_by_state"] == "built" and rest["cited_by"] == want
    assert "broken_citations" not in rest
    mcp = _call(client, mcp_key, "get_prd", prd_id=target.key)
    assert mcp["cited_by_state"] == "built" and mcp["cited_by"] == want

    empty = client.get(f"/api/prds/{lonely.key}", headers=auth).json()
    assert empty["cited_by"] == [] and empty["cited_by_state"] == "built"
    assert _call(client, mcp_key, "get_prd", prd_id=lonely.key)["cited_by"] == []


def test_before_the_table_is_built_cited_by_is_null_and_a_rebuild_returns_the_list(
        db, client, auth, mcp_key):
    """An unbuilt table is not an empty one: the sabotage that answers `[]` while not built
    fails the null checks here."""
    target = prds_svc.create_prd(db, title="Target", project_id="core", body="## Goals\n\nx\n")
    source = prds_svc.create_prd(db, title="Source", project_id="core",
                                 body=f"## Why\n\nWhole @prd:{target.key} cited.\n")
    citations_svc.set_state(db, citations_svc.NOT_BUILT, "backfill failed")
    db.commit()

    rest = client.get(f"/api/prds/{target.key}", headers=auth).json()
    assert rest["cited_by"] is None and rest["cited_by_state"] == "not_built"
    mcp = _call(client, mcp_key, "get_prd", prd_id=target.key)
    assert "cited_by" in mcp and mcp["cited_by"] is None
    assert mcp["cited_by_state"] == "not_built"

    citations_svc.rebuild(db)
    want = [{"source_kind": "prd", "source_id": source.key, "title": "Source",
             "token": f"@prd:{target.key}"}]
    rest = client.get(f"/api/prds/{target.key}", headers=auth).json()
    assert rest["cited_by_state"] == "built" and rest["cited_by"] == want
    assert _call(client, mcp_key, "get_prd", prd_id=target.key)["cited_by"] == want


def test_renaming_a_cited_heading_returns_broken_citations_and_the_save_is_stored(
        db, client, auth, mcp_key):
    _built(db)
    target = prds_svc.create_prd(db, title="Target", project_id="core",
                                 body="## Goals\n\nx\n\n## Scope\n\ny\n")
    source = prds_svc.create_prd(db, title="Source", project_id="core",
                                 body=f"## Why\n\n- @prd:{target.key}#Goals\n"
                                      f"- @prd:{target.key}#Scope\n")
    renamed = "## Aims\n\nx\n\n## Scope\n\ny\n"
    res = client.patch(f"/api/prds/{target.key}", json={"body": renamed}, headers=auth)
    assert res.status_code == 200, res.text
    out = res.json()
    assert out["broken_citations"] == [
        {"source_kind": "prd", "source_id": source.key, "token": f"@prd:{target.key}#Goals"}]
    assert out["body"] == renamed
    db.expire_all()
    assert prds_svc.get_prd(db, target.id).body == renamed
    stored = {r.token: (r.status, r.reason) for r in _rows(db, "prd", source.id)}
    assert stored[f"@prd:{target.key}#Goals"] == ("unresolved", "renamed section")
    assert stored[f"@prd:{target.key}#Scope"] == ("resolved", "")

    # Over MCP, removing the other cited heading: same reply field, body stored.
    out = _call(client, mcp_key, "update_prd", prd_id=target.key,
                body="## Aims\n\nx\n", base_hash=prds_svc.body_hash(renamed))
    assert out["broken_citations"] == [
        {"source_kind": "prd", "source_id": source.key, "token": f"@prd:{target.key}#Scope"}]
    assert _call(client, mcp_key, "get_prd", prd_id=target.key)["body"] == "## Aims\n\nx\n"

    # A save that touches no cited heading breaks nothing.
    out = _call(client, mcp_key, "update_prd", prd_id=target.key, section="Aims",
                body="changed words\n")
    assert out["broken_citations"] == []


def test_get_document_and_get_item_details_return_cited_by(db, client, mcp_key):
    _built(db)
    item = items_svc.create_item(db, project_id="core", title="cited item")
    ref = documents_svc.put_document(db, project_id="core", kind="reference", prd_id=None,
                                     title="Review", body="nothing\n", created_by="key:t")
    source = prds_svc.create_prd(db, title="Source", project_id="core",
                                 body=f"## Why\n\n@item:{item.key} and @doc:{ref['id']}\n")
    doc = _call(client, mcp_key, "get_document", id=ref["id"])
    assert doc["cited_by_state"] == "built"
    assert doc["cited_by"] == [{"source_kind": "prd", "source_id": source.key,
                                "title": "Source", "token": f"@doc:{ref['id']}"}]
    details = _call(client, mcp_key, "get_item_details", id=item.key)
    assert details["cited_by"] == [{"source_kind": "prd", "source_id": source.key,
                                    "title": "Source", "token": f"@item:{item.key}"}]
    lonely = items_svc.create_item(db, project_id="core", title="uncited")
    assert _call(client, mcp_key, "get_item_details", id=lonely.key)["cited_by"] == []


def test_the_reference_reader_shows_the_same_cited_by_list(db, client, auth):
    _built(db)
    ref = documents_svc.put_document(db, project_id="core", kind="reference", prd_id=None,
                                     title="Review", body="nothing\n", created_by="key:t")
    source = prds_svc.create_prd(db, title="Source", project_id="core",
                                 body=f"## Why\n\nSee @doc:{ref['id']}\n")
    res = client.get(f"/api/specs/documents/{ref['id']}?project_id=core", headers=auth)
    assert res.status_code == 200, res.text
    assert res.json()["cited_by"] == [{"source_kind": "prd", "source_id": source.key,
                                       "title": "Source", "token": f"@doc:{ref['id']}"}]


# ---------------------------------------------------------------------------------------
# GRPH-3009 — a citation into an approved baseline is checked against the baseline.
# ---------------------------------------------------------------------------------------


def test_a_section_only_in_the_live_draft_of_an_approved_prd_is_unresolved(db, client, auth):
    _built(db)
    target = prds_svc.create_prd(db, title="Target", project_id="core",
                                 body="## Goals\n\nx\n\n## Scope\n\ny\n")
    prds_svc.freeze_baseline(db, target)
    source = prds_svc.create_prd(db, title="Source", project_id="core",
                                 body=f"## Why\n\n- @prd:{target.key}#Scope\n")
    # The draft drops Scope and adds Later after approval: neither is agreed intent yet.
    draft = "## Goals\n\nx\n\n## Later\n\nz\n"
    res = client.patch(f"/api/prds/{target.key}", json={"body": draft}, headers=auth)
    assert res.status_code == 200, res.text
    assert res.json()["broken_citations"] == []
    db.expire_all()
    assert prds_svc.get_prd(db, target.id).body == draft

    body = (f"- @prd:{target.key}#Later\n- @prd:{target.key}#Scope\n"
            f"- @prd:{target.key}#Goals\n")
    assert citations_svc.unresolved_citations(db, "core", body) == [
        {"token": f"@prd:{target.key}#Later", "reason": "renamed section"}]
    stored = {r.token: (r.status, r.reason) for r in _rows(db, "prd", source.id)}
    assert stored[f"@prd:{target.key}#Scope"] == ("resolved", "")

    # A rebaseline freezes the draft: now Later resolves and the Scope citation breaks.
    prds_svc.freeze_baseline(db, prds_svc.get_prd(db, target.id))
    assert citations_svc.unresolved_citations(db, "core", body) == [
        {"token": f"@prd:{target.key}#Scope", "reason": "renamed section"}]
    db.expire_all()
    stored = {r.token: (r.status, r.reason) for r in _rows(db, "prd", source.id)}
    assert stored[f"@prd:{target.key}#Scope"] == ("unresolved", "renamed section")


def test_a_prd_never_approved_is_cited_by_its_live_body(db):
    target = prds_svc.create_prd(db, title="Target", project_id="core", body="## Goals\n\nx\n")
    assert citations_svc.unresolved_citations(db, "core", f"@prd:{target.key}#Goals") == []


# ---------------------------------------------------------------------------------------
# GRPH-3263 — approval pins exact spec versions; a later lock moves only live_version
# and behind.
# ---------------------------------------------------------------------------------------

PERSON = "user:owner"
_LOCKABLE_TAIL = (
    "\n```mermaid\n%% type: user-flow\nflowchart LR\n  A-->B\n```\n"
    "\n## Rules\nmust hold\n"
)


def _lockable(body):
    """A draft body that can lock: the diagram and Rules section the grill holds on
    (GRPH-3267). Drafts that test something else go through this."""
    return body + _LOCKABLE_TAIL


def _lock_spec(db, slug, body, *, base=""):
    """A spec locked at its next major by a PRD of its own; returns (prd, locked row)."""
    from tests.prd_approve import approve

    prd = prds_svc.create_prd(db, title=f"{slug} change", project_id="core",
                              body="## Flow\nchange\n\n### Acceptance\n- the flow changes\n")
    documents_svc.put_document(db, project_id="core", kind="system_spec", slug=slug,
                               title=slug, body=_lockable(body), prd_id=prd.id, created_by=PERSON,
                               base=base)
    approve(db, prd)
    rows = db.scalars(select(Document).where(
        Document.project_id == "core", Document.kind == "system_spec",
        Document.slug == slug).order_by(Document.version)).all()
    return prd, rows[-1]


def _specs_by_slug(client, key, prd_id):
    got = _call(client, key, "get_prd", prd_id=prd_id)
    return {s["slug"]: s for s in got["specs"]}


def test_spec_tokens_are_read_like_the_reader_reads_them():
    from app.services.citations import spec_tokens

    body = ("Prose cites @spec:auth-flow@1.0 and @spec:auth-flow. Then more.\n"
            "A `@spec:b@2.0` code span and a [@spec:c@3.0](https://x.test) link are not read.\n"
            "<!-- @spec:d@4.0 -->\n"
            "```python\n@spec:e@5.0\n```\n"
            "```mermaid\nflowchart LR\n  A[\"@spec:f@6.0\"] --> B\n%% @spec:g@7.0\n```\n"
            "- list @spec:auth-flow@1.0\n")
    assert spec_tokens(body) == ["@spec:auth-flow@1.0", "@spec:auth-flow", "@spec:f@6.0"]


def test_approval_records_exact_versions_and_a_later_lock_moves_only_live_and_behind(
        client, mcp_key, db):
    """Acceptance: after approval get_prd returns each relied-on version, and the base
    and produced version of each changed spec. A later live version changes only
    live_version and behind."""
    from tests.prd_approve import approve

    _lock_spec(db, "auth-flow", "## Flow\nv1")
    reader = prds_svc.create_prd(
        db, title="Reader", project_id="core",
        body="## Flow\nRely on @spec:auth-flow@1.0.\n\n"
             "### Acceptance\n- the flow follows auth-flow 1.0\n")
    documents_svc.put_document(db, project_id="core", kind="system_spec", slug="billing-flow",
                               title="billing-flow", body=_lockable("## Flow\nbilling v1"),
                               prd_id=reader.id, created_by=PERSON)
    approve(db, reader)

    before = _specs_by_slug(client, mcp_key, reader.id)
    assert before == {
        "auth-flow": {"project": "core", "slug": "auth-flow", "relation": "relies",
                      "base": None, "version": "1.0", "live_version": "1.0", "behind": 0, "live": False, "version_state": "approved"},
        "billing-flow": {"project": "core", "slug": "billing-flow", "relation": "changes",
                         "base": None, "version": "1.0", "live_version": "1.0", "behind": 0, "live": False, "version_state": "approved"},
    }

    _lock_spec(db, "auth-flow", "## Flow\nv2", base="1.0")
    after = _specs_by_slug(client, mcp_key, reader.id)
    assert after["auth-flow"] == {**before["auth-flow"], "live_version": "2.0", "behind": 1, "live": False, "version_state": "approved"}
    assert after["billing-flow"] == before["billing-flow"]


def test_a_versionless_citation_pins_the_live_version_at_approval(client, mcp_key, db):
    """Acceptance: a PRD whose body cites @spec:auth-flow and is approved while 2.0 is
    live still reports 2.0 after 3.0 goes live."""
    from tests.prd_approve import approve

    _lock_spec(db, "auth-flow", "## Flow\nv1")
    _lock_spec(db, "auth-flow", "## Flow\nv2", base="1.0")
    reader = prds_svc.create_prd(
        db, title="Reader", project_id="core",
        body="## Flow\nRely on @spec:auth-flow.\n\n"
             "### Acceptance\n- the flow follows the live auth flow\n")
    approve(db, reader)
    before = _specs_by_slug(client, mcp_key, reader.id)["auth-flow"]
    assert before == {"project": "core", "slug": "auth-flow", "relation": "relies",
                      "base": None, "version": "2.0", "live_version": "2.0", "behind": 0, "live": False, "version_state": "approved"}

    _lock_spec(db, "auth-flow", "## Flow\nv3", base="2.0")
    after = _specs_by_slug(client, mcp_key, reader.id)["auth-flow"]
    assert after == {**before, "live_version": "3.0", "behind": 1, "live": False, "version_state": "approved"}


def test_an_idea_or_unknown_version_pins_nothing_and_a_changed_spec_keeps_its_row(
        client, mcp_key, db):
    """A cited idea and a version nobody locked pin nothing; a token in a code span is
    not read; a PRD that changes a spec it also cites keeps its change row."""
    from tests.prd_approve import approve

    _lock_spec(db, "auth-flow", "## Flow\nv1")
    _lock_spec(db, "data-model", "## Model\nv1")
    documents_svc.put_document(db, project_id="core", kind="system_spec", slug="sketchpad",
                               title="sketchpad", body="## Ideas\nan idea", prd_id=None,
                               created_by=PERSON)
    reader = prds_svc.create_prd(
        db, title="Reader", project_id="core",
        body="## Flow\nChange @spec:auth-flow@1.0. Idea @spec:sketchpad. "
             "Unknown @spec:data-model@9.9.\n`@spec:data-model`\n\n"
             "### Acceptance\n- the flow changes\n")
    documents_svc.put_document(db, project_id="core", kind="system_spec", slug="auth-flow",
                               title="auth-flow", body=_lockable("## Flow\nv2"), prd_id=reader.id,
                               created_by=PERSON, base="1.0")
    approve(db, reader)
    assert _specs_by_slug(client, mcp_key, reader.id) == {
        "auth-flow": {"project": "core", "slug": "auth-flow", "relation": "changes",
                      "base": "1.0", "version": "2.0", "live_version": "2.0", "behind": 0, "live": False, "version_state": "approved"},
    }


def _specs_list(client, key, prd_id):
    return _call(client, key, "get_prd", prd_id=prd_id)["specs"]


def test_two_versions_of_one_spec_are_both_returned(client, mcp_key, db):
    """A body citing two locked versions of one spec records every version relied on."""
    from tests.prd_approve import approve

    _lock_spec(db, "auth-flow", "## Flow\nv1")
    _lock_spec(db, "auth-flow", "## Flow\nv2", base="1.0")
    reader = prds_svc.create_prd(
        db, title="Reader", project_id="core",
        body="## Flow\nRely on @spec:auth-flow@1.0 and @spec:auth-flow@2.0.\n\n"
             "### Acceptance\n- both versions are named\n")
    approve(db, reader)
    got = {(s["slug"], s["relation"], s["version"]) for s in _specs_list(client, mcp_key, reader.id)}
    assert got == {("auth-flow", "relies", "1.0"), ("auth-flow", "relies", "2.0")}


def test_a_reapproval_drops_a_removed_citation_and_keeps_a_produced_version(
        client, mcp_key, db):
    """A rebaseline that removes citations drops those ties. A PRD that produced 2.0
    and is re-approved citing 3.0 returns both the change and the new reliance.
    Lock-row settled_version history stays so a later draft can still settle."""
    from app.models import PrdSpec
    from tests.prd_approve import approve

    _lock_spec(db, "auth-flow", "## Flow\nv1")
    _lock_spec(db, "auth", "## Auth\nv1")
    reader = prds_svc.create_prd(
        db, title="Reader", project_id="core",
        body="## Flow\nRely on @spec:auth-flow@1.0 and @spec:auth@1.0.\n\n"
             "### Acceptance\n- both specs are named\n")
    approve(db, reader)
    assert {s["slug"] for s in _specs_list(client, mcp_key, reader.id)} == {"auth-flow", "auth"}

    prds_svc.request_rebaseline(db, reader, reason_type="learning",
                                reason="drop the citations", requested_by=PERSON)
    prds_svc.update_prd(db, reader.id, body=(
        "## Flow\nNo spec citation remains.\n\n"
        "### Acceptance\n- both specs are named\n"))
    approve(db, reader)
    assert _specs_list(client, mcp_key, reader.id) == []

    changer = prds_svc.create_prd(
        db, title="Changer", project_id="core",
        body="## Flow\nChange the flow.\n\n### Acceptance\n- the flow changes\n")
    documents_svc.put_document(db, project_id="core", kind="system_spec", slug="auth-flow",
                               title="auth-flow", body=_lockable("## Flow\nv2"), prd_id=changer.id,
                               created_by=PERSON, base="1.0")
    approve(db, changer)
    settled_before = list(db.scalars(select(PrdSpec.settled_version).where(
        PrdSpec.prd_id == changer.id, PrdSpec.slug == "auth-flow")))
    assert any(n > 0 for n in settled_before)

    _lock_spec(db, "auth-flow", "## Flow\nv3", base="2.0")
    prds_svc.request_rebaseline(db, changer, reason_type="learning",
                                reason="cite the newer lock", requested_by=PERSON)
    prds_svc.update_prd(db, changer.id, body=(
        "## Flow\nNow rely on @spec:auth-flow@3.0.\n\n"
        "### Acceptance\n- the flow changes\n"))
    approve(db, changer)
    got = {(s["relation"], s["base"], s["version"])
           for s in _specs_list(client, mcp_key, changer.id)}
    assert got == {("changes", "1.0", "2.0"), ("relies", None, "3.0")}
    settled_after = list(db.scalars(select(PrdSpec.settled_version).where(
        PrdSpec.prd_id == changer.id, PrdSpec.slug == "auth-flow")))
    assert set(settled_before) <= set(settled_after)


@pytest.mark.parametrize("token", [
    "@spec:auth-flow@2",
    "@spec:auth-flow@1.0.3",
    "@spec:auth-flow@1.0x",
    "@spec:auth_flow",
])
def test_a_malformed_citation_records_nothing(client, mcp_key, db, token):
    """The whole token is read; a partial match must not pin a prefix the author
    did not write. The well-formed cross-project form is GRPH-3264's own tests."""
    from app.services.citations import spec_tokens
    from tests.prd_approve import approve

    _lock_spec(db, "auth-flow", "## Flow\nv1")
    _lock_spec(db, "auth-flow", "## Flow\nv2", base="1.0")
    _lock_spec(db, "auth-flow", "## Flow\nv3", base="2.0")
    _lock_spec(db, "auth", "## Auth\nv1")
    body = (f"## Flow\nSee {token}.\n\n### Acceptance\n- nothing is pinned\n")
    assert spec_tokens(body) == []
    reader = prds_svc.create_prd(db, title="Reader", project_id="core", body=body)
    approve(db, reader)
    assert _specs_list(client, mcp_key, reader.id) == []


def test_an_items_brief_carries_the_base_and_produced_version(client, mcp_key, db):
    """A builder handed an item from the PRD is given the base and the produced
    version of each spec the PRD changes."""
    from tests.prd_approve import approve

    _lock_spec(db, "auth-flow", "## Flow\nv1")
    changer = prds_svc.create_prd(
        db, title="Changer", project_id="core",
        body="## Flow\nChange the flow.\n\n### Acceptance\n- the flow changes\n")
    documents_svc.put_document(db, project_id="core", kind="system_spec", slug="auth-flow",
                               title="auth-flow", body=_lockable("## Flow\nv2"), prd_id=changer.id,
                               created_by=PERSON, base="1.0")
    approve(db, changer)
    item = items_svc.create_item(db, project_id="core", title="Build the flow",
                                 prd_id=changer.id)
    details = _call(client, mcp_key, "get_item_details", id=item.id)
    want = [{"slug": "auth-flow", "base": "1.0", "version": "2.0"}]
    assert details["brief"]["specs"] == want
    assert details["specs"] == [{
        "project": "core", "slug": "auth-flow", "relation": "changes",
        "base": "1.0", "version": "2.0", "live_version": "2.0", "behind": 0, "live": False, "version_state": "approved"}]
    assert "auth-flow 1.0 -> 2.0" in details["brief"]["text"]


# ---- GRPH-3263 (second review): project scope, the back read, a cited older version ----

SHARED = "PRD-9263"  # a stored id two projects hold (GRPH-2537): the bare id names nobody


def _other_project(db, project_id="spec-twin"):
    from app.models import Project

    db.add(Project(id=project_id, name=project_id.title(), tag=project_id[:4].upper(),
                   org_id=db.get(Project, "core").org_id))
    db.commit()
    return project_id


def _lock_spec_in(db, project_id, slug, body, *, base=""):
    """`_lock_spec` for a project other than core."""
    from tests.prd_approve import approve

    prd = prds_svc.create_prd(db, title=f"{project_id} {slug} change", project_id=project_id,
                              body="## Flow\nchange\n\n### Acceptance\n- the flow changes\n")
    documents_svc.put_document(db, project_id=project_id, kind="system_spec", slug=slug,
                               title=slug, body=_lockable(body), prd_id=prd.id, created_by=PERSON,
                               base=base)
    approve(db, prd)
    return prd


def _shared_prd(db, project_id, body, number):
    from app.models import Prd

    row = Prd(id=SHARED, number=number, project_id=project_id, title="Shared", status="draft",
              version="v0.1", body=body, linked=[])
    db.add(row)
    db.commit()
    return row


def test_two_projects_sharing_a_stored_prd_id_keep_and_read_only_their_own_specs(
        client, mcp_key, db):
    """A PRD is (project_id, id). Approving core's PRD must not delete the citation
    pins of web's PRD under the same stored id, and each reads only its own rows:
    get_prd, the item read and the brief."""
    from app.models import Item, PrdSpec

    web = _other_project(db)
    _lock_spec(db, "auth-flow", "## Flow\ncore v1")
    _lock_spec_in(db, web, "auth-flow", "## Flow\nweb v1")
    _lock_spec_in(db, web, "auth-flow", "## Flow\nweb v2", base="1.0")

    theirs = _shared_prd(db, web, "## Flow\nRely on @spec:auth-flow@2.0.\n\n"
                                  "### Acceptance\n- the flow follows web's 2.0\n", 9263)
    documents_svc.put_document(db, project_id=web, kind="system_spec", slug="billing-flow",
                               title="billing-flow", body=_lockable("## Flow\nweb billing"),
                               prd_id=SHARED, created_by=PERSON)
    ours = _shared_prd(db, "core", "## Flow\nRely on @spec:auth-flow@1.0.\n\n"
                                   "### Acceptance\n- the flow follows core's 1.0\n", 9264)
    assert prds_svc.get_prd(db, SHARED) is None, "the id is not shared; nothing to prove"

    documents_svc.lock_prd_drafts(db, theirs)
    want_theirs = [
        {"project": web, "slug": "billing-flow", "relation": "changes", "base": None,
         "version": "1.0", "live_version": "1.0", "behind": 0, "live": False, "version_state": "approved"},
        {"project": web, "slug": "auth-flow", "relation": "relies", "base": None,
         "version": "2.0", "live_version": "2.0", "behind": 0, "live": False, "version_state": "approved"},
    ]
    assert documents_svc.specs_for_prd(db, SHARED, web) == want_theirs
    assert documents_svc.specs_for_prd(db, SHARED, "core") == []

    # Core approves, twice: each approval rewrites core's pins and nobody else's.
    want_ours = [{"project": "core", "slug": "auth-flow", "relation": "relies", "base": None,
                  "version": "1.0", "live_version": "1.0", "behind": 0, "live": False, "version_state": "approved"}]
    for _ in range(2):
        documents_svc.lock_prd_drafts(db, ours)
        assert documents_svc.specs_for_prd(db, SHARED, web) == want_theirs
        assert documents_svc.specs_for_prd(db, SHARED, "core") == want_ours
    stored = sorted((r.project_id, r.slug, r.relies_on, r.produces) for r in db.scalars(
        select(PrdSpec).where(PrdSpec.prd_id == SHARED)))
    assert stored == [("core", "auth-flow", "1.0", ""), (web, "auth-flow", "2.0", ""),
                      (web, "billing-flow", "", "1.0")]

    # Every reader is scoped: core's key and core's item see core's PRD, never web's change.
    assert _call(client, mcp_key, "get_prd", prd_id=SHARED, project_id="core")["specs"] == want_ours
    item = Item(id="IT-9263", number=9263, project_id="core", title="Build the flow",
                prd_id=SHARED, status="next")
    db.add(item)
    db.commit()
    details = _call(client, mcp_key, "get_item_details", id=item.id)
    assert details["specs"] == [] and details["brief"]["specs"] == []
    assert documents_svc.changed_specs_for_item(db, item) == []
    theirs_item = Item(id="IT-9264", number=9264, project_id=web, title="Build billing",
                       prd_id=SHARED, status="next")
    db.add(theirs_item)
    db.commit()
    assert documents_svc.changed_specs_for_item(db, theirs_item) == want_theirs[:1]


def test_the_filing_project_reading_its_item_back_is_given_no_specs(client, auth, db):
    """The receiving project's spec slugs and versions are not the filing side's to read:
    get_item_details read back across a link carries no `specs`, as get_prd carries none."""
    from app.models import Item
    from tests.prd_approve import approve
    from tests.test_project_link_reach import _back, _fix, _ok, _stored_item, world

    w = world(client, auth, source="Spec Back Source", target="Spec Back Target")
    key, _key_id, agent, _line_id = _back(client, auth, w)
    filed = _ok(client, key, "create_item", {
        "project_id": w.source, "agent_id": agent,
        **_fix("Found in the linker", "backend/app/services/documents.py"),
    })
    changer = prds_svc.create_prd(
        db, title="Changer", project_id=w.source,
        body="## Flow\nChange the flow.\n\n### Acceptance\n- the flow changes\n")
    documents_svc.put_document(db, project_id=w.source, kind="system_spec", slug="auth-flow",
                               title="auth-flow", body=_lockable("## Flow\nv1"), prd_id=changer.id,
                               created_by=PERSON)
    approve(db, changer)
    row = db.get(Item, _stored_item(filed["id"]))
    row.prd_id = changer.id
    db.commit()

    # The item's own project reads the change; the project that filed it does not.
    own = _ok(client, w.worker_key, "get_item_details", {"id": filed["id"], "agent_id": w.worker})
    assert [(s["slug"], s["base"], s["version"]) for s in own["specs"]] == [
        ("auth-flow", None, "1.0")]
    back = _ok(client, key, "get_item_details", {"id": filed["id"], "agent_id": agent})
    assert back["project_id"] == w.source
    assert "specs" not in back and "brief" not in back


def test_a_prd_that_changes_a_spec_and_cites_an_older_version_returns_both(
        client, mcp_key, db):
    """A PRD drafting 2.0 -> 3.0 whose body cites 1.0 relied on 1.0 too: the first
    approval returns the change and the reliance, and so does a second approval of the
    same body. A citation of the base, of the produced version, or a versionless one
    adds nothing to the change row."""
    from app.models import PrdSpec
    from tests.prd_approve import approve

    _lock_spec(db, "auth-flow", "## Flow\nv1")
    _lock_spec(db, "auth-flow", "## Flow\nv2", base="1.0")
    changer = prds_svc.create_prd(
        db, title="Changer", project_id="core",
        body="## Flow\nChange @spec:auth-flow@2.0, still honouring @spec:auth-flow@1.0. "
             "See @spec:auth-flow and @spec:auth-flow@3.0.\n\n"
             "### Acceptance\n- the flow changes\n")
    documents_svc.put_document(db, project_id="core", kind="system_spec", slug="auth-flow",
                               title="auth-flow", body=_lockable("## Flow\nv3"), prd_id=changer.id,
                               created_by=PERSON, base="2.0")
    approve(db, changer)
    want = [
        {"project": "core", "slug": "auth-flow", "relation": "changes", "base": "2.0",
         "version": "3.0", "live_version": "3.0", "behind": 0, "live": False, "version_state": "approved"},
        {"project": "core", "slug": "auth-flow", "relation": "relies", "base": None,
         "version": "1.0", "live_version": "3.0", "behind": 2, "live": False, "version_state": "approved"},
    ]
    assert _specs_list(client, mcp_key, changer.id) == want
    # Only 1.0 is stored as a pin: the change row already names 2.0 and 3.0.
    pins = [(r.slug, r.relies_on) for r in db.scalars(select(PrdSpec).where(
        PrdSpec.project_id == "core", PrdSpec.prd_id == changer.id,
        PrdSpec.settled_version == 0))]
    assert pins == [("auth-flow", "1.0")]

    prds_svc.request_rebaseline(db, changer, reason_type="learning",
                                reason="approve the same body again", requested_by=PERSON)
    approve(db, changer)
    assert _specs_list(client, mcp_key, changer.id) == want


# ---- GRPH-3264: a spec citation resolves to its version; specs in another project ----


def test_a_spec_citation_in_prose_and_a_diagram_label_resolves_to_its_version(client, auth, db):
    """Acceptance: `@spec:auth-flow@1.0` in prose and in a diagram label is a link to that
    version; a version that does not exist is unresolved with its reason."""
    _lock_spec(db, "auth-flow", "## Flow\nv1")  # locks 1.0
    sketch = ('{"shapes": [{"id": "s1", "kind": "rectangle", "x": 0, "y": 0, "w": 10, '
              '"h": 10, "label": "@spec:auth-flow@1.0", "style": {}}], "arrows": []}')
    body = ("## Flow\nRely on @spec:auth-flow@1.0.\n\n"
            "```mermaid\nflowchart LR\n  A[\"@spec:auth-flow@1.0\"] --> B\n```\n\n"
            f"```sketch\n{sketch}\n```\n")
    # The token is read from prose, the mermaid node label and the sketch shape label alike.
    assert citation_tokens(body).count("@spec:auth-flow@1.0") == 1
    assert "@spec:auth-flow@1.0" in citation_tokens(body)

    rows = prds_svc.resolve_diagram_citations(db, "core", ["@spec:auth-flow@1.0"])["citations"]
    assert rows[0]["status"] == "resolved", rows
    # The row carries what a link needs: the locked document's id and the owning project.
    assert rows[0]["spec"]["id"] and rows[0]["spec"]["project"] == "CP", rows
    # The one batch the reader sends answers the same.
    res = client.post("/api/documents/citations/resolve", headers=auth,
                      json={"project_id": "core", "citations": ["@spec:auth-flow@1.0"]})
    assert res.status_code == 200, res.text
    assert res.json()["citations"][0]["status"] == "resolved"

    missing = prds_svc.resolve_diagram_citations(db, "core", ["@spec:auth-flow@9.9"])["citations"]
    assert missing[0]["status"] == "unresolved" and missing[0]["reason"] == "no such version"
    unknown = prds_svc.resolve_diagram_citations(db, "core", ["@spec:no-such@1.0"])["citations"]
    assert unknown[0]["status"] == "unresolved" and unknown[0]["reason"] == "no such spec"


def test_a_versionless_spec_citation_means_the_live_version_and_an_idea_is_not_one(db):
    """A versionless token resolves to the newest locked version; a spec with only an
    idea has no live version, so the citation is unresolved rather than a link."""
    _lock_spec(db, "auth-flow", "## Flow\nv1")
    _lock_spec(db, "auth-flow", "## Flow\nv2", base="1.0")
    live = prds_svc.resolve_diagram_citations(db, "core", ["@spec:auth-flow"])["citations"]
    assert live[0]["status"] == "resolved", live

    documents_svc.put_document(db, project_id="core", kind="system_spec", slug="sketchpad",
                               title="sketchpad", body="## Flow\nan idea", prd_id=None,
                               created_by=PERSON)
    idea = prds_svc.resolve_diagram_citations(db, "core", ["@spec:sketchpad"])["citations"]
    assert idea[0]["status"] == "unresolved" and idea[0]["reason"] == "no locked version"


def _link_core_to_web(db):
    from app.services import project_links

    project_links.create(db, from_project_id="core", to_project_id="web", user_id="u1")


def test_a_prd_relies_on_a_spec_in_a_linked_project(client, mcp_key, db):
    """Acceptance: a PRD can rely on a spec in a linked project. Approval records the
    exact version, and the entry names the home project with its live version."""
    from tests.prd_approve import approve

    _lock_spec_in(db, "web", "auth-flow", "## Flow\nweb v1")  # web's auth-flow 1.0
    _link_core_to_web(db)
    reader = prds_svc.create_prd(
        db, title="Reader", project_id="core",
        body="## Flow\nRely on @spec:WA/auth-flow@1.0.\n\n"
             "### Acceptance\n- the flow follows web's 1.0\n")
    approve(db, reader)
    assert _specs_list(client, mcp_key, reader.id) == [
        {"project": "web", "slug": "auth-flow", "relation": "relies", "base": None,
         "version": "1.0", "live_version": "1.0", "behind": 0, "live": False, "version_state": "approved"}]
    # The citation itself resolves through the live link.
    rows = prds_svc.resolve_diagram_citations(db, "core", ["@spec:WA/auth-flow@1.0"])["citations"]
    assert rows[0]["status"] == "resolved", rows
    assert rows[0]["spec"]["id"], rows
    # A later web lock moves only live_version and behind, as a local one does.
    _lock_spec_in(db, "web", "auth-flow", "## Flow\nweb v2", base="1.0")
    assert _specs_list(client, mcp_key, reader.id) == [
        {"project": "web", "slug": "auth-flow", "relation": "relies", "base": None,
         "version": "1.0", "live_version": "2.0", "behind": 1, "live": False, "version_state": "approved"}]


def test_a_prd_cannot_own_a_draft_of_another_projects_spec(db):
    """Acceptance: a PRD cannot own a draft of a spec in another project. A write naming
    the cross-project slug is refused, and relying on it leaves no spec of it here."""
    from app import errors
    from tests.prd_approve import approve

    _lock_spec_in(db, "web", "auth-flow", "## Flow\nweb v1")
    _link_core_to_web(db)
    prd = prds_svc.create_prd(db, title="Reader", project_id="core",
                              body="## Flow\nx\n\n### Acceptance\n- x\n")
    with pytest.raises(errors.Validation, match="another project"):
        documents_svc.link_spec(db, project_id="core", slug="WA/auth-flow",
                                prd_id=prd.id, created_by=PERSON)
    with pytest.raises(errors.Validation, match="another project"):
        documents_svc.put_document(db, project_id="core", kind="system_spec",
                                   slug="WA/auth-flow", title="auth-flow",
                                   body="## Flow\nmine", prd_id=prd.id, created_by=PERSON)
    # Approving a PRD that cites web's spec records a reliance, never a core draft or lock.
    prd.body = ("## Flow\nRely on @spec:WA/auth-flow@1.0.\n\n"
                "### Acceptance\n- the flow follows web\n")
    db.commit()
    approve(db, prd)
    assert documents_svc._spec_rows(db, "core", "auth-flow") == []


def test_with_the_link_removed_the_cross_project_citation_is_unresolved(client, mcp_key, db):
    """Acceptance: with the link removed the citation is unresolved `no link to that
    project`, and a fresh approval pins nothing for it."""
    from app.services import project_links
    from tests.prd_approve import approve

    _lock_spec_in(db, "web", "auth-flow", "## Flow\nweb v1")
    _link_core_to_web(db)
    body = ("## Flow\nRely on @spec:WA/auth-flow@1.0.\n\n"
            "### Acceptance\n- the flow follows web\n")
    reader = prds_svc.create_prd(db, title="Reader", project_id="core", body=body)
    approve(db, reader)
    assert _specs_list(client, mcp_key, reader.id) != []  # pinned while the link is live

    project_links.remove(db, from_project_id="core", to_project_id="web", user_id="u1")
    rows = prds_svc.resolve_diagram_citations(db, "core", ["@spec:WA/auth-flow@1.0"])["citations"]
    assert rows[0]["status"] == "unresolved", rows
    assert rows[0]["reason"] == "no link to that project"
    # A rebaseline with the link gone rewrites the pins from the body: nothing to pin now.
    prds_svc.request_rebaseline(db, reader, reason_type="learning",
                                reason="the link is gone", requested_by=PERSON)
    approve(db, reader)
    assert _specs_list(client, mcp_key, reader.id) == []


@pytest.mark.parametrize("token", [
    "@spec:auth-flow@", "@spec:/auth-flow", "@spec:/auth-flow@1.0", "@spec:WA/auth-flow@",
    "@spec:WA/", "@spec:auth_flow@1.0", "@spec:auth-flow@2"])
def test_a_malformed_spec_token_is_unresolved_with_a_reason(db, token):
    """The whole token is checked first: a form `spec_tokens` would not pin is not
    reported as resolved."""
    _lock_spec_in(db, "web", "auth-flow", "## Flow\nweb v1")
    _lock_spec(db, "auth-flow", "## Flow\nv1")
    _link_core_to_web(db)
    row = prds_svc.resolve_diagram_citations(db, "core", [token])["citations"][0]
    assert row["status"] == "unresolved", row
    assert row["reason"] and "spec" not in row, row


def test_a_pin_whose_link_was_removed_keeps_its_version_and_reads_no_live_version(
        client, mcp_key, db):
    """After the link is removed a later lock in the other project is not read: the
    recorded version stays, live_version is null and the pin is not shown as current."""
    from app.services import project_links
    from tests.prd_approve import approve

    _lock_spec_in(db, "web", "auth-flow", "## Flow\nweb v1")
    _link_core_to_web(db)
    reader = prds_svc.create_prd(
        db, title="Reader", project_id="core",
        body="## Flow\nRely on @spec:WA/auth-flow@1.0.\n\n### Acceptance\n- follows web\n")
    approve(db, reader)
    project_links.remove(db, from_project_id="core", to_project_id="web", user_id="u1")
    _lock_spec_in(db, "web", "auth-flow", "## Flow\nweb v2", base="1.0")
    assert _specs_list(client, mcp_key, reader.id) == [
        {"project": "web", "slug": "auth-flow", "relation": "relies", "base": None,
         "version": "1.0", "live_version": None, "behind": 0, "live": False, "version_state": ""}]
