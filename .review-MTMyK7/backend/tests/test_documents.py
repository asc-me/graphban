"""GRPH-1275 — Document record: ledger rows, preamble, default index rule."""
from __future__ import annotations

import pytest

from app import errors
from app.mcp_server import LIVE_TOOL_COUNT, TOOLS
from sqlalchemy import select

from app.hashing import content_hash
from app.models import Document, DocumentChunk, Item
from app.services import documents as docs
from app.services import prds as prd_svc
from app.services import specs as specs_svc
from tests.prd_approve import approve

# Each section carries its own acceptance list: a grill completes only on a body
# decompose can read acceptance from (GRPH-2219).
BODY = (
    "## Tokens\nUse the teal accent everywhere.\n\n### Acceptance\n- the accent is teal\n\n"
    "## Spacing\nEight point grid.\n\n### Acceptance\n- spacing snaps to the grid\n"
)
KEY = "key:alex"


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
    return db.scalars(__import__("sqlalchemy").select(__import__("app.models", fromlist=["Project"]).Project.id)).first()


def _baselined(db, pid, title="Visual system", body=BODY):
    prd = prd_svc.create_prd(db, title=title, project_id=pid, body=body)
    approve(db, prd)
    assert prd_svc.baseline_of(db, prd.id) is not None
    return prd


def test_tools_are_in_the_manifest():
    names = {t["name"] for t in TOOLS}
    assert {"put_document", "get_document", "search_docs"} <= names
    assert all("outputSchema" in t for t in TOOLS)
    assert LIVE_TOOL_COUNT == len(TOOLS)


def test_put_document_refuses_every_kind_but_preamble(db, pid):
    prd = _baselined(db, pid)
    for kind in ("design_prompt", "canvas", "set_constraints", "design_review"):
        with pytest.raises(errors.Validation):
            docs.put_document(db, project_id=pid, kind=kind, body="x", prd_id=prd.id, created_by=KEY)


def test_preamble_is_written_by_a_person(db, pid):
    prd = _baselined(db, pid)
    with pytest.raises(errors.Validation):
        docs.put_document(db, project_id=pid, kind="preamble", body="x", prd_id=prd.id,
                          created_by="GRPH-A1")


def test_preamble_cites_baseline_hash_and_versions(db, pid):
    prd = _baselined(db, pid)
    a = docs.put_document(db, project_id=pid, kind="preamble", body="Be calm.", prd_id=prd.id,
                          created_by=KEY)
    from app.hashing import content_hash
    assert a["prd_hash"] == content_hash(prd_svc.baseline_of(db, prd.id).body)
    assert a["version"] == 1 and a["chunks"][0]["extractor_version"] == docs.EXTRACTOR_VERSION
    same = docs.put_document(db, project_id=pid, kind="preamble", body="Be calm.",
                             prd_id=prd.id, created_by=KEY)
    assert same["id"] == a["id"]
    b = docs.put_document(db, project_id=pid, kind="preamble", body="Be bold.", prd_id=prd.id,
                          created_by=KEY)
    assert b["version"] == 2
    assert db.get(Document, a["id"]).governing is False
    assert db.get(Document, a["id"]).chunks[0].governing is False


def test_preamble_needs_a_baselined_prd(db, pid):
    prd = prd_svc.create_prd(db, title="Draft", project_id=pid, body=BODY)
    with pytest.raises(errors.Validation):
        docs.put_document(db, project_id=pid, kind="preamble", body="x", prd_id=prd.id,
                          created_by=KEY)


def test_get_document_omits_blob_key_and_404s(db, pid):
    prd = _baselined(db, pid)
    d = docs.put_document(db, project_id=pid, kind="preamble", body="x", prd_id=prd.id,
                          created_by=KEY)
    assert "blob_key" not in docs.get_document(db, pid, d["id"])
    with pytest.raises(errors.NotFound):
        docs.get_document(db, pid, "DOC-missing")


def test_search_defaults_to_baseline_and_says_drafts_excluded(db, pid):
    base = _baselined(db, pid)
    draft = prd_svc.create_prd(db, title="Draft", project_id=pid,
                               body="## Secret\nzebra stripes\n")
    r = docs.search_docs(db, pid, "teal")
    assert [h["prd_id"] for h in r["results"]] == [base.id]
    from app.hashing import content_hash
    assert r["results"][0]["content_hash"] == content_hash(prd_svc.baseline_of(db, base.id).body)
    r = docs.search_docs(db, pid, "zebra")
    assert r["results"] == [] and "draft PRDs were excluded" in r["note"]
    r = docs.search_docs(db, pid, "zebra", include_drafts=True)
    assert r["results"][0]["prd_id"] == draft.id and r["results"][0]["status"] == "draft"


def test_baseline_text_stays_indexed_after_live_edit(db, pid):
    prd = _baselined(db, pid)
    prd.body = "## Tokens\nviolet only\n"
    db.commit()
    assert docs.search_docs(db, pid, "violet")["results"] == []
    assert docs.search_docs(db, pid, "teal")["results"]


def test_preamble_is_never_searched_or_embedded(db, pid, monkeypatch):
    from app.config import settings
    import app.embeddings as emb
    prd = _baselined(db, pid)
    monkeypatch.setattr(settings, "embed_provider", "openai")
    monkeypatch.setattr(emb, "safe_embed", lambda t: _vec())
    d = docs.put_document(db, project_id=pid, kind="preamble", body="quokka rules",
                          prd_id=prd.id, created_by=KEY)
    row = db.get(Document, d["id"])
    assert row.chunks and all(c.embedding is None for c in row.chunks)
    for flags in ({}, {"include_design": True}, {"include_design": True, "include_drafts": True}):
        assert not [h for h in docs.search_docs(db, pid, "quokka", **flags)["results"]
                    if h["kind"] == "preamble"]
    docs.backfill_embeddings(db)
    assert all(c.embedding is None for c in db.get(Document, d["id"]).chunks)


def test_set_constraints_never_searched(db, pid):
    prd = _baselined(db, pid)
    d = Document(id=docs.new_id(), project_id=pid, kind="set_constraints", prd_id=prd.id,
                 content_hash="sha256:x", accepted=True)
    docs._chunk(d, "## H\nokapi")
    db.add(d)
    db.commit()
    assert docs.search_docs(db, pid, "okapi", include_design=True,
                            include_drafts=True)["results"] == []


def test_prompt_is_embedded_only_when_approved_to_build(db, pid, monkeypatch):
    from app.config import settings
    import app.embeddings as emb
    prd = _baselined(db, pid)
    monkeypatch.setattr(settings, "embed_provider", "openai")
    monkeypatch.setattr(emb, "safe_embed", lambda t: _vec())
    d = Document(id=docs.new_id(), project_id=pid, kind="design_prompt", prd_id=prd.id,
                 content_hash="sha256:x")
    docs._chunk(d, "## Tokens\nokapi")  # Spacing is a gap
    assert docs.embed_document(db, d) == 0 and all(c.embedding is None for c in d.chunks)
    d2 = Document(id=docs.new_id(), project_id=pid, kind="design_prompt", prd_id=prd.id,
                  content_hash="sha256:y")
    docs._chunk(d2, "## Tokens\nokapi\n\n## Spacing\nfine")
    assert docs.embed_document(db, d2) == 2 and d2.chunks[0].embedding == _vec()


def test_search_does_not_write_an_unindexed_baseline(db, pid):
    from app.models import DocumentChunk
    prd = _baselined(db, pid)
    docs.drop_prd_chunks(db, prd)  # as if frozen before the index existed
    r = docs.search_docs(db, pid, "teal")
    assert r["results"][0]["source_id"] == prd.id and r["results"][0]["status"] == "baseline"
    assert r["ranking"] == "lexical"
    assert not list(db.scalars(select(DocumentChunk).where(DocumentChunk.prd_id == prd.id)))
    docs.backfill_embeddings(db)
    assert list(db.scalars(select(DocumentChunk).where(DocumentChunk.prd_id == prd.id)))


FULL = "## Tokens\nokapi\n\n## Spacing\nfine"


def test_only_an_approved_to_build_document_is_searchable(db, pid):
    prd = _baselined(db, pid)
    none = prd_svc.create_prd(db, title="Unbaselined", project_id=pid, body=BODY)
    for kind, text, owner, screen in (
            ("design_prompt", FULL, prd.id, "full"),         # every heading: approved
            ("design_prompt", "## Tokens\nokapi", prd.id, "gap"),  # one heading missing
            ("design_prompt", FULL, None, "nolink"),          # no linked PRD
            ("design_prompt", FULL, none.id, "nobaseline"),   # linked PRD has no baseline
            ("canvas", FULL, prd.id, "canvas")):
        d = Document(id=docs.new_id(), project_id=pid, kind=kind, prd_id=owner,
                     content_hash="sha256:x", accepted=True, screen=screen)
        docs._chunk(d, text)
        db.add(d)
    db.commit()
    r = docs.search_docs(db, pid, "okapi", include_design=True)
    assert [h["kind"] for h in r["results"]] == ["design_prompt"] and r["results"][0]["status"] == "approved"
    assert docs.search_docs(db, pid, "okapi")["results"] == []
    # the rest are drafts, listed on request and never as approved
    drafts = docs.search_docs(db, pid, "okapi", include_drafts=True, include_design=True)
    assert sorted(h["status"] for h in drafts["results"]) == ["approved", "draft", "draft", "draft"]


def test_stale_chunks_carry_reason_only_with_include_design(db, pid):
    prd = _baselined(db, pid)
    d = Document(id=docs.new_id(), project_id=pid, kind="design_prompt", prd_id=prd.id,
                 content_hash="sha256:x", accepted=True, status="stale", stale_reason="preamble")
    docs._chunk(d, FULL)
    db.add(d)
    db.commit()
    assert docs.search_docs(db, pid, "okapi")["results"] == []
    hit = docs.search_docs(db, pid, "okapi", include_design=True)["results"][0]
    assert hit["status"] == "stale" and hit["stale_reason"] == "preamble"


def test_old_extractor_chunks_stay_until_superseded(db, pid):
    prd = _baselined(db, pid)
    d = docs.put_document(db, project_id=pid, kind="preamble", body="x", prd_id=prd.id,
                          created_by=KEY)
    row = db.get(Document, d["id"])
    row.chunks[0].extractor_version = "0"
    db.commit()
    assert docs.get_document(db, pid, d["id"])["chunks"][0]["extractor_version"] == "0"


def _vec():
    from app.config import settings
    return [1.0] + [0.0] * (int(settings.embed_dim) - 1)


def _mcp(client, headers, name, arguments, call_id=1):
    return client.post(
        "/api/mcp",
        json={"jsonrpc": "2.0", "id": call_id, "method": "tools/call",
              "params": {"name": name, "arguments": arguments}},
        headers=headers,
    )


def test_mcp_round_trip(client, auth, db, pid):
    prd = _baselined(db, pid)
    key = client.post("/api/api-keys", json={"name": "docs-e2e"}, headers=auth).json()["plaintext"]
    h = {"X-API-Key": key}
    put = _mcp(client, h, "put_document", {
        "kind": "preamble", "prd_id": prd.id, "body": "## Voice\nquokka calm", "project_id": pid})
    assert "error" not in put.json(), put.text
    doc = put.json()["result"]["structuredContent"]
    got = _mcp(client, h, "get_document", {"id": doc["id"], "project_id": pid}, 2)
    assert got.json()["result"]["structuredContent"]["id"] == doc["id"]
    srch = _mcp(client, h, "search_docs", {"query": "teal", "project_id": pid}, 3)
    assert srch.json()["result"]["structuredContent"]["results"][0]["prd_id"] == prd.id


def test_mcp_put_document_refuses_a_session_seat_without_agent_id(client, auth, db, pid):
    """A registered seat that leaves out `agent_id` is still a seat: the session resolves it,
    so the preamble's person rule cannot be bypassed by omission (GRPH-1275 bounce)."""
    import json

    prd = _baselined(db, pid)
    key = client.post("/api/api-keys", json={"name": "docs-seat", "project_id": pid},
                      headers=auth).json()["plaintext"]
    init = client.post("/api/mcp", json={"jsonrpc": "2.0", "id": 1, "method": "initialize",
                                         "params": {}}, headers={"X-API-Key": key})
    h = {"X-API-Key": key, "Mcp-Session-Id": init.headers["mcp-session-id"]}
    # No seat: an all-in-one agent, which the role gate lets through without `agent_id`.
    reg = _mcp(client, h, "register_agent", {"label": "P"})
    assert json.loads(reg.json()["result"]["content"][0]["text"])["agent_id"]

    put = _mcp(client, h, "put_document", {
        "kind": "preamble", "prd_id": prd.id, "body": "## Voice\ncalm", "project_id": pid}, 2)
    body = put.json()
    assert "error" in body or body["result"].get("isError"), put.text
    assert "person" in put.text
    assert not db.scalars(__import__("sqlalchemy").select(Document).where(
        Document.project_id == pid, Document.kind == "preamble")).first()


def test_mcp_put_document_refuses_any_named_agent_id(client, auth, db, pid):
    prd = _baselined(db, pid)
    key = client.post("/api/api-keys", json={"name": "docs-named"}, headers=auth).json()["plaintext"]
    put = _mcp(client, {"X-API-Key": key}, "put_document", {
        "kind": "preamble", "prd_id": prd.id, "body": "x", "project_id": pid,
        "agent_id": "key:docs-named"})
    assert "person" in put.text


# ---- GRPH-1276: blob storage ----

class _Boom:
    name = "boom-s3"

    def put_bytes(self, key, data):
        raise OSError("connection refused")


def test_blob_put_stores_bytes_at_the_hash_and_shares_objects(db, pid, tmp_path):
    import hashlib

    from app.services.drive_sync import LocalFolderBackend

    be = LocalFolderBackend(tmp_path)
    data = b"\x89PNG canvas"
    a = docs.put_blob(db, project_id=pid, kind="canvas", data=data, mime="text/html",
                      screen="a", backend=be)
    b = docs.put_blob(db, project_id=pid, kind="canvas", data=data, mime="text/html",
                      screen="b", backend=be)
    digest = hashlib.sha256(data).hexdigest()
    assert a["blob_status"] == b["blob_status"] == "stored"
    assert a["content_hash"] == digest and a["blob_size"] == len(data)
    assert len(list((tmp_path / "blobs").rglob(digest))) == 1
    got, mime = docs.read_blob(db, pid, a["id"], backend=be)
    assert got == data and mime == "text/html"


def test_backend_failure_keeps_a_pending_row_and_retry_stores_same_hash(db, pid, tmp_path):
    from app.services.drive_sync import LocalFolderBackend

    data = b"bytes"
    with pytest.raises(errors.Unavailable) as ei:
        docs.put_blob(db, project_id=pid, kind="canvas", data=data, mime="x/y",
                      screen="s", backend=_Boom())
    assert "boom-s3" in str(ei.value)
    row = db.query(Document).filter_by(project_id=pid, kind="canvas").one()
    assert row.blob_status == "pending"
    d = docs.get_document(db, pid, row.id)
    assert d["blob_status"] == "pending" and "blob_key" not in d
    with pytest.raises(errors.BlobPending) as bi:
        docs.read_blob(db, pid, row.id, backend=LocalFolderBackend(tmp_path))
    assert row.content_hash in bi.value.hint
    be = LocalFolderBackend(tmp_path)
    again = docs.put_blob(db, project_id=pid, kind="canvas", data=data, mime="x/y",
                          screen="s", backend=be)
    assert again["id"] == row.id and again["blob_status"] == "stored"
    assert "blob_key" not in docs.get_document(db, pid, row.id)
    assert docs.read_blob(db, pid, row.id, backend=be)[0] == data
    with pytest.raises(errors.NotFound):
        docs.read_blob(db, pid, "DOC-missing", backend=be)


def test_superseded_blob_keeps_its_object(db, pid, tmp_path):
    from app.services.drive_sync import LocalFolderBackend

    be = LocalFolderBackend(tmp_path)
    one = docs.put_blob(db, project_id=pid, kind="canvas", data=b"1", mime="m", screen="s", backend=be)
    two = docs.put_blob(db, project_id=pid, kind="canvas", data=b"2", mime="m", screen="s", backend=be)
    assert two["version"] == 2 and two["governing"]
    assert docs.read_blob(db, pid, one["id"], backend=be)[0] == b"1"


def test_bytes_route_is_409_blob_pending(client, auth, db, pid):
    row = Document(id="DOC-pend", project_id=pid, kind="canvas", content_hash="ab" * 32,
                   blob_status="pending")
    db.add(row)
    db.commit()
    r = client.get("/api/documents/DOC-pend/bytes", headers=auth)
    assert r.status_code == 409 and r.json()["code"] == "blob_pending"
    assert client.get("/api/documents/DOC-nope/bytes", headers=auth).status_code == 404


def test_baseline_freeze_writes_prd_chunks_with_null_vector_under_stub(db, pid):
    from app.models import DocumentChunk
    from app.hashing import content_hash
    prd = _baselined(db, pid)
    rows = list(db.scalars(select(DocumentChunk).where(DocumentChunk.prd_id == prd.id)))
    assert rows and all(r.kind == "prd" and r.document_id is None and r.embedding is None
                        for r in rows)
    assert {r.content_hash for r in rows} == {content_hash(prd_svc.baseline_of(db, prd.id).body)}
    r = docs.search_docs(db, pid, "teal")
    assert r["ranking"] == "lexical" and "lexical" in r["ranking_note"]
    assert r["results"][0]["source_id"] == prd.id and r["results"][0]["kind"] == "prd"


def test_long_section_splits_on_paragraphs_and_cites_one_heading(monkeypatch):
    from app.config import settings
    monkeypatch.setattr(settings, "embed_max_chars", 30)
    parts = docs.extract("## Big\n" + "\n\n".join(["a" * 20, "b" * 20, "c" * 20]))
    assert [h for h, _ in parts] == ["Big"] * 3 and all(len(t) <= 30 for _, t in parts)


def test_semantic_ranking_when_vectors_exist(db, pid, monkeypatch):
    from app.config import settings
    from app.models import DocumentChunk
    import app.embeddings as emb
    prd = _baselined(db, pid)
    for c in db.scalars(select(DocumentChunk).where(DocumentChunk.prd_id == prd.id)):
        c.embedding = _vec()
    db.commit()
    monkeypatch.setattr(settings, "embed_provider", "openai")
    monkeypatch.setattr(emb, "safe_embed", lambda t: _vec())
    r = docs.search_docs(db, pid, "anything at all", top_k=1)
    assert r["ranking"] == "semantic" and len(r["results"]) == 1 and "ranking_note" not in r


def test_superseded_chunks_only_with_include_drafts(db, pid):
    from app.models import DocumentChunk
    prd = _baselined(db, pid)
    for c in db.scalars(select(DocumentChunk).where(DocumentChunk.prd_id == prd.id)):
        c.governing = False
    db.commit()
    r = docs.search_docs(db, pid, "teal", include_drafts=True)
    assert any(h["status"] == "superseded" for h in r["results"])


def test_named_draft_kind_does_not_let_in_superseded_chunks(db, pid):
    """GRPH-3148: `draft` under `kinds` is draft PRDs, not retired baselines. A superseded
    chunk is searched under `kinds` only when `status` names it."""
    from app.models import DocumentChunk
    prd = _baselined(db, pid)
    for c in db.scalars(select(DocumentChunk).where(DocumentChunk.prd_id == prd.id)):
        c.governing = False
    db.commit()
    r = docs.search_docs(db, pid, "teal", kinds=docs.DEFAULT_SEARCH_KINDS)
    assert not any(h["status"] == "superseded" for h in r["results"])
    r = docs.search_docs(db, pid, "teal", kinds=docs.DEFAULT_SEARCH_KINDS, status="superseded")
    assert r["results"] and all(h["status"] == "superseded" for h in r["results"])


# ---- GRPH-2804: a chunk without a vector is findable by its words ----

def _embedded_and_not(db, pid, monkeypatch, *, plain: int = 1):
    """Six embedded chunks, plus `plain` baselined PRDs stored with no vector."""
    from app.config import settings
    from app.models import DocumentChunk
    import app.embeddings as emb

    body = "".join(f"## Part {i}\nordinary words\n\n### Acceptance\n- it works\n\n" for i in range(6))
    vec_prd = _baselined(db, pid, title="Embedded", body=body)
    for c in db.scalars(select(DocumentChunk).where(DocumentChunk.prd_id == vec_prd.id)):
        c.embedding = _vec()
    db.commit()
    prds = [_baselined(db, pid, title=f"Plain {i}",
                       body="## Diagrams\nA wombat sketch.\n\n### Acceptance\n- it draws\n")
            for i in range(plain)]
    monkeypatch.setattr(settings, "embed_provider", "openai")
    monkeypatch.setattr(emb, "safe_embed", lambda t: _vec())
    return prds


@pytest.mark.parametrize("top_k", [1, 2, 3])
def test_a_chunk_without_a_vector_is_returned_within_top_k(db, pid, monkeypatch, top_k):
    (plain,) = _embedded_and_not(db, pid, monkeypatch)
    r = docs.search_docs(db, pid, "wombat", top_k=top_k)
    assert r["ranking"] == "mixed" and len(r["results"]) == top_k
    hit = next(h for h in r["results"] if h["prd_id"] == plain.id)
    assert hit["match"] == "text" and "wombat" in hit["text"]
    assert r["text_matches_cut"] == 0 and "cut by top_k" not in r["ranking_note"]


def test_text_matches_do_not_displace_the_best_vector_hit(db, pid, monkeypatch):
    """Both sides hold the query's word: the vector side leads and the two alternate."""
    _embedded_and_not(db, pid, monkeypatch, plain=3)
    r = docs.search_docs(db, pid, "acceptance", top_k=4)
    assert [h["match"] for h in r["results"]] == ["vector", "text", "vector", "text"]


def test_the_reply_counts_text_matches_cut_by_top_k(db, pid, monkeypatch):
    _embedded_and_not(db, pid, monkeypatch, plain=4)
    r = docs.search_docs(db, pid, "wombat", top_k=3)
    returned = sum(h["match"] == "text" for h in r["results"])
    assert returned == 2 and r["text_matches_cut"] == 4 - returned
    assert "2 substring match(es) were cut by top_k" in r["ranking_note"]


# ---- GRPH-3001: a chunk holding every term ranks ahead of a weak vector match ----

def _weakly_embedded(db, pid, monkeypatch, *, plain: int):
    """Six embedded chunks orthogonal to the query (cosine 0, below the floor) that still
    contain "acceptance", so the vector side is not out-termed; plus `plain` PRDs with no
    vector whose chunks contain every query term."""
    from app.config import settings
    from app.models import DocumentChunk
    import app.embeddings as emb

    body = "".join(f"## Part {i}\nordinary words\n\n### Acceptance\n- it works\n\n" for i in range(6))
    vec_prd = _baselined(db, pid, title="Embedded", body=body)
    far = [0.0, 1.0] + [0.0] * (int(settings.embed_dim) - 2)
    for c in db.scalars(select(DocumentChunk).where(DocumentChunk.prd_id == vec_prd.id)):
        c.embedding = far
    db.commit()
    prds = [_baselined(db, pid, title=f"Plain {i}",
                       body="## Diagrams\nA wombat sketch.\n\n### Acceptance\n- it draws\n")
            for i in range(plain)]
    monkeypatch.setattr(settings, "embed_provider", "openai")
    monkeypatch.setattr(emb, "safe_embed", lambda t: _vec())
    return prds


def test_every_term_text_match_ranks_ahead_of_a_vector_match_below_the_floor(db, pid, monkeypatch):
    plains = _weakly_embedded(db, pid, monkeypatch, plain=3)
    r = docs.search_docs(db, pid, "acceptance", top_k=3)
    assert r["ranking"] == "mixed" and r["similarity_floor"] == docs.SIMILARITY_FLOOR
    assert [h["match"] for h in r["results"]] == ["text"] * 3
    assert {h["prd_id"] for h in r["results"]} == {p.id for p in plains}
    assert r["text_matches_cut"] == 0
    r = docs.search_docs(db, pid, "acceptance", top_k=5)
    assert [h["match"] for h in r["results"]] == ["text"] * 3 + ["vector"] * 2
    assert all(h["score"] < docs.SIMILARITY_FLOOR for h in r["results"][3:])


def test_a_partial_text_match_still_alternates_with_a_weak_vector_match(db, pid, monkeypatch):
    """Only a chunk with every term jumps the floor: no chunk holds "zebra", so the plain
    chunk is a partial match and alternates with the weak vector matches as before."""
    _weakly_embedded(db, pid, monkeypatch, plain=1)
    r = docs.search_docs(db, pid, "acceptance zebra", top_k=4)
    assert [h["match"] for h in r["results"]] == ["vector", "text", "vector", "vector"]


def test_the_floor_cut_count_is_reported(db, pid, monkeypatch):
    _weakly_embedded(db, pid, monkeypatch, plain=4)
    r = docs.search_docs(db, pid, "acceptance", top_k=2)
    assert [h["match"] for h in r["results"]] == ["text", "text"]
    assert r["text_matches_cut"] == 2 and "2 substring match(es) were cut by top_k" in r["ranking_note"]


def test_text_ranking_prefers_the_chunk_with_every_term(db, pid):
    _baselined(db, pid, title="Noise",
               body="## Noise\n" + "scene " * 40 + "\n\n### Acceptance\n- ok\n")
    want = _baselined(db, pid, title="Exact",
                      body="## Exact\nfreeform scene fence\n\n### Acceptance\n- ok\n")
    r = docs.search_docs(db, pid, "freeform scene fence", top_k=1)
    assert r["results"][0]["prd_id"] == want.id and r["text_matches_cut"] == 1


def _shared_id_prd(db, pid, other_body):
    """Two projects holding one stored id, neither equal to its display key. Returns
    (ours, theirs), both drafts."""
    from app.models import Prd, Project

    oid = "other-holder"
    db.add(Project(id=oid, name="Other holder", tag="OTHR"))
    db.commit()
    rows = []
    for project_id, body in ((pid, BODY), (oid, other_body)):
        row = Prd(id="PRD-9002", number=9100 + len(rows), project_id=project_id, title="Shared",
                  status="draft", version="v0.1", body=body, linked=[])
        db.add(row)
        rows.append(row)
    db.commit()
    return rows


def _chunks(db, prd):
    from app.models import DocumentChunk
    return list(db.scalars(select(DocumentChunk).where(
        DocumentChunk.project_id == prd.project_id, DocumentChunk.prd_id == prd.id,
        DocumentChunk.governing.is_(True))))


def test_a_baseline_under_a_shared_stored_id_is_indexed_with_vectors(db, pid, monkeypatch):
    from app.config import settings
    from app.models import Prd
    import app.embeddings as emb

    ours, theirs = _shared_id_prd(
        db, pid, "## Other\nplatypus\n\n### Acceptance\n- it swims\n")
    assert db.get(Prd, "PRD-9002") is None  # the bare id names nobody
    monkeypatch.setattr(settings, "embed_provider", "openai")
    monkeypatch.setattr(emb, "safe_embed", lambda t: _vec())
    prd_svc.freeze_baseline(db, ours)
    prd_svc.freeze_baseline(db, theirs)

    for prd, word in ((ours, "teal"), (theirs, "platypus")):
        rows = _chunks(db, prd)
        assert rows and all(c.embedding is not None for c in rows)
        assert any(word in c.text for c in rows)
        r = docs.search_docs(db, prd.project_id, word)
        assert r["ranking"] == "semantic" and any(word in h["text"] for h in r["results"])

    # Dropping one project's chunks leaves the other's, and a backfill restores them.
    docs.drop_prd_chunks(db, ours)
    assert not _chunks(db, ours) and _chunks(db, theirs)
    r = docs.search_docs(db, pid, "teal")  # unindexed: read from its OWN baseline
    assert r["results"] and all("platypus" not in h["text"] for h in r["results"])
    docs.backfill_embeddings(db)
    assert all(c.embedding is not None for c in _chunks(db, ours)) and _chunks(db, ours)


def test_documents_cite_a_prd_whose_stored_id_is_shared(db, pid):
    ours, theirs = _shared_id_prd(
        db, pid, "## Other\nplatypus\n\n### Acceptance\n- it swims\n")
    prd_svc.freeze_baseline(db, ours)
    prd_svc.freeze_baseline(db, theirs)
    from app.hashing import content_hash
    pre = docs.put_document(db, project_id=pid, kind="preamble", body="Be calm.",
                            prd_id="PRD-9002", created_by=KEY)
    assert pre["prd_hash"] == content_hash(ours.body)
    ref = docs.put_document(db, project_id=pid, kind="reference", title="Review", body="notes",
                            prd_id="PRD-9002", created_by=KEY)
    assert ref["prd_id"] == "PRD-9002"


def test_prose_and_two_diagrams_resolve_in_one_request(client, auth, db, pid, monkeypatch):
    """GRPH-3005 — one POST carries a document's prose and both diagrams' citations."""
    from app.models import CodeNode
    from app.services import items as items_svc

    item = items_svc.create_item(db, title="cited", project_id=pid)
    prd = prd_svc.create_prd(db, title="Cited", project_id=pid, body="## Storage port\n\nx\n")
    ref = docs.put_reference(db, project_id=pid, title="Notes", body="n", created_by=KEY)
    db.add(CodeNode(id="cn_3005", project_id=pid, path="web/src/lib/markdown.tsx", kind="file", fresh=True))
    db.commit()
    prose = [f"@prd:{prd.id}", f"@doc:{ref['id']}"]
    diagram_one = [f"@item:{item.id}", "@code:web/src/lib/markdown.tsx"]
    diagram_two = [f"@prd:{prd.id}#Storage port", f"@item:{item.id}", "@code:gone.py"]
    tokens = prose + diagram_one + diagram_two

    calls: list[list[str]] = []
    looked_up: list[str] = []
    real = docs.resolve_citations
    real_item = prd_svc._resolve_item
    monkeypatch.setattr(docs, "resolve_citations", lambda db_, p, t: calls.append(list(t)) or real(db_, p, t))
    monkeypatch.setattr(prd_svc, "_resolve_item",
                        lambda db_, p, ref_: looked_up.append(ref_) or real_item(db_, p, ref_))

    res = client.post("/api/documents/citations/resolve", headers=auth,
                      json={"project_id": pid, "citations": tokens})
    assert res.status_code == 200, res.text
    assert calls == [tokens]  # one request, every token in it
    rows = res.json()["citations"]
    assert [r["token"] for r in rows] == tokens
    assert [r["status"] for r in rows] == ["resolved"] * 6 + ["unresolved"], rows
    assert rows[-1]["reason"] == "not in the code graph"
    assert looked_up == [item.id]  # an item cited in both diagrams is looked up once


# ---- GRPH-3257: a system-spec idea has no PRD ----

PERSON = "user:owner"


def _idea(db, pid, body, *, slug="auth-flow", title="Auth flow", by=PERSON, raw=False,
          **kw):
    if not raw and "```" not in body and "## Rules" not in body and body.startswith("## Flow\nv"):
        body = _lockable(body)  # a bare placeholder idea that must lock (GRPH-3267)
    return docs.put_document(db, project_id=pid, kind="system_spec", body=body, title=title,
                             slug=slug, prd_id=kw.pop("prd_id", None), created_by=by, **kw)


def test_an_idea_is_created_and_edited_with_no_prd_by_a_person_and_by_an_agent_key(
        client, auth, db, pid):
    """Acceptance: an idea can be created and edited with no PRD, by a person and by an
    agent key with write."""
    created = client.put("/api/specs/ideas", headers=auth, json={
        "project_id": pid, "slug": "auth-flow", "title": "Auth flow",
        "body": "## Flow\nperson first",
    })
    assert created.status_code == 200, created.text
    person = created.json()
    assert person["kind"] == "system_spec" and person["status"] == "idea"
    assert person["prd_id"] is None and person["governing"] is False
    assert person["slug"] == "auth-flow" and person["version"] == 1

    edited = client.put("/api/specs/ideas", headers=auth, json={
        "project_id": pid, "slug": "auth-flow", "title": "Auth flow",
        "body": "## Flow\nperson edit",
    })
    assert edited.status_code == 200, edited.text
    assert edited.json()["version"] == 2 and edited.json()["id"] != person["id"]
    assert edited.json()["prd_id"] is None

    key = client.post("/api/api-keys", json={"name": "idea-writer"},
                      headers=auth).json()["plaintext"]
    h = {"X-API-Key": key}

    def call(name, args, i=1):
        return client.post("/api/mcp", json={"jsonrpc": "2.0", "id": i, "method": "tools/call",
                           "params": {"name": name, "arguments": {**args, "project_id": pid}}},
                           headers=h).json()

    put = call("put_document", {"kind": "system_spec", "slug": "billing-flow",
                                "title": "Billing", "body": "## Flow\nagent first"})
    assert "error" not in put, put
    agent = put["result"]["structuredContent"]
    assert agent["status"] == "idea" and agent["prd_id"] is None and agent["governing"] is False
    again = call("put_document", {"kind": "system_spec", "slug": "billing-flow",
                                  "title": "Billing", "body": "## Flow\nagent edit"}, 2)
    edited_agent = again["result"]["structuredContent"]
    assert edited_agent["version"] == 2 and edited_agent["id"] != agent["id"]
    got = call("get_document", {"id": edited_agent["id"]}, 3)["result"]["structuredContent"]
    assert "agent edit" in got["chunks"][0]["text"]

    listed = client.get("/api/specs/library", params={"project_id": pid}, headers=auth).json()
    slugs = {row["slug"] for row in listed["ideas"]}
    assert slugs == {"auth-flow", "billing-flow"}
    assert all(row["status"] == "idea" for row in listed["ideas"])


def test_an_idea_refuses_a_prd_id(db, pid):
    """A write with a PRD is a draft link (GRPH-3258), not an idea. A missing spec is 404."""
    with pytest.raises(errors.NotFound, match="not found"):
        _idea(db, pid, "x", prd_id="PRD-missing")


def test_a_prd_can_cite_an_idea_and_the_citation_is_labeled(client, auth, db, pid):
    """A PRD cites an idea with `@doc:`; the citation resolves and is labeled as an idea.
    Citing does not lock it (GRPH-3257)."""
    idea = _idea(db, pid, "## Flow\ncite me")
    token = f"@doc:{idea['id']}"
    rows = prd_svc.resolve_diagram_citations(db, pid, [token])["citations"]
    assert rows[0]["status"] == "resolved", rows
    assert rows[0]["label"] == "idea"
    assert idea["governing"] is False and idea["status"] == "idea"

    res = client.post("/api/documents/citations/resolve", headers=auth,
                      json={"project_id": pid, "citations": [token]})
    assert res.status_code == 200, res.text
    cited = res.json()["citations"][0]
    assert cited["status"] == "resolved" and cited["label"] == "idea"

    prd = prd_svc.create_prd(db, title="Cites an idea", project_id=pid,
                             body=f"## Flow\nSee {token}.\n")
    stored = docs.get_document(db, pid, idea["id"])
    assert stored["governing"] is False and stored["status"] == "idea"
    assert prd.id


# ---- GRPH-3258: linking an idea makes a draft; withdraw returns it to an idea ----


def _history(db, pid, slug):
    return list(db.scalars(select(Document).where(
        Document.project_id == pid, Document.kind == "system_spec",
        Document.slug == slug).order_by(Document.version)))


def test_linking_an_idea_keeps_text_number_and_history_and_approval_locks_at_1_0(db, pid):
    """Acceptance: linking an idea at 0.3 keeps text, number and history; approving
    that PRD locks it at 1.0."""
    from tests.prd_approve import approve

    first = _idea(db, pid, "## Flow\nv1")
    _idea(db, pid, "## Flow\nv2")
    idea = _idea(db, pid, "## Flow\nv3")
    assert idea["version"] == 3 and idea["spec_version"] == "0.3"
    before = [(r.id, r.version, r.content_hash) for r in _history(db, pid, "auth-flow")]
    assert len(before) == 3

    prd = prd_svc.create_prd(db, title="Auth draft", project_id=pid, body=BODY)
    linked = docs.put_document(
        db, project_id=pid, kind="system_spec", body=_lockable("## Flow\nv3"), title="Auth flow",
        slug="auth-flow", prd_id=prd.id, created_by=PERSON)
    assert linked["id"] == idea["id"]
    assert linked["status"] == "draft" and linked["prd_id"] == prd.id
    assert linked["spec_version"] == "0.3" and linked["version"] == 3
    assert linked["content_hash"] == idea["content_hash"]
    stored = docs.get_document(db, pid, idea["id"])
    assert "v3" in stored["chunks"][0]["text"]
    after_link = [(r.id, r.version, r.content_hash) for r in _history(db, pid, "auth-flow")]
    assert after_link == before
    assert all(r.status == "draft" and r.prd_id == prd.id for r in _history(db, pid, "auth-flow"))

    approve(db, prd)
    locked = docs.get_document(db, pid, _history(db, pid, "auth-flow")[-1].id)
    assert prd_svc.get_prd(db, prd.id).status == "approved"
    assert locked["status"] == "approved" and locked["spec_version"] == "1.0"
    assert locked["governing"] is True
    assert "v3" in locked["chunks"][0]["text"]
    hist = _history(db, pid, "auth-flow")
    assert [r.version for r in hist] == [1, 2, 3, 4]
    assert hist[2].content_hash == idea["content_hash"]


def test_withdrawing_a_prd_returns_the_draft_to_an_idea_and_does_not_reuse_the_number(db, pid):
    """Acceptance: withdrawing a PRD turns its draft back into an idea with text and
    history unchanged, and the number is not given to a later save."""
    first = _idea(db, pid, "## Flow\nv1")
    _idea(db, pid, "## Flow\nv2")
    idea = _idea(db, pid, "## Flow\nv3")
    hashes = [r.content_hash for r in _history(db, pid, "auth-flow")]
    prd = prd_svc.create_prd(db, title="Auth withdraw", project_id=pid, body=BODY)
    docs.link_spec(db, project_id=pid, slug="auth-flow", prd_id=prd.id, created_by=PERSON)
    prd.filed_from_project_id = "other"
    prd_svc.withdraw_filed_prd(db, prd, closed_by=PERSON)

    rows = _history(db, pid, "auth-flow")
    current = rows[-1]
    assert current.status == "idea" and current.prd_id is None
    assert current.version == 3 and current.spec_minor == 3
    assert current.content_hash == idea["content_hash"]
    assert [r.content_hash for r in rows] == hashes
    assert docs.get_document(db, pid, first["id"])["chunks"][0]["text"]

    again = _idea(db, pid, "## Flow\nv4")
    assert again["version"] == 4 and again["spec_version"] == "0.4"
    assert again["version"] != 3


def test_unlinking_a_draft_returns_it_to_an_idea(db, pid):
    idea = _idea(db, pid, "## Flow\nkeep me")
    prd = prd_svc.create_prd(db, title="Auth unlink", project_id=pid, body=BODY)
    docs.link_spec(db, project_id=pid, slug="auth-flow", prd_id=prd.id)
    back = docs.unlink_spec(db, project_id=pid, slug="auth-flow", prd_id=prd.id)
    assert back["status"] == "idea" and back["prd_id"] is None
    assert back["id"] == idea["id"] and back["content_hash"] == idea["content_hash"]
    assert back["spec_version"] == "0.1"


def _lockable(body):
    """A draft body that can lock: the diagram and Rules section the grill holds on
    (GRPH-3267). Drafts that test something else go through this."""
    return body + "\n" + _SPEC_DIAGRAM + "\n## Rules\nmust hold\n"


def _draft(db, pid, body, prd_ref, *, slug="auth-flow", title="Auth flow", raw=False):
    return docs.put_document(db, project_id=pid, kind="system_spec",
                             body=body if raw else _lockable(body),
                             title=title,
                             slug=slug, prd_id=prd_ref, created_by=PERSON)


def _other_refs(db, pid, prd):
    """The PRD's number and its id in lower case: two references `get_prd` also takes."""
    import re

    number, lower = re.search(r"(\d+)$", prd.id).group(1), prd.id.lower()
    assert number != prd.id and lower != prd.id
    for ref in (number, lower):
        assert prd_svc.get_prd(db, ref, project_ids=[pid]).id == prd.id
    return number, lower


def test_a_draft_saved_under_a_number_and_a_lower_case_id_locks_at_1_0(db, pid):
    """The stored owner is the PRD's id whatever reference the save used, so approval
    finds the draft. Stored as given, the second save was passed over: PRD approved,
    spec left a draft at 0.2."""
    prd = prd_svc.create_prd(db, title="Auth by reference", project_id=pid, body=BODY)
    number, lower = _other_refs(db, pid, prd)
    first = _draft(db, pid, "## Flow\nv1", number)
    second = _draft(db, pid, "## Flow\nv2", lower)
    assert first["prd_id"] == prd.id and second["prd_id"] == prd.id
    assert second["status"] == "draft" and second["spec_version"] == "0.2"
    assert {r.prd_id for r in _history(db, pid, "auth-flow")} == {prd.id}

    approve(db, prd)
    assert prd_svc.get_prd(db, prd.id).status == "approved"
    newest = _history(db, pid, "auth-flow")[-1]
    assert newest.status == "approved" and (newest.spec_major, newest.spec_minor) == (1, 0)
    assert "v2" in docs.get_document(db, pid, newest.id)["chunks"][0]["text"]


def test_an_idea_linked_by_number_then_saved_by_lower_case_id_locks_at_1_0(db, pid):
    _idea(db, pid, "## Flow\nv1")
    prd = prd_svc.create_prd(db, title="Auth linked by number", project_id=pid, body=BODY)
    number, lower = _other_refs(db, pid, prd)
    linked = docs.link_spec(db, project_id=pid, slug="auth-flow", prd_id=number)
    assert linked["prd_id"] == prd.id
    saved = _draft(db, pid, "## Flow\nv2", lower)
    assert saved["prd_id"] == prd.id and saved["spec_version"] == "0.2"
    approve(db, prd)
    newest = _history(db, pid, "auth-flow")[-1]
    assert prd_svc.get_prd(db, prd.id).status == "approved"
    assert newest.status == "approved" and (newest.spec_major, newest.spec_minor) == (1, 0)


def test_a_draft_the_prd_owns_and_cannot_lock_holds_approval_and_is_named(db, pid):
    """A newest version that is not this PRD's own draft is never passed over: the grill
    stays open and names the spec, and the lock itself refuses."""
    prd = prd_svc.create_prd(db, title="Auth unlockable", project_id=pid, body=BODY)
    _draft(db, pid, "## Flow\nv1", prd.id)
    _draft(db, pid, "## Flow\nv2", prd.id)
    newest = _history(db, pid, "auth-flow")[-1]
    newest.prd_id = prd.id.lower()  # a row stored under another reference to the PRD
    db.commit()

    with pytest.raises(errors.Validation, match="auth-flow"):
        docs.lock_prd_drafts(db, prd, commit=False)
    db.rollback()
    approve(db, prd)
    assert prd_svc.get_prd(db, prd.id).status != "approved"
    held = prd_svc.completion(db, prd.id, project_id=pid)
    assert held["complete"] is False
    assert any("auth-flow" in q and "cannot be locked" in q
               for q in held["outstanding_questions"])
    rows = _history(db, pid, "auth-flow")
    assert [r.status for r in rows] == ["draft", "draft"]

    with pytest.raises(errors.Validation) as held:
        docs.lock_prd_drafts(db, prd, commit=False)
    assert "unlink" in (held.value.hint or "").lower()
    assert "link it again" in (held.value.hint or "").lower()
    db.rollback()

    # Unlinked and linked again, the same PRD can lock. Linking after the last
    # answer reopens the grill (GRPH-3267): the adopted draft was not in the
    # hash record, so a further answer is what lets approval lock it.
    docs.unlink_spec(db, project_id=pid, slug="auth-flow", prd_id=prd.id)
    assert {(r.status, r.prd_id) for r in _history(db, pid, "auth-flow")} == {("idea", None)}
    docs.link_spec(db, project_id=pid, slug="auth-flow", prd_id=prd.id)
    assert prd_svc.completion(db, prd.id, project_id=pid)["complete"] is False
    approve(db, prd)
    assert prd_svc.completion(db, prd.id, project_id=pid)["complete"] is True
    assert prd_svc.get_prd(db, prd.id).status == "approved"
    assert _history(db, pid, "auth-flow")[-1].status == docs.LOCKED


@pytest.mark.parametrize("slug", ["", "Bad Slug!", "../../etc/x"])
def test_a_spec_started_from_a_prd_refuses_a_slug_that_is_not_a_spec_slug(db, pid, slug):
    """The same check as an idea's: a slug becomes a file path."""
    prd = prd_svc.create_prd(db, title="Auth slug", project_id=pid, body=BODY)
    with pytest.raises(errors.Validation, match="not a spec slug"):
        _draft(db, pid, "## Flow\nv1", prd.id, slug=slug)
    with pytest.raises(errors.Validation, match="not a spec slug"):
        docs.link_spec(db, project_id=pid, slug=slug, prd_id=prd.id)
    with pytest.raises(errors.Validation, match="not a spec slug"):
        _idea(db, pid, "## Flow\nv1", slug=slug)
    assert db.scalars(select(Document).where(
        Document.project_id == pid, Document.kind == "system_spec")).all() == []


def test_an_approved_prd_takes_no_draft(db, pid):
    """Its approval has passed, so a draft linked now would never lock."""
    idea = _idea(db, pid, "## Flow\nv1")
    prd = prd_svc.create_prd(db, title="Auth approved", project_id=pid, body=BODY)
    approve(db, prd)
    assert prd.status == "approved"
    with pytest.raises(errors.Validation, match="already approved"):
        docs.link_spec(db, project_id=pid, slug="auth-flow", prd_id=prd.id)
    with pytest.raises(errors.Validation, match="already approved"):
        _draft(db, pid, "## Flow\nv2", prd.id)
    with pytest.raises(errors.Validation, match="already approved"):
        _draft(db, pid, "## Flow\nnew", prd.id, slug="billing-flow", title="Billing")
    rows = _history(db, pid, "auth-flow")
    assert [(r.id, r.status, r.prd_id) for r in rows] == [(idea["id"], "idea", None)]
    assert _history(db, pid, "billing-flow") == []


def test_a_closed_prd_takes_no_draft(db, pid):
    idea = _idea(db, pid, "## Flow\nv1")
    prd = prd_svc.create_prd(db, title="Auth closed", project_id=pid, body=BODY)
    prd.filed_from_project_id = "other"
    prd_svc.withdraw_filed_prd(db, prd, closed_by=PERSON)
    assert prd.status == "closed"
    with pytest.raises(errors.Validation, match="is closed"):
        docs.link_spec(db, project_id=pid, slug="auth-flow", prd_id=prd.id)
    with pytest.raises(errors.Validation, match="is closed"):
        _draft(db, pid, "## Flow\nv2", prd.id)
    with pytest.raises(errors.Validation, match="is closed"):
        _draft(db, pid, "## Flow\nnew", prd.id, slug="billing-flow", title="Billing")
    rows = _history(db, pid, "auth-flow")
    assert [(r.id, r.status, r.prd_id) for r in rows] == [(idea["id"], "idea", None)]


def test_an_approved_prd_with_an_open_rebaseline_takes_a_draft_and_locks_it(db, pid):
    """A rebaseline re-opens the grill, so its approval is still to come."""
    _idea(db, pid, "## Flow\nv1")
    prd = prd_svc.create_prd(db, title="Auth rebaseline", project_id=pid, body=BODY)
    approve(db, prd)
    prd_svc.request_rebaseline(db, prd, reason_type="learning",
                               reason="the flow changed", requested_by=PERSON)
    linked = docs.link_spec(db, project_id=pid, slug="auth-flow", prd_id=prd.id)
    assert linked["status"] == "draft" and linked["prd_id"] == prd.id
    saved = _draft(db, pid, "## Flow\nv2", prd.id)
    assert saved["spec_version"] == "0.2"
    approve(db, prd)
    assert prd_svc.get_prd(db, prd.id).status == "approved"
    newest = _history(db, pid, "auth-flow")[-1]
    assert newest.status == "approved" and (newest.spec_major, newest.spec_minor) == (1, 0)


def test_finishing_the_grill_approves_and_locks_in_one_commit(db, pid, monkeypatch):
    """Acceptance (GRPH-3260): finishing the grill of a PRD that owns a draft at 0.3
    approves it and locks the draft at 1.0, in one transaction. The lock runs with
    `commit=False` and nothing inside it commits, so a sabotage that commits the
    approval and the lock separately fails here."""
    _idea(db, pid, "## Flow\nv1")
    _idea(db, pid, "## Flow\nv2")
    _idea(db, pid, "## Flow\nv3")
    prd = prd_svc.create_prd(db, title="Auth one approval", project_id=pid, body=BODY)
    docs.link_spec(db, project_id=pid, slug="auth-flow", prd_id=prd.id)
    assert _history(db, pid, "auth-flow")[-1].spec_minor == 3

    commits, during = [], []
    real_commit, real_lock = db.commit, docs.lock_prd_drafts

    def commit():
        commits.append(1)
        real_commit()

    def lock(db_, prd_, **kw):
        before = len(commits)
        out = real_lock(db_, prd_, **kw)
        during.append((len(out), len(commits) - before, kw))
        return out

    monkeypatch.setattr(db, "commit", commit)
    monkeypatch.setattr(docs, "lock_prd_drafts", lock)
    approve(db, prd)
    assert during == [(1, 0, {"commit": False})]
    assert prd_svc.get_prd(db, prd.id).status == "approved"
    newest = _history(db, pid, "auth-flow")[-1]
    assert newest.status == docs.LOCKED and (newest.spec_major, newest.spec_minor) == (1, 0)


def test_a_lock_that_fails_leaves_the_prd_unapproved_and_nothing_locked(db, pid, monkeypatch):
    """Acceptance (GRPH-3260): if locking fails, the PRD is not approved — both happen
    or neither does. The failure lands on the SECOND spec's locked row, so a sabotage
    that commits the approval before the lock, or locks each spec in its own commit,
    fails here. With the failure gone, the same PRD approves and both specs lock."""
    _idea(db, pid, "## Flow\nv1")
    _idea(db, pid, "## Flow\nv2")
    _idea(db, pid, "## Flow\nv3")
    prd = prd_svc.create_prd(db, title="Auth atomic", project_id=pid, body=BODY)
    docs.link_spec(db, project_id=pid, slug="auth-flow", prd_id=prd.id)
    _draft(db, pid, "## Flow\nbill v1", prd.id, slug="billing-flow", title="Billing")
    slugs = ("auth-flow", "billing-flow")
    before = {s: [(r.id, r.status, r.version, r.spec_major, r.spec_minor)
                  for r in _history(db, pid, s)] for s in slugs}

    real_record = docs.citations_svc.record_document

    def record(db_, doc):
        if doc.kind == docs.SYSTEM_SPEC and doc.status == docs.LOCKED \
                and doc.slug == "billing-flow":
            raise RuntimeError("the lock fails on the second spec")
        return real_record(db_, doc)

    monkeypatch.setattr(docs.citations_svc, "record_document", record)
    with pytest.raises(RuntimeError, match="second spec"):
        approve(db, prd)
    db.rollback()
    assert prd_svc.get_prd(db, prd.id).status != "approved"
    for s in slugs:
        assert [(r.id, r.status, r.version, r.spec_major, r.spec_minor)
                for r in _history(db, pid, s)] == before[s]

    monkeypatch.undo()
    approve(db, prd)
    assert prd_svc.get_prd(db, prd.id).status == "approved"
    for s in slugs:
        newest = _history(db, pid, s)[-1]
        assert newest.status == docs.LOCKED and (newest.spec_major, newest.spec_minor) == (1, 0)


def test_release_and_unlink_without_commit_leave_the_transaction_open(db, pid):
    """`commit=False` holds all the way down: close and withdraw release drafts inside
    their own transaction, so a rollback there takes the release back with it."""
    _idea(db, pid, "## Flow\nv1")
    prd = prd_svc.create_prd(db, title="Auth one transaction", project_id=pid, body=BODY)
    docs.link_spec(db, project_id=pid, slug="auth-flow", prd_id=prd.id)

    assert docs.release_prd_drafts(db, prd, commit=False) == 1
    assert _history(db, pid, "auth-flow")[-1].status == "idea"
    db.rollback()
    row = _history(db, pid, "auth-flow")[-1]
    assert row.status == "draft" and row.prd_id == prd.id

    docs.unlink_spec(db, project_id=pid, slug="auth-flow", prd_id=prd.id, commit=False)
    db.rollback()
    assert _history(db, pid, "auth-flow")[-1].status == "draft"

    assert docs.release_prd_drafts(db, prd) == 1
    db.rollback()
    row = _history(db, pid, "auth-flow")[-1]
    assert row.status == "idea" and row.prd_id is None


@pytest.mark.parametrize("how", ["withdraw", "close"])
def test_closing_a_prd_commits_nothing_while_it_releases_its_drafts(db, pid, monkeypatch, how):
    """Close and withdraw release drafts with `commit=False`, and no commit happens
    inside the release: the close and the release land in the caller's one commit."""
    _idea(db, pid, "## Flow\nv1")
    prd = prd_svc.create_prd(db, title=f"Auth {how}", project_id=pid, body=BODY)
    if how == "close":
        # Close needs a baseline, so the draft is one linked during a rebaseline.
        approve(db, prd)
        prd_svc.request_rebaseline(db, prd, reason_type="learning",
                                   reason="the flow changed", requested_by=PERSON)
    docs.link_spec(db, project_id=pid, slug="auth-flow", prd_id=prd.id)
    commits, during = [], []
    real_commit, real_release = db.commit, docs.release_prd_drafts

    def commit():
        commits.append(1)
        real_commit()

    def release(db_, prd_, **kw):
        before = len(commits)
        n = real_release(db_, prd_, **kw)
        during.append((n, len(commits) - before, kw))
        return n

    monkeypatch.setattr(db, "commit", commit)
    monkeypatch.setattr(docs, "release_prd_drafts", release)
    if how == "withdraw":
        prd.filed_from_project_id = "other"
        prd_svc.withdraw_filed_prd(db, prd, closed_by=PERSON)
    else:
        dropped = [{"section": t, "disposition": "deferred", "reason": "not built"}
                   for t in prd_svc.dropped_intent(db, prd)]
        prd_svc.close_prd(db, prd, dispositions=dropped, closed_by=PERSON)
    assert during == [(1, 0, {"commit": False})]
    assert commits
    row = _history(db, pid, "auth-flow")[-1]
    assert prd.status == "closed" and row.status == "idea" and row.prd_id is None


def test_a_draft_of_a_prd_in_another_project_is_not_released(db, pid):
    """Two projects can share a stored PRD id; release reads its own project's drafts."""
    from app.models import Project

    other = Project(id="other-proj", name="Other", tag="OTH",
                    org_id=db.get(Project, pid).org_id)
    db.add(other)
    db.commit()
    prd = prd_svc.create_prd(db, title="Auth here", project_id=pid, body=BODY)
    _idea(db, pid, "## Flow\nv1")
    docs.link_spec(db, project_id=pid, slug="auth-flow", prd_id=prd.id)
    stray = Document(id=docs.new_id(), project_id=other.id, kind="system_spec",
                     title="Elsewhere", slug="auth-flow", screen="auth-flow", prd_id=prd.id,
                     version=1, spec_minor=1, status="draft", content_hash="x",
                     governing=False, created_by=PERSON)
    db.add(stray)
    db.commit()
    assert docs.release_prd_drafts(db, prd) == 1
    db.refresh(stray)
    assert stray.status == "draft" and stray.prd_id == prd.id


# ---- GRPH-3280: the Stack map is a generated spec with reserved slug stack ----


def test_put_document_refuses_the_reserved_stack_slug(db, pid):
    """Acceptance: put_document with the slug stack is refused."""
    with pytest.raises(errors.Validation, match="reserved"):
        docs.put_document(db, project_id=pid, kind="system_spec", body="## Map\nno",
                          title="Stack", slug="stack", prd_id=None, created_by=PERSON)
    with pytest.raises(errors.Validation, match="reserved"):
        docs.put_document(db, project_id=pid, kind="reference", body="notes",
                          title="Stack notes", slug="stack", prd_id=None, created_by=PERSON)
    stored = list(db.scalars(select(Document).where(
        Document.project_id == pid, Document.slug == "stack")))
    assert stored == []


def test_get_document_slug_stack_returns_the_markdown_form(db, pid):
    """Agents: get_document with the slug stack returns the Markdown form."""
    from app.services import stack as stack_svc

    got = docs.get_document(db, pid, slug="stack")
    expected = stack_svc.export_markdown(stack_svc.export_map(db, pid))
    assert got["slug"] == "stack" and got["generated"] is True
    assert got["body"] == expected
    assert got["chunks"][0]["text"] == expected
    assert expected.startswith("# Stack map")
    by_id = docs.get_document(db, pid, "stack")
    assert by_id["body"] == expected


def test_get_document_stack_says_unmapped_in_its_first_lines(db, pid):
    """Acceptance: an export of an unmapped project says so in its first lines."""
    body = docs.get_document(db, pid, slug="stack")["body"]
    first = "\n".join(body.splitlines()[:6]).lower()
    assert "unmapped" in first
    assert docs.get_document(db, pid, slug="stack")["freshness"] == "unmapped"


def test_get_document_stack_strips_a_secret_like_value(db, pid, monkeypatch):
    """Acceptance: a topology with a secret-like value exports without it."""
    from app.services import stack as stack_svc

    real = stack_svc.topology

    def leaky(session, project_id, **kw):
        body = real(session, project_id, **kw)
        if body.get("nodes"):
            body["nodes"][0].setdefault("facts", []).append({
                "key": "note",
                "value": "sk-live-abcdefghijklmnopqrstuvwxyz",
                "provenance": "model",
            })
        return body

    def leaky_label(session, project_id, **kw):
        body = leaky(session, project_id, **kw)
        if body.get("nodes"):
            # Markdown lists box labels, so an unscrubbed secret would show there.
            body["nodes"][0]["label"] = "sk-live-abcdefghijklmnopqrstuvwxyz"
        return body

    monkeypatch.setattr(stack_svc, "topology", leaky_label)
    got = docs.get_document(db, pid, slug="stack")
    assert "sk-live-abcdefghijklmnopqrstuvwxyz" not in got["body"]
    assert stack_svc._REDACTED in got["body"]


def test_mcp_get_document_slug_stack_and_put_refuses_it(client, auth, pid):
    key = client.post("/api/api-keys", json={"name": "stack-reader"},
                      headers=auth).json()["plaintext"]
    h = {"X-API-Key": key}

    refused = _mcp(client, h, "put_document", {
        "kind": "system_spec", "slug": "stack", "title": "Stack",
        "body": "## Map\nedited", "project_id": pid}).json()
    err = refused["result"]["structuredContent"]["error"]
    assert err["code"] == "validation" and "reserved" in err["message"]

    got = _mcp(client, h, "get_document", {"slug": "stack", "project_id": pid}, 2).json()
    assert got["result"].get("isError") is not True, got
    body = got["result"]["structuredContent"]
    assert body["slug"] == "stack"
    assert body["body"].startswith("# Stack map")
    first = "\n".join(body["body"].splitlines()[:6]).lower()
    assert "unmapped" in first


# ---- GRPH-3259: numbering — 0.1, next minor on change, no version on the same text ----


def test_a_new_spec_is_0_1_a_changed_save_is_0_2_and_the_same_text_stores_no_version(db, pid):
    """Acceptance: a new spec is version 0.1, a save with changed text is 0.2, and a
    save with the same text stores no version."""
    first = _idea(db, pid, "## Flow\nv1")
    assert first["version"] == 1 and first["spec_version"] == "0.1"
    changed = _idea(db, pid, "## Flow\nv2")
    assert changed["version"] == 2 and changed["spec_version"] == "0.2"
    assert changed["id"] != first["id"]
    same = _idea(db, pid, "## Flow\nv2")
    assert same["id"] == changed["id"] and same["version"] == 2
    assert same["spec_version"] == "0.2"
    assert len(_history(db, pid, "auth-flow")) == 2


def test_trailing_spaces_and_line_endings_are_not_a_change_but_reordered_text_is(db, pid):
    """The one identity rule: trailing spaces on a line and the line-ending style are
    ignored; the text is otherwise compared as written, so re-ordered nodes are a change
    even when the picture looks the same."""
    first = _idea(db, pid, "## Flow\nv1\nmore", raw=True)
    again = _idea(db, pid, "## Flow  \nv1\t\nmore\r\n", raw=True)
    assert again["id"] == first["id"] and again["version"] == 1
    assert len(_history(db, pid, "auth-flow")) == 1
    changed = _idea(db, pid, "## Flow\r\nmore\r\nv1\r\n", raw=True)
    assert changed["version"] == 2 and changed["spec_version"] == "0.2"
    assert docs.spec_text_hash("a \nb\r\n") == docs.spec_text_hash("a\nb\n")
    assert docs.spec_text_hash("a\nb") != docs.spec_text_hash("b\na")


def test_a_save_stores_the_identity_hash_so_a_later_normalized_save_is_the_same_version(db, pid):
    """The identity hash is stored with the row: a later save whose text differs only in
    trailing spaces matches it. Without the stored hash the raw digest would differ and
    the same text would take a new minor."""
    first = _idea(db, pid, "## Flow\nv1  \nmore", raw=True)
    row = _history(db, pid, "auth-flow")[-1]
    assert row.spec_text_hash == docs.spec_text_hash("## Flow\nv1  \nmore")
    assert row.spec_text_hash != row.content_hash
    again = _idea(db, pid, "## Flow\nv1\nmore", raw=True)
    assert again["id"] == first["id"] and len(_history(db, pid, "auth-flow")) == 1


def test_a_draft_save_with_the_same_text_modulo_spaces_and_line_endings_stores_no_version(db, pid):
    """The draft path numbers by the same rule, and the lock carries the identity hash."""
    prd = prd_svc.create_prd(db, title="Auth numbering", project_id=pid, body=BODY)
    first = _draft(db, pid, "## Flow\nv1", prd.id)
    assert first["spec_version"] == "0.1"
    same = _draft(db, pid, _lockable("## Flow  \nv1").replace("\n", "\r\n"), prd.id, raw=True)
    assert same["id"] == first["id"] and same["spec_version"] == "0.1"
    changed = _draft(db, pid, "## Flow\nv2", prd.id)
    assert changed["spec_version"] == "0.2" and changed["id"] != first["id"]
    assert len(_history(db, pid, "auth-flow")) == 2
    approve(db, prd)
    rows = _history(db, pid, "auth-flow")
    assert rows[-1].status == "approved" and (rows[-1].spec_major, rows[-1].spec_minor) == (1, 0)
    assert rows[-1].spec_text_hash == rows[-2].spec_text_hash != ""


def test_a_row_written_before_the_rule_never_invents_sameness(db, pid):
    """A legacy row holds no identity hash: its raw digest can still prove sameness for
    text already in normalized shape, but never claims it for text it cannot compare."""
    first = _idea(db, pid, "## Flow\nv1")
    legacy = _history(db, pid, "auth-flow")[-1]
    legacy.spec_text_hash = ""
    db.commit()
    assert _idea(db, pid, "## Flow\nv1")["id"] == first["id"]
    assert len(_history(db, pid, "auth-flow")) == 1

    spaced = _idea(db, pid, "## Flow\nv1  \nmore", slug="billing-flow", title="Billing")
    row = _history(db, pid, "billing-flow")[-1]
    row.spec_text_hash = ""
    db.commit()
    again = _idea(db, pid, "## Flow\nv1\nmore", slug="billing-flow", title="Billing")
    assert again["id"] != spaced["id"] and again["spec_version"] == "0.2"


def test_an_idea_save_with_the_same_text_and_a_new_title_keeps_the_version(db, pid):
    """A rename is not a text change: same id, version and row count, and the new
    title is returned on the current unlocked version."""
    first = _idea(db, pid, "## Flow\nv1", title="T")
    renamed = _idea(db, pid, "## Flow\nv1", title="Renamed")
    assert renamed["id"] == first["id"]
    assert renamed["version"] == first["version"] == 1
    assert renamed["spec_version"] == "0.1"
    assert renamed["title"] == "Renamed"
    rows = _history(db, pid, "auth-flow")
    assert len(rows) == 1 and rows[-1].title == "Renamed"


def test_a_draft_save_with_the_same_text_and_a_new_title_keeps_the_version(db, pid):
    """The draft path numbers by the same rule: a rename keeps the id, the version
    and the row count, and the new title is returned."""
    prd = prd_svc.create_prd(db, title="Auth rename", project_id=pid, body=BODY)
    first = _draft(db, pid, "## Flow\nv1", prd.id, title="T")
    renamed = _draft(db, pid, "## Flow\nv1", prd.id, title="Renamed")
    assert renamed["id"] == first["id"]
    assert renamed["version"] == first["version"]
    assert renamed["spec_version"] == "0.1"
    assert renamed["title"] == "Renamed"
    rows = _history(db, pid, "auth-flow")
    assert len(rows) == 1 and rows[-1].title == "Renamed"


def test_a_locked_version_does_not_take_a_rename(db, pid):
    """A locked version does not change: a same-text save with a new title returns the lock
    unchanged — no rename, no new version — and the stored title stays (GRPH-3270)."""
    first = _idea(db, pid, "## Flow\nv1", title="T")
    prd = prd_svc.create_prd(db, title="Auth lock rename", project_id=pid, body=BODY)
    docs.link_spec(db, project_id=pid, slug="auth-flow", prd_id=prd.id)
    approve(db, prd)
    locked = _history(db, pid, "auth-flow")[-1]
    assert locked.status == "approved" and locked.title == "T"
    same = _idea(db, pid, "## Flow\nv1", title="Renamed")
    assert same["id"] == locked.id and same["title"] == "T"
    with pytest.raises(errors.Validation, match="already approved|locked"):
        _draft(db, pid, "## Flow\nv1", prd.id, title="Renamed")
    db.refresh(locked)
    assert locked.title == "T" and locked.status == "approved"
    rows = _history(db, pid, "auth-flow")
    assert len(rows) == 2 and rows[0].id == first["id"] and rows[0].title == "T"


# ---- GRPH-3261: the rest of the lifecycle — base-named saves, concurrent drafts, ----
# ---- the stale-base hold, no change no version, and the reliance record.         ----


def _locked_at_1_0(db, pid, body="## Flow\nv1"):
    """An idea linked and approved: the spec's first locked version, 1.0."""
    _idea(db, pid, body)
    prd = prd_svc.create_prd(db, title="First approval", project_id=pid, body=BODY)
    docs.link_spec(db, project_id=pid, slug="auth-flow", prd_id=prd.id)
    approve(db, prd)
    newest = _history(db, pid, "auth-flow")[-1]
    assert newest.status == docs.LOCKED and (newest.spec_major, newest.spec_minor) == (1, 0)
    return prd, newest


def _save_draft(db, pid, prd, body, *, base="", slug="auth-flow", title="Auth flow"):
    return docs.put_document(db, project_id=pid, kind="system_spec", body=_lockable(body),
                             title=title, slug=slug, prd_id=prd.id, created_by=PERSON,
                             base=base)


def test_two_saves_based_on_0_2_the_first_stores_0_3_the_second_is_refused_naming_it(db, pid):
    """Acceptance: two saves based on 0.2 — the first stores 0.3, the second is refused
    with an error naming 0.3, whose text is unchanged. A sabotage that drops the base
    check fails it."""
    _idea(db, pid, "## Flow\nv1")
    base = _idea(db, pid, "## Flow\nv2")
    assert base["spec_version"] == "0.2"
    first = _idea(db, pid, "## Flow\nv3", base="0.2")
    assert first["spec_version"] == "0.3"
    with pytest.raises(errors.Validation, match="0.3"):
        _idea(db, pid, "## Flow\nthe stale editor", base="0.2")
    rows = _history(db, pid, "auth-flow")
    assert len(rows) == 3 and rows[-1].id == first["id"]
    assert rows[-1].content_hash == first["content_hash"]
    assert "v3" in docs.get_document(db, pid, first["id"])["chunks"][0]["text"]


def test_two_draft_saves_based_on_0_2_the_second_is_refused_naming_0_3(db, pid):
    """The draft path names its base the same way, and the refusal overwrites nothing."""
    prd = prd_svc.create_prd(db, title="Auth base", project_id=pid, body=BODY)
    _save_draft(db, pid, prd, "## Flow\nv1")
    _save_draft(db, pid, prd, "## Flow\nv2")
    first = _save_draft(db, pid, prd, "## Flow\nv3", base="0.2")
    assert first["spec_version"] == "0.3"
    with pytest.raises(errors.Validation, match="0.3"):
        _save_draft(db, pid, prd, "## Flow\nthe stale editor", base="0.2")
    rows = _history(db, pid, "auth-flow")
    assert len(rows) == 3 and rows[-1].content_hash == first["content_hash"]


def test_citing_an_idea_does_not_lock_it_and_specs_does_not_list_it_as_relied_on(
        client, auth, db, pid):
    """Acceptance: a PRD that cites an idea without linking it is approved without
    locking the idea, and `specs` does not list it as relied on. A sabotage that locks
    every cited spec fails it."""
    idea = _idea(db, pid, "## Flow\ncite me")
    prd = prd_svc.create_prd(db, title="Cites only", project_id=pid,
                             body=f"{BODY}\n## Context\nSee @doc:{idea['id']}.\n")
    approve(db, prd)
    assert prd_svc.get_prd(db, prd.id).status == "approved"
    rows = _history(db, pid, "auth-flow")
    assert len(rows) == 1
    assert rows[0].status == docs.IDEA and rows[0].prd_id is None
    assert rows[0].governing is False and rows[0].content_hash == idea["content_hash"]
    assert specs_svc.prd_facts(db, pid, prd.id)["specs"] == []
    rest = client.get(f"/api/specs/prds/{prd.id}", params={"project_id": pid}, headers=auth)
    assert rest.status_code == 200, rest.text
    assert rest.json()["specs"] == []


def test_a_write_to_a_locked_version_is_refused_and_its_content_hash_is_unchanged(db, pid):
    """Acceptance: a write that would edit a locked version is refused, and its content
    hash is unchanged. A changed idea save above a PRD-approved lock is a correction —
    a new 1.1 row — never a write to the lock (GRPH-3270). Drafting FROM the locked
    version is a new row, never a write to it."""
    prd, locked = _locked_at_1_0(db, pid)
    before = (locked.content_hash, locked.spec_text_hash, locked.title)
    fix = _idea(db, pid, "## Flow\nedit the locked text")
    assert fix["status"] == docs.IDEA and fix["spec_version"] == "1.1"
    assert fix["id"] != locked.id and fix["prd_id"] is None
    with pytest.raises(errors.Validation, match="already approved|locked"):
        _save_draft(db, pid, prd, "## Flow\nedit the locked text")
    later = prd_svc.create_prd(db, title="Later change", project_id=pid, body=BODY)
    draft = _save_draft(db, pid, later, "## Flow\na new draft", base="1.0")
    assert draft["spec_version"] == "1.2" and draft["status"] == docs.DRAFT
    db.refresh(locked)
    assert (locked.content_hash, locked.spec_text_hash, locked.title) == before
    assert locked.status == docs.LOCKED
    assert "v1" in docs.get_document(db, pid, locked.id)["chunks"][0]["text"]


def test_two_prds_drafting_from_1_0_first_takes_2_0_second_holds_then_rebases_to_3_0(db, pid):
    """Acceptance: two PRDs with drafts based on 1.0 — the first approved produces 2.0,
    the second is refused approval with an error naming 1.0 and 2.0, and a new draft
    based on 2.0 is then approved as 3.0. Each step is asserted."""
    _locked_at_1_0(db, pid)
    second = prd_svc.create_prd(db, title="Second change", project_id=pid, body=BODY)
    third = prd_svc.create_prd(db, title="Third change", project_id=pid, body=BODY)
    a = _save_draft(db, pid, second, "## Flow\nsecond change", base="1.0")
    b = _save_draft(db, pid, third, "## Flow\nthird change", base="1.0")
    assert a["spec_version"] == "1.1" and a["prd_id"] == second.id
    assert b["spec_version"] == "1.2" and b["prd_id"] == third.id
    assert a["spec_base"] == b["spec_base"] == "1.0"

    approve(db, second)
    assert prd_svc.get_prd(db, second.id).status == "approved"
    newest = _history(db, pid, "auth-flow")[-1]
    assert newest.status == docs.LOCKED and (newest.spec_major, newest.spec_minor) == (2, 0)
    assert newest.prd_id == second.id

    with pytest.raises(errors.Validation, match="1.0") as caught:
        docs.lock_prd_drafts(db, third, commit=False)
    assert "2.0" in str(caught.value)
    db.rollback()
    approve(db, third)
    assert prd_svc.get_prd(db, third.id).status != "approved"
    held = prd_svc.completion(db, third.id, project_id=pid)
    assert held["complete"] is False
    question = next(q for q in held["outstanding_questions"] if "auth-flow" in q)
    assert "1.0" in question and "2.0" in question

    fresh = _save_draft(db, pid, third, "## Flow\nthird change on 2.0", base="2.0")
    assert fresh["spec_version"] == "2.1" and fresh["spec_base"] == "2.0"
    approve(db, third)
    assert prd_svc.get_prd(db, third.id).status == "approved"
    newest = _history(db, pid, "auth-flow")[-1]
    assert newest.status == docs.LOCKED and (newest.spec_major, newest.spec_minor) == (3, 0)
    assert specs_svc.prd_facts(db, pid, second.id)["specs"] == [
        {"project": pid, "slug": "auth-flow", "relation": "changes", "base": "1.0",
         "version": "2.0", "live_version": "3.0", "behind": 1, "live": False, "version_state": "approved"}]
    assert specs_svc.prd_facts(db, pid, third.id)["specs"] == [
        {"project": pid, "slug": "auth-flow", "relation": "changes", "base": "2.0",
         "version": "3.0", "live_version": "3.0", "behind": 0, "live": False, "version_state": "approved"}]


def test_a_prd_opens_a_draft_from_an_approved_spec_and_a_rebaseline_does_the_same(db, pid):
    """Next change: 1.0 becomes 1.1, 1.2, then 2.0 on approval; a rebaseline of the same
    PRD opens from 2.0 and locks 3.0."""
    _locked_at_1_0(db, pid)
    prd = prd_svc.create_prd(db, title="Next change", project_id=pid, body=BODY)
    d1 = _save_draft(db, pid, prd, "## Flow\nchange one", base="1.0")
    assert d1["spec_version"] == "1.1" and d1["spec_base"] == "1.0"
    d2 = _save_draft(db, pid, prd, "## Flow\nchange two", base="1.1")
    assert d2["spec_version"] == "1.2"
    approve(db, prd)
    newest = _history(db, pid, "auth-flow")[-1]
    assert (newest.spec_major, newest.spec_minor) == (2, 0)

    prd_svc.request_rebaseline(db, prd, reason_type="learning",
                               reason="the flow changed again", requested_by=PERSON)
    again = docs.link_spec(db, project_id=pid, slug="auth-flow", prd_id=prd.id)
    assert again["status"] == docs.DRAFT and again["spec_version"] == "2.1"
    assert again["spec_base"] == "2.0"
    changed = _save_draft(db, pid, prd, "## Flow\nchange three", base="2.1")
    assert changed["spec_version"] == "2.2"
    approve(db, prd)
    newest = _history(db, pid, "auth-flow")[-1]
    assert (newest.spec_major, newest.spec_minor) == (3, 0)


def test_approval_of_a_draft_identical_to_its_base_makes_no_version_and_records_reliance(db, pid):
    """Acceptance: a PRD approved with a draft identical to its base makes no version
    and is recorded as relying on the base. The changed case records what it produced."""
    first, locked = _locked_at_1_0(db, pid)
    assert specs_svc.prd_facts(db, pid, first.id)["specs"] == [
        {"project": pid, "slug": "auth-flow", "relation": "changes", "base": None,
         "version": "1.0", "live_version": "1.0", "behind": 0, "live": False, "version_state": "approved"}]
    second = prd_svc.create_prd(db, title="No change", project_id=pid, body=BODY)
    same = _save_draft(db, pid, second, "## Flow\nv1", base="1.0")
    assert same["spec_version"] == "1.1" and same["status"] == docs.DRAFT
    assert _history(db, pid, "auth-flow")[-1].spec_text_hash == locked.spec_text_hash
    count = len(_history(db, pid, "auth-flow"))
    approve(db, second)
    rows = _history(db, pid, "auth-flow")
    assert len(rows) == count  # no new major version
    assert [r for r in rows if r.status == docs.LOCKED] == [locked]
    assert specs_svc.prd_facts(db, pid, second.id)["specs"] == [
        {"project": pid, "slug": "auth-flow", "relation": "relies", "base": None,
         "version": "1.0", "live_version": "1.0", "behind": 0, "live": False, "version_state": "approved"}]


def test_withdrawing_one_prd_keeps_the_other_draft_and_never_reuses_its_number(db, pid):
    """Concurrent drafts belong to their own PRDs: a withdraw releases only its own,
    and the number it held is not given to a later save."""
    _locked_at_1_0(db, pid)
    second = prd_svc.create_prd(db, title="Second change", project_id=pid, body=BODY)
    third = prd_svc.create_prd(db, title="Third change", project_id=pid, body=BODY)
    a = _save_draft(db, pid, second, "## Flow\nsecond", base="1.0")
    b = _save_draft(db, pid, third, "## Flow\nthird", base="1.0")
    assert (a["spec_version"], b["spec_version"]) == ("1.1", "1.2")
    third.filed_from_project_id = "other"
    prd_svc.withdraw_filed_prd(db, third, closed_by=PERSON)
    rows = {r.id: r for r in _history(db, pid, "auth-flow")}
    assert rows[b["id"]].status == docs.IDEA and rows[b["id"]].prd_id is None
    assert rows[a["id"]].status == docs.DRAFT and rows[a["id"]].prd_id == second.id
    fourth = prd_svc.create_prd(db, title="Fourth change", project_id=pid, body=BODY)
    c = _save_draft(db, pid, fourth, "## Flow\nfourth", base="1.0")
    assert c["spec_version"] == "1.3"

    # The PRD that stayed is approved and locks ITS text, with the withdrawn PRD's idea
    # and the fourth PRD's draft both above its own.
    assert docs.unlockable_drafts(db, second) == []
    approve(db, second)
    assert prd_svc.get_prd(db, second.id).status == "approved"
    newest = _history(db, pid, "auth-flow")[-1]
    assert newest.status == docs.LOCKED and (newest.spec_major, newest.spec_minor) == (2, 0)
    assert newest.prd_id == second.id and newest.content_hash == a["content_hash"]
    assert "second" in docs.get_document(db, pid, newest.id)["chunks"][0]["text"]


def test_mcp_put_document_passes_the_base_and_refuses_a_stale_save(client, auth, db, pid):
    """The agent surface names its base: the MCP handler must pass it through, or the
    refusal never reaches the caller (sabotage the call, not only the callee)."""
    _idea(db, pid, "## Flow\nv1")
    _idea(db, pid, "## Flow\nv2")
    key = client.post("/api/api-keys", json={"name": "spec-base"}, headers=auth).json()["plaintext"]
    h = {"X-API-Key": key}

    def call(body, base, i):
        return client.post("/api/mcp", json={"jsonrpc": "2.0", "id": i, "method": "tools/call",
                           "params": {"name": "put_document", "arguments": {
                               "project_id": pid, "kind": "system_spec", "slug": "auth-flow",
                               "title": "Auth flow", "body": body, "base": base}}},
                           headers=h).json()

    first = call("## Flow\nv3", "0.2", 1)
    assert "error" not in first, first
    assert first["result"]["structuredContent"]["spec_version"] == "0.3"
    stale = call("## Flow\nstale editor", "0.2", 2)
    assert "error" in stale or stale["result"].get("isError"), stale
    assert "0.3" in str(stale)
    rows = _history(db, pid, "auth-flow")
    assert len(rows) == 3 and rows[-1].spec_minor == 3


def test_rest_idea_save_names_its_base_and_a_stale_one_is_refused(client, auth, db, pid):
    """The person's surface names its base too: PUT /api/specs/ideas carries it."""
    for body in ("## Flow\nv1", "## Flow\nv2"):
        res = client.put("/api/specs/ideas", headers=auth, json={
            "project_id": pid, "slug": "auth-flow", "title": "Auth flow", "body": body})
        assert res.status_code == 200, res.text
    first = client.put("/api/specs/ideas", headers=auth, json={
        "project_id": pid, "slug": "auth-flow", "title": "Auth flow",
        "body": "## Flow\nv3", "base": "0.2"})
    assert first.status_code == 200, first.text
    assert first.json()["spec_version"] == "0.3"
    stale = client.put("/api/specs/ideas", headers=auth, json={
        "project_id": pid, "slug": "auth-flow", "title": "Auth flow",
        "body": "## Flow\nstale editor", "base": "0.2"})
    assert stale.status_code == 422, stale.text
    assert "0.3" in stale.json()["detail"]
    rows = _history(db, pid, "auth-flow")
    assert len(rows) == 3 and rows[-1].content_hash == first.json()["content_hash"]


def test_reference_view_carries_the_spec_lifecycle_state_and_number(db, pid):
    """The reader's read tells idea from draft from locked, and carries the spec number
    on the row and its history — the payload SpecReaderView draws."""
    idea = _idea(db, pid, "## Flow\nv1")
    view = specs_svc.reference_view(db, pid, idea["id"])
    assert view["status"] == docs.IDEA and view["spec_version"] == "0.1"
    prd, locked = _locked_at_1_0(db, pid)
    view = specs_svc.reference_view(db, pid, locked.id)
    assert view["status"] == docs.LOCKED and view["spec_version"] == "1.0"
    assert view["prd_id"] == prd.id
    assert [(h["spec_version"], h["status"]) for h in view["history"]] == [
        ("0.1", docs.DRAFT), ("1.0", docs.LOCKED)]
    later = prd_svc.create_prd(db, title="Later", project_id=pid, body=BODY)
    draft = _save_draft(db, pid, later, "## Flow\nnext", base="1.0")
    view = specs_svc.reference_view(db, pid, draft["id"])
    assert view["status"] == docs.DRAFT and view["spec_version"] == "1.1"
    assert view["prd_id"] == later.id
    assert view["version_state"] == "draft"
    locked_view = specs_svc.reference_view(db, pid, locked.id)
    assert locked_view["version_state"] in ("approved", "live")
    assert all("version_state" in h for h in locked_view["history"])


def test_reapproval_after_rebaseline_without_relinking_leaves_the_locked_spec_alone(db, pid):
    """A rebaseline that does not touch the spec re-approves. Leftover drafts from the
    lock that produced 1.0 are history, not a stale base against that same 1.0."""
    prd, locked = _locked_at_1_0(db, pid)
    before = [(r.id, r.status, r.spec_major, r.spec_minor, r.content_hash, r.prd_id)
              for r in _history(db, pid, "auth-flow")]
    assert before[0][1] == docs.DRAFT
    prd_svc.request_rebaseline(db, prd, reason_type="learning",
                               reason="x", requested_by=PERSON)
    approve(db, prd)
    assert prd_svc.get_prd(db, prd.id).status == "approved"
    after = [(r.id, r.status, r.spec_major, r.spec_minor, r.content_hash, r.prd_id)
             for r in _history(db, pid, "auth-flow")]
    assert after == before
    db.refresh(locked)
    assert locked.status == docs.LOCKED and (locked.spec_major, locked.spec_minor) == (1, 0)


def test_reapproval_after_locking_2_0_does_not_hold_the_draft_that_produced_it(db, pid):
    """A PRD that went 1.0 -> 2.0 re-approves without relinking: its leftover 1.1 is
    history against its own 2.0, not a stale draft of 1.0."""
    _locked_at_1_0(db, pid)
    prd = prd_svc.create_prd(db, title="Next change", project_id=pid, body=BODY)
    draft = _save_draft(db, pid, prd, "## Flow\nchange one", base="1.0")
    assert draft["spec_version"] == "1.1"
    approve(db, prd)
    newest = _history(db, pid, "auth-flow")[-1]
    assert newest.status == docs.LOCKED and (newest.spec_major, newest.spec_minor) == (2, 0)
    before = [(r.id, r.status, r.spec_major, r.spec_minor) for r in _history(db, pid, "auth-flow")]
    prd_svc.request_rebaseline(db, prd, reason_type="learning",
                               reason="x", requested_by=PERSON)
    approve(db, prd)
    assert prd_svc.get_prd(db, prd.id).status == "approved"
    after = [(r.id, r.status, r.spec_major, r.spec_minor) for r in _history(db, pid, "auth-flow")]
    assert after == before


def test_closing_after_lock_does_not_turn_prelock_drafts_into_ideas(db, pid):
    """Close releases live drafts only. Pre-lock leftover DRAFT rows stay DRAFT, so
    locked history is not rewritten into ideas."""
    prd, locked = _locked_at_1_0(db, pid)
    before = [(r.id, r.status, r.prd_id, r.spec_major, r.spec_minor)
              for r in _history(db, pid, "auth-flow")]
    dropped = [{"section": t, "disposition": "deferred", "reason": "not built"}
               for t in prd_svc.dropped_intent(db, prd)]
    prd_svc.close_prd(db, prd, dispositions=dropped, closed_by=PERSON)
    assert prd.status == "closed"
    after = [(r.id, r.status, r.prd_id, r.spec_major, r.spec_minor)
             for r in _history(db, pid, "auth-flow")]
    assert after == before
    db.refresh(locked)
    assert locked.status == docs.LOCKED
    leftover = _history(db, pid, "auth-flow")[0]
    assert leftover.status == docs.DRAFT and leftover.prd_id == prd.id


# -- two PRDs on one spec: no write for one PRD changes another's rows (GRPH-3261) --------


def _snap(db, pid, slug="auth-flow"):
    return [(spec_label, r.status, r.prd_id, r.spec_base, r.content_hash)
            for r in _history(db, pid, slug) for spec_label in [docs.spec_label(r)]]


def _a_drafts_b_withdrawn(db, pid):
    """1.0 locked; A holds 1.1 "AAA" and B held 1.2 "BBB" until it was withdrawn, so 1.2
    is an idea and the newest row."""
    first, _ = _locked_at_1_0(db, pid)
    a = prd_svc.create_prd(db, title="Change A", project_id=pid, body=BODY)
    b = prd_svc.create_prd(db, title="Change B", project_id=pid, body=BODY)
    da = _save_draft(db, pid, a, "## Flow\nAAA", base="1.0")
    dbb = _save_draft(db, pid, b, "## Flow\nBBB", base="1.0")
    assert (da["spec_version"], dbb["spec_version"]) == ("1.1", "1.2")
    b.filed_from_project_id = "other"
    prd_svc.withdraw_filed_prd(db, b, closed_by=PERSON)
    newest = _history(db, pid, "auth-flow")[-1]
    assert newest.id == dbb["id"] and newest.status == docs.IDEA and newest.prd_id is None
    return first, a, da, dbb


@pytest.mark.parametrize("how", ["link", "save"])
def test_linking_a_third_prd_takes_only_the_idea_and_the_other_prd_locks_its_own_text(
        db, pid, how):
    """Bounce (1): linking a third PRD took every unlocked row, the first PRD's history
    and A's draft included, and A was then approved without its spec."""
    first, a, da, dbb = _a_drafts_b_withdrawn(db, pid)
    before = _snap(db, pid)
    c = prd_svc.create_prd(db, title="Change C", project_id=pid, body=BODY)
    if how == "link":
        got = docs.link_spec(db, project_id=pid, slug="auth-flow", prd_id=c.id)
    else:
        got = _save_draft(db, pid, c, "## Flow\nBBB")
    assert got["id"] == dbb["id"] and got["prd_id"] == c.id and got["status"] == docs.DRAFT
    assert got["spec_version"] == "1.2" and got["spec_base"] == "1.0"
    after = _snap(db, pid)
    # Only the idea row changed hands: 0.1 (the first PRD's history), 1.0 and A's 1.1
    # are exactly as they were.
    assert after[:3] == before[:3]
    assert after[0][1:3] == (docs.DRAFT, first.id) and after[2][1:3] == (docs.DRAFT, a.id)
    assert after[3] == ("1.2", docs.DRAFT, c.id, "1.0", dbb["content_hash"])

    approve(db, a)
    assert prd_svc.get_prd(db, a.id).status == "approved"
    newest = _history(db, pid, "auth-flow")[-1]
    assert newest.status == docs.LOCKED and (newest.spec_major, newest.spec_minor) == (2, 0)
    assert newest.prd_id == a.id and newest.content_hash == da["content_hash"]
    assert specs_svc.prd_facts(db, pid, a.id)["specs"] == [
        {"project": pid, "slug": "auth-flow", "relation": "changes", "base": "1.0",
         "version": "2.0", "live_version": "2.0", "behind": 0, "live": False, "version_state": "approved"}]
    # C's adopted draft is still based on 1.0, so it holds C naming both versions.
    held = docs.unlockable_drafts(db, c)
    assert len(held) == 1 and "1.0" in held[0] and "2.0" in held[0]


def test_an_idea_left_by_a_withdrawn_prd_does_not_hold_the_other_prd(db, pid):
    """Bounce (2): A was held on "newest version 1.2 is idea, owned by no PRD", and
    following the advice made A adopt B's text and lock it as 2.0."""
    first, a, da, dbb = _a_drafts_b_withdrawn(db, pid)
    assert docs.unlockable_drafts(db, a) == []
    assert docs.unlockable_drafts_hold(db, a) == ""
    # Linking A again keeps A's own draft: the idea on top is not taken in its place.
    again = docs.link_spec(db, project_id=pid, slug="auth-flow", prd_id=a.id)
    assert again["id"] == da["id"]
    assert _history(db, pid, "auth-flow")[-1].status == docs.IDEA

    approve(db, a)
    assert prd_svc.completion(db, a.id, project_id=pid)["complete"] is True
    assert prd_svc.get_prd(db, a.id).status == "approved"
    rows = _history(db, pid, "auth-flow")
    newest = rows[-1]
    assert newest.status == docs.LOCKED and (newest.spec_major, newest.spec_minor) == (2, 0)
    assert newest.content_hash == da["content_hash"]
    assert "AAA" in docs.get_document(db, pid, newest.id)["chunks"][0]["text"]
    left = next(r for r in rows if r.id == dbb["id"])
    assert left.status == docs.IDEA and left.prd_id is None  # B's idea is not rewritten


def test_unlinking_names_a_prd_and_releases_only_that_prd_s_drafts(db, pid):
    """Bounce (3): one unlink turned both PRDs' drafts into ideas."""
    _locked_at_1_0(db, pid)
    a = prd_svc.create_prd(db, title="Change A", project_id=pid, body=BODY)
    b = prd_svc.create_prd(db, title="Change B", project_id=pid, body=BODY)
    da = _save_draft(db, pid, a, "## Flow\nAAA", base="1.0")
    dbb = _save_draft(db, pid, b, "## Flow\nBBB", base="1.0")
    before = _snap(db, pid)
    with pytest.raises(errors.Validation, match="names a PRD"):
        docs.unlink_spec(db, project_id=pid, slug="auth-flow", prd_id="")
    assert _snap(db, pid) == before

    back = docs.unlink_spec(db, project_id=pid, slug="auth-flow", prd_id=a.id)
    assert back["id"] == da["id"] and back["status"] == docs.IDEA and back["prd_id"] is None
    after = _snap(db, pid)
    assert after[2] == ("1.1", docs.IDEA, None, "", da["content_hash"])
    assert after[:2] == before[:2] and after[3] == before[3]
    assert after[3][1:3] == (docs.DRAFT, b.id)
    # A holds nothing now; a second unlink says so, and the first PRD's settled 0.1
    # is history that no unlink of that PRD turns into an idea.
    with pytest.raises(errors.Validation, match="no draft"):
        docs.unlink_spec(db, project_id=pid, slug="auth-flow", prd_id=a.id)
    first = _history(db, pid, "auth-flow")[0]
    with pytest.raises(errors.Validation, match="no draft"):
        docs.unlink_spec(db, project_id=pid, slug="auth-flow", prd_id=first.prd_id)
    assert _snap(db, pid) == after
    assert docs.unlockable_drafts(db, b) == []


def test_an_idea_saved_after_a_withdrawn_draft_takes_the_next_minor_of_its_major(db, pid):
    """Bounce (4): an idea saved after a withdrawn 2.1 was numbered 0.7. It is 2.2."""
    _locked_at_1_0(db, pid)
    a = prd_svc.create_prd(db, title="Change A", project_id=pid, body=BODY)
    _save_draft(db, pid, a, "## Flow\nAAA", base="1.0")
    approve(db, a)
    d = prd_svc.create_prd(db, title="Change D", project_id=pid, body=BODY)
    dd = _save_draft(db, pid, d, "## Flow\nDDD", base="2.0")
    assert dd["spec_version"] == "2.1"
    d.filed_from_project_id = "other"
    prd_svc.withdraw_filed_prd(db, d, closed_by=PERSON)
    count = len(_history(db, pid, "auth-flow"))

    idea = _idea(db, pid, _lockable("## Flow\nDDD edited as an idea"), base="2.1")
    assert idea["status"] == docs.IDEA and idea["prd_id"] is None
    assert idea["spec_version"] == "2.2" and idea["version"] == count + 1
    again = _idea(db, pid, _lockable("## Flow\nDDD edited twice"))
    assert again["spec_version"] == "2.3"
    labels = [docs.spec_label(r) for r in _history(db, pid, "auth-flow")]
    assert len(set(labels)) == len(labels)  # no number is used twice
    # Linked to a PRD, the idea is a draft of the newest approved version.
    e = prd_svc.create_prd(db, title="Change E", project_id=pid, body=BODY)
    linked = docs.link_spec(db, project_id=pid, slug="auth-flow", prd_id=e.id)
    assert linked["id"] == again["id"] and linked["spec_base"] == "2.0"
    approve(db, e)
    newest = _history(db, pid, "auth-flow")[-1]
    assert (newest.spec_major, newest.spec_minor) == (3, 0)
    assert newest.content_hash == again["content_hash"]


def test_a_no_change_approval_settles_its_draft_so_a_later_rebaseline_reapproves(db, pid):
    """A PRD approved with "no change" relies on 1.0 and its draft is history. When
    another PRD then produces 2.0, a rebaseline of the first that leaves the spec alone
    re-approves: it was held on "draft 1.1 is based on 1.0"."""
    _locked_at_1_0(db, pid)
    same = prd_svc.create_prd(db, title="No change", project_id=pid, body=BODY)
    draft = _save_draft(db, pid, same, "## Flow\nv1", base="1.0")
    approve(db, same)
    assert prd_svc.get_prd(db, same.id).status == "approved"
    relies = [{"project": pid, "slug": "auth-flow", "relation": "relies", "base": None,
                "version": "1.0", "live_version": "1.0", "behind": 0, "live": False, "version_state": "approved"}]
    assert specs_svc.prd_facts(db, pid, same.id)["specs"] == relies

    other = prd_svc.create_prd(db, title="Change", project_id=pid, body=BODY)
    _save_draft(db, pid, other, "## Flow\nv2", base="1.0")
    approve(db, other)
    assert docs.spec_label(_history(db, pid, "auth-flow")[-1]) == "2.0"

    before = _snap(db, pid)
    prd_svc.request_rebaseline(db, same, reason_type="learning", reason="x",
                               requested_by=PERSON)
    assert docs.unlockable_drafts(db, same) == []
    approve(db, same)
    assert prd_svc.get_prd(db, same.id).status == "approved"
    assert _snap(db, pid) == before  # nothing locked, nothing rewritten
    # The pinned reliance stays 1.0; only live_version and behind move (GRPH-3263).
    assert specs_svc.prd_facts(db, pid, same.id)["specs"] == [
        {**relies[0], "live_version": "2.0", "behind": 1}]
    kept = next(r for r in _history(db, pid, "auth-flow") if r.id == draft["id"])
    assert kept.status == docs.DRAFT and kept.prd_id == same.id

    # Closing it leaves the settled draft as history too, and a new draft after another
    # rebaseline is live: it opens from 2.0 and locks 3.0.
    prd_svc.request_rebaseline(db, same, reason_type="learning", reason="y",
                               requested_by=PERSON)
    fresh = _save_draft(db, pid, same, "## Flow\nv3", base="2.0")
    assert fresh["spec_version"] == "2.1" and fresh["spec_base"] == "2.0"
    approve(db, same)
    newest = _history(db, pid, "auth-flow")[-1]
    assert (newest.spec_major, newest.spec_minor) == (3, 0)
    assert specs_svc.prd_facts(db, pid, same.id)["specs"] == [
        {"project": pid, "slug": "auth-flow", "relation": "changes", "base": "2.0",
         "version": "3.0", "live_version": "3.0", "behind": 0, "live": False, "version_state": "approved"}]


def test_a_stale_save_is_refused_when_another_prd_s_draft_is_the_newest_row(db, pid):
    """Two editors of one PRD's draft, with another PRD's draft above it: the second
    save names its base 1.0 and is refused naming 1.1, not opened as a second line."""
    _locked_at_1_0(db, pid)
    a = prd_svc.create_prd(db, title="Change A", project_id=pid, body=BODY)
    b = prd_svc.create_prd(db, title="Change B", project_id=pid, body=BODY)
    da = _save_draft(db, pid, a, "## Flow\nAAA", base="1.0")
    _save_draft(db, pid, b, "## Flow\nBBB", base="1.0")
    before = _snap(db, pid)
    with pytest.raises(errors.Validation, match="1.1"):
        _save_draft(db, pid, a, "## Flow\nthe stale editor", base="1.0")
    db.rollback()
    assert _snap(db, pid) == before
    nxt = _save_draft(db, pid, a, "## Flow\nAAA two", base="1.1")
    assert nxt["spec_version"] == "1.3" and nxt["spec_base"] == "1.0"
    assert nxt["prd_id"] == a.id and da["id"] != nxt["id"]


def test_an_idea_under_another_prd_s_newer_draft_is_still_edited_and_linked_as_the_idea(db, pid):
    """A withdrawn PRD's idea stays the spec's idea after the other PRD saves above it:
    an idea save continues it (and is never told to unlink the other PRD's draft), and a
    third PRD links it — or names 1.0 as its base and drafts from the approved text."""
    first, a, da, dbb = _a_drafts_b_withdrawn(db, pid)
    a2 = _save_draft(db, pid, a, "## Flow\nAAA two", base="1.1")
    assert a2["spec_version"] == "1.3" and _history(db, pid, "auth-flow")[-1].id == a2["id"]

    with pytest.raises(errors.Validation, match="1.2"):
        _idea(db, pid, "## Flow\nBBB stale", base="1.1")
    idea = _idea(db, pid, "## Flow\nBBB as an idea", base="1.2")
    assert idea["status"] == docs.IDEA and idea["spec_version"] == "1.4"
    a_rows = [r for r in _history(db, pid, "auth-flow") if r.prd_id == a.id]
    assert [(docs.spec_label(r), r.status) for r in a_rows] == [
        ("1.1", docs.DRAFT), ("1.3", docs.DRAFT)]

    a3 = _save_draft(db, pid, a, "## Flow\nAAA three", base="1.3")
    assert a3["spec_version"] == "1.5"
    c = prd_svc.create_prd(db, title="Change C", project_id=pid, body=BODY)
    fresh = prd_svc.create_prd(db, title="Change F", project_id=pid, body=BODY)
    from_base = _save_draft(db, pid, fresh, "## Flow\nFFF", base="1.0")
    assert from_base["spec_version"] == "1.6" and from_base["spec_base"] == "1.0"
    assert {r.status for r in _history(db, pid, "auth-flow")
            if r.id in (dbb["id"], idea["id"])} == {docs.IDEA}
    linked = docs.link_spec(db, project_id=pid, slug="auth-flow", prd_id=c.id)
    assert linked["id"] == idea["id"] and linked["prd_id"] == c.id
    assert linked["spec_base"] == "1.0"
    owners = {docs.spec_label(r): r.prd_id for r in _history(db, pid, "auth-flow")}
    assert owners == {"0.1": first.id, "1.0": first.id, "1.1": a.id, "1.2": c.id,
                      "1.3": a.id, "1.4": c.id, "1.5": a.id, "1.6": fresh.id}
    # With no idea left, an idea save is refused naming the draft's PRD.
    with pytest.raises(errors.Validation, match="linked to a PRD"):
        _idea(db, pid, "## Flow\nno idea here")


# ---- GRPH-3262 (PRD-156): the type tag must fit the drawing to link as a spec ----


def _mm(inner):
    return "```mermaid\n" + inner + "```\n"


_FLOW = "flowchart LR\n  A-->B\n"
_MINDMAP = "mindmap\n  root((x))\n"


def test_a_mixed_document_is_refused_a_link_and_links_once_the_mind_map_is_removed(db, pid):
    """Acceptance: a flowchart tagged User flow plus a mind map is refused a link; the
    flowchart alone links once the mind map is moved out."""
    mixed = "## Flow\n" + _mm("%% type: user-flow\n" + _FLOW) + _mm(_MINDMAP)
    _idea(db, pid, mixed)
    prd = prd_svc.create_prd(db, title="Mixed spec", project_id=pid, body=BODY)
    with pytest.raises(errors.Validation, match="mind map"):
        docs.link_spec(db, project_id=pid, slug="auth-flow", prd_id=prd.id)
    # The refusal left the idea an idea: nothing was adopted.
    assert all(r.status == docs.IDEA for r in _history(db, pid, "auth-flow"))

    _idea(db, pid, "## Flow\n" + _mm("%% type: user-flow\n" + _FLOW))
    linked = docs.link_spec(db, project_id=pid, slug="auth-flow", prd_id=prd.id)
    assert linked["status"] == docs.DRAFT and linked["prd_id"] == prd.id


def test_the_same_flowchart_links_only_with_a_spec_type_tag(db, pid):
    """Acceptance: no tag, Freeform and an unknown tag are each refused a link; User flow
    is accepted. A missing tag is never a spec type."""
    prd = prd_svc.create_prd(db, title="Tag gate", project_id=pid, body=BODY)
    for inner in (_FLOW, "%% type: freeform\n" + _FLOW, "%% type: bogus\n" + _FLOW):
        _idea(db, pid, "## Flow\n" + _mm(inner), slug="gate")
        with pytest.raises(errors.Validation):
            docs.link_spec(db, project_id=pid, slug="gate", prd_id=prd.id)
    _idea(db, pid, "## Flow\n" + _mm("%% type: user-flow\n" + _FLOW), slug="gate")
    linked = docs.link_spec(db, project_id=pid, slug="gate", prd_id=prd.id)
    assert linked["status"] == docs.DRAFT and linked["prd_id"] == prd.id


def test_put_draft_refuses_an_idea_only_body(db, pid):
    """The draft write is gated too: a mind-map body cannot start a spec from a PRD."""
    prd = prd_svc.create_prd(db, title="Draft gate", project_id=pid, body=BODY)
    with pytest.raises(errors.Validation, match="mind map"):
        docs.put_document(db, project_id=pid, kind="system_spec",
                          body="## Flow\n" + _mm(_MINDMAP), title="Mind", slug="draft-gate",
                          prd_id=prd.id, created_by=PERSON)
    ok = docs.put_document(db, project_id=pid, kind="system_spec",
                           body="## Flow\n" + _mm("%% type: user-flow\n" + _FLOW),
                           title="Flow", slug="draft-gate", prd_id=prd.id, created_by=PERSON)
    assert ok["status"] == docs.DRAFT


def test_a_linked_draft_saved_with_a_mind_map_is_stored_and_stays_a_draft(db, pid):
    """P156: a mind map added to a linked draft holds the grill until it is removed —
    the save is stored as the next minor version, not refused. So is a tag changed to
    Freeform until it is changed back."""
    prd = prd_svc.create_prd(db, title="Linked saves", project_id=pid, body=BODY)
    flow = "## Flow\n" + _mm("%% type: user-flow\n" + _FLOW)
    linked = docs.put_document(db, project_id=pid, kind="system_spec", body=flow,
                               title="Flow", slug="linked-saves", prd_id=prd.id,
                               created_by=PERSON)
    assert linked["status"] == docs.DRAFT and linked["spec_version"] == "0.1"
    saved = docs.put_document(db, project_id=pid, kind="system_spec",
                              body=flow + _mm(_MINDMAP), title="Flow", slug="linked-saves",
                              prd_id=prd.id, created_by=PERSON, base=linked["spec_version"])
    assert saved["status"] == docs.DRAFT and saved["prd_id"] == prd.id
    assert saved["spec_version"] == "0.2" and saved["version"] == linked["version"] + 1
    assert "mindmap" in docs.body_text(_history(db, pid, "linked-saves")[-1])
    retagged = docs.put_document(db, project_id=pid, kind="system_spec",
                                 body="## Flow\n" + _mm("%% type: freeform\n" + _FLOW),
                                 title="Flow", slug="linked-saves", prd_id=prd.id,
                                 created_by=PERSON, base=saved["spec_version"])
    assert retagged["status"] == docs.DRAFT and retagged["spec_version"] == "0.3"


def test_one_call_links_a_spec_when_the_save_removes_the_idea_only_block(db, pid):
    """The gate checks the text that will become the draft, not the idea's old text:
    an idea holding a mind map links in the same call that saves a body without it."""
    prd = prd_svc.create_prd(db, title="One call", project_id=pid, body=BODY)
    mixed = "## Flow\n" + _mm("%% type: user-flow\n" + _FLOW) + _mm(_MINDMAP)
    idea = _idea(db, pid, mixed, slug="one-call")
    clean = "## Flow\n" + _mm("%% type: user-flow\n" + _FLOW)
    linked = docs.put_document(db, project_id=pid, kind="system_spec", body=clean,
                               title="Auth flow", slug="one-call", prd_id=prd.id,
                               created_by=PERSON, base=idea["spec_version"])
    assert linked["status"] == docs.DRAFT and linked["prd_id"] == prd.id
    rows = _history(db, pid, "one-call")
    assert all(r.status == docs.DRAFT and r.prd_id == prd.id for r in rows)
    assert "mindmap" not in docs.body_text(rows[-1])
    # The same call with the mind map still in the body is refused: the gate reads the
    # text being saved, and nothing is adopted.
    _idea(db, pid, mixed, slug="one-call-bad")
    with pytest.raises(errors.Validation, match="mind map"):
        docs.put_document(db, project_id=pid, kind="system_spec", body=mixed,
                          title="Auth flow", slug="one-call-bad", prd_id=prd.id,
                          created_by=PERSON)
    assert all(r.status == docs.IDEA for r in _history(db, pid, "one-call-bad"))


# ---- GRPH-3293: unlink is reachable — a REST route and put_document unlink=true ----


def _two_prds_on_a_locked_spec(db, pid):
    """1.0 locked; A holds a live 1.1 and B a live 1.2 of the same spec."""
    first, locked = _locked_at_1_0(db, pid)
    a = prd_svc.create_prd(db, title="Change A", project_id=pid, body=BODY)
    b = prd_svc.create_prd(db, title="Change B", project_id=pid, body=BODY)
    da = _save_draft(db, pid, a, "## Flow\nAAA", base="1.0")
    dbb = _save_draft(db, pid, b, "## Flow\nBBB", base="1.0")
    return first, locked, a, b, da, dbb


def test_mcp_put_document_unlink_frees_only_that_prds_live_drafts(client, auth, db, pid):
    """Acceptance: the existing document MCP surface unlinks one PRD's live drafts of one
    spec through unlink_spec, with no body. Another PRD's drafts and every locked version
    stay unchanged. A handler that ignores `unlink` falls into a draft save and fails here."""
    first, locked, a, b, da, dbb = _two_prds_on_a_locked_spec(db, pid)
    before = _snap(db, pid)
    key = client.post("/api/api-keys", json={"name": "spec-unlink"},
                      headers=auth).json()["plaintext"]
    h = {"X-API-Key": key}
    args = {"project_id": pid, "kind": "system_spec", "slug": "auth-flow",
            "prd_id": a.id, "unlink": True}
    res = _mcp(client, h, "put_document", args)
    assert "error" not in res.json(), res.text
    back = res.json()["result"]["structuredContent"]
    assert back["id"] == da["id"] and back["status"] == docs.IDEA and back["prd_id"] is None
    db.expire_all()
    after = _snap(db, pid)
    assert after[2] == ("1.1", docs.IDEA, None, "", da["content_hash"])
    assert after[:2] == before[:2]  # the settled 0.1 and the 1.0 lock are history
    assert after[3] == before[3] and after[3][1:3] == (docs.DRAFT, b.id)
    # unlink is a system_spec act; another kind is refused, not silently rerouted.
    wrong = _mcp(client, h, "put_document", {**args, "kind": "reference"}, 2)
    assert "error" in wrong.json() or wrong.json()["result"].get("isError"), wrong.text
    assert "system_spec" in wrong.text


def test_rest_unlink_route_frees_only_that_prds_live_drafts(client, auth, db, pid):
    """Acceptance: POST /api/specs/unlink unlinks one PRD's live drafts of one spec through
    unlink_spec. Another PRD's drafts and every locked version stay unchanged."""
    first, locked, a, b, da, dbb = _two_prds_on_a_locked_spec(db, pid)
    before = _snap(db, pid)
    res = client.post("/api/specs/unlink", headers=auth, json={
        "project_id": pid, "slug": "auth-flow", "prd_id": a.id})
    assert res.status_code == 200, res.text
    assert res.json()["id"] == da["id"] and res.json()["status"] == docs.IDEA
    assert res.json()["prd_id"] is None
    db.expire_all()
    after = _snap(db, pid)
    assert after[2] == ("1.1", docs.IDEA, None, "", da["content_hash"])
    assert after[:2] == before[:2]
    assert after[3] == before[3] and after[3][1:3] == (docs.DRAFT, b.id)
    # A holds nothing now: a second unlink is a 422, an unknown slug a 404.
    again = client.post("/api/specs/unlink", headers=auth, json={
        "project_id": pid, "slug": "auth-flow", "prd_id": a.id})
    assert again.status_code == 422 and "no draft" in again.json()["detail"]
    missing = client.post("/api/specs/unlink", headers=auth, json={
        "project_id": pid, "slug": "no-such-spec", "prd_id": a.id})
    assert missing.status_code == 404


def test_unlink_needs_the_same_write_permission_as_linking(client, auth, db, pid):
    """Acceptance: a caller without the write permission linking needs is refused — a
    read-only key, a key from another project, and a signed-in stranger — and nothing moves."""
    first, locked, a, b, da, dbb = _two_prds_on_a_locked_spec(db, pid)
    before = _snap(db, pid)
    args = {"project_id": pid, "kind": "system_spec", "slug": "auth-flow",
            "prd_id": a.id, "unlink": True}

    read_key = client.post("/api/api-keys", json={"name": "unlink-read", "scopes": ["read"]},
                           headers=auth).json()["plaintext"]
    refused = _mcp(client, {"X-API-Key": read_key}, "put_document", args)
    assert "error" in refused.json() or refused.json()["result"].get("isError"), refused.text
    assert "write" in refused.text

    other = client.post("/api/projects", json={"name": "Elsewhere"}, headers=auth).json()["id"]
    stranger_key = client.post("/api/api-keys", json={
        "name": "unlink-elsewhere", "project_id": other, "scopes": ["read", "write"]},
        headers=auth).json()["plaintext"]
    refused = _mcp(client, {"X-API-Key": stranger_key}, "put_document", args)
    assert "error" in refused.json() or refused.json()["result"].get("isError"), refused.text
    assert "scope" in refused.text
    db.expire_all()
    assert _snap(db, pid) == before

    assert client.post("/api/auth/register", json={
        "name": "No Seat", "handle": "noseat", "email": "noseat@example.com",
        "password": "sup3rsecret", "accept_license": True}).status_code == 201
    login = client.post("/api/auth/login", json={"email": "noseat@example.com",
                                                 "password": "sup3rsecret"})
    stranger = {"Authorization": f"Bearer {login.json()['access_token']}"}
    res = client.post("/api/specs/unlink", headers=stranger, json={
        "project_id": pid, "slug": "auth-flow", "prd_id": a.id})
    assert res.status_code in (403, 404), res.text
    db.expire_all()
    assert _snap(db, pid) == before


def test_every_unlink_advice_names_a_call_that_exists(db, pid):
    """Acceptance: every message that says to unlink names the call that does it, and the
    named call exists. The four advice surfaces: the idea-save refusal, the link refusal on
    a draft stored under another reference, the approval hold, and the lock refusal's hint."""
    import re

    from app.mcp_server import TOOL_HANDLERS

    messages = []

    # An idea save on a spec that is a PRD's draft.
    _idea(db, pid, "## Flow\nv1", slug="advice-linked")
    prd = prd_svc.create_prd(db, title="Advice linked", project_id=pid, body=BODY)
    docs.link_spec(db, project_id=pid, slug="advice-linked", prd_id=prd.id)
    with pytest.raises(errors.Validation) as ei:
        _idea(db, pid, "## Flow\nedit", slug="advice-linked")
    messages.append(ei.value.hint)

    # A link on a draft stored under another reference to the same PRD.
    prd2 = prd_svc.create_prd(db, title="Advice reference", project_id=pid, body=BODY)
    _draft(db, pid, "## Flow\nv1", prd2.id, slug="advice-ref")
    _history(db, pid, "advice-ref")[-1].prd_id = prd2.id.lower()
    db.commit()
    with pytest.raises(errors.Validation) as ei:
        docs.link_spec(db, project_id=pid, slug="advice-ref", prd_id=prd2.id)
    messages.append(ei.value.hint)

    # The approval hold and the lock refusal on a passed-over draft.
    prd3 = prd_svc.create_prd(db, title="Advice hold", project_id=pid, body=BODY)
    _draft(db, pid, "## Flow\nv1", prd3.id, slug="advice-hold")
    _draft(db, pid, "## Flow\nv2", prd3.id, slug="advice-hold")
    _history(db, pid, "advice-hold")[-1].prd_id = prd3.id.lower()
    db.commit()
    messages.append(docs.unlockable_drafts_hold(db, prd3))
    with pytest.raises(errors.Validation) as ei:
        docs.lock_prd_drafts(db, prd3, commit=False)
    messages.append(ei.value.hint)
    db.rollback()

    assert len(messages) == 4
    for m in messages:
        assert m and "unlink" in m.lower()
        named = re.findall(r"(\w+) with unlink=true", m)
        assert named, f"advice names no call that does it: {m}"
        for tool in named:
            entry = next((t for t in TOOLS if t["name"] == tool), None)
            assert entry is not None, f"{tool} is not a tool in the manifest"
            assert tool in TOOL_HANDLERS, f"{tool} has no handler"
            assert "unlink" in entry["inputSchema"]["properties"], \
                f"{tool} does not take unlink"


# ---- GRPH-3269 (PRD-156): accepting an idea as built records the person and the commit ----

ACCEPT_COMMIT = "73108480f86c522c5d06e0de990b8c91b1254804"
# Accepting needs at least one diagram that can be a spec (GRPH-3334): a body that is
# meant to accept carries one; a body meant to be refused names what it is missing.
_SPEC_DIAGRAM = _mm("%% type: user-flow\n" + _FLOW)


def _accept(db, pid, *, slug="auth-flow", by="user:u1", commit=ACCEPT_COMMIT, actor="user:u1"):
    # u1 (Alex) is a seeded member with write on the first project; the accepting person
    # must resolve to a real user, so the default cannot be an invented name.
    return docs.accept_spec(db, project_id=pid, slug=slug, accepted_by=by,
                            at_commit=commit, actor=actor)


def test_accepting_an_idea_as_built_locks_the_next_major_live_with_person_and_commit(db, pid):
    """Acceptance: a person accepting an idea as built makes it the next major version,
    locked and live, with their identity and the commit recorded."""
    idea = _idea(db, pid, "## Flow\n" + _SPEC_DIAGRAM + "already built\n\n## Rules\nmust hold")
    out = _accept(db, pid)
    assert out["status"] == docs.LOCKED and out["spec_version"] == "1.0"
    assert out["governing"] is True and out["prd_id"] is None
    assert out["accepted_by"] == "user:u1" and out["accepted_commit"] == ACCEPT_COMMIT
    assert "relayed_by" not in out  # signed-in form: no relay happened
    db.expire_all()
    rows = _history(db, pid, "auth-flow")
    assert rows[-1].id == out["id"]
    # Live: the accepted row governs and the idea's history stops governing, unchanged.
    assert [r.governing for r in rows] == [False, True]
    assert rows[0].id == idea["id"] and rows[0].status == docs.IDEA
    assert docs.body_text(rows[-1]) == \
        "## Flow\n" + _SPEC_DIAGRAM + "already built\n\n## Rules\nmust hold"
    # An unaccepted row omits the fields: absent is not "nobody accepted".
    assert "accepted_by" not in docs.to_dict(rows[0])


def test_accept_refuses_an_agent_key_with_no_person(client, auth, db, pid):
    """Acceptance: the same call made with an agent key and no person is refused, and
    nothing locks."""
    _idea(db, pid, "## Flow\nagent wrote this")
    key = client.post("/api/api-keys", json={"name": "accept-agent"},
                      headers=auth).json()["plaintext"]
    res = _mcp(client, {"X-API-Key": key}, "put_document", {
        "kind": "system_spec", "slug": "auth-flow", "accept": True,
        "commit": ACCEPT_COMMIT, "project_id": pid})
    body = res.json()
    assert "error" in body or body["result"].get("isError"), res.text
    assert "person" in res.text
    db.expire_all()
    rows = _history(db, pid, "auth-flow")
    assert [r.status for r in rows] == [docs.IDEA] and not rows[0].governing


def test_accept_refuses_a_named_agent_or_credential_as_the_person(client, auth, db, pid):
    """The person named cannot be a credential or a registered agent: an agent cannot
    accept by naming itself."""
    import json

    _idea(db, pid, "## Flow\nagent wrote this")
    key = client.post("/api/api-keys", json={"name": "accept-self"},
                      headers=auth).json()["plaintext"]
    init = client.post("/api/mcp", json={"jsonrpc": "2.0", "id": 1, "method": "initialize",
                                         "params": {}}, headers={"X-API-Key": key})
    h = {"X-API-Key": key, "Mcp-Session-Id": init.headers["mcp-session-id"]}
    reg = _mcp(client, h, "register_agent", {"label": "A"})
    aid = json.loads(reg.json()["result"]["content"][0]["text"])["agent_id"]
    for who in (f"key:{key[:8]}", aid, f"agent:{aid}"):
        res = _mcp(client, h, "put_document", {
            "kind": "system_spec", "slug": "auth-flow", "accept": True,
            "accepted_by": who, "commit": ACCEPT_COMMIT, "project_id": pid}, 2)
        body = res.json()
        assert "error" in body or body["result"].get("isError"), res.text
        assert "agent or a credential" in res.text
    db.expire_all()
    assert [r.status for r in _history(db, pid, "auth-flow")] == [docs.IDEA]


def test_mcp_accept_relays_a_named_person_and_records_the_commit(client, auth, db, pid):
    """An agent key may relay a real member's acceptance: the lock records the person as
    user:<id>, the relaying key, and the commit, and get_document reads them back."""
    _idea(db, pid, "## Flow\n" + _SPEC_DIAGRAM + "agent drafted, person accepts\n\n## Rules\nmust hold")
    key = client.post("/api/api-keys", json={"name": "accept-relay"},
                      headers=auth).json()["plaintext"]
    h = {"X-API-Key": key}
    res = _mcp(client, h, "put_document", {
        "kind": "system_spec", "slug": "auth-flow", "accept": True,
        "accepted_by": "dev_ren", "commit": ACCEPT_COMMIT, "project_id": pid})
    assert "error" not in res.json(), res.text
    out = res.json()["result"]["structuredContent"]
    assert out["status"] == docs.LOCKED and out["spec_version"] == "1.0"
    assert out["accepted_by"] == "user:u2" and out["accepted_commit"] == ACCEPT_COMMIT
    assert out["relayed_by"] == "key:accept-relay"
    got = _mcp(client, h, "get_document", {"id": out["id"], "project_id": pid}, 2)
    back = got.json()["result"]["structuredContent"]
    assert back["accepted_by"] == "user:u2" and back["accepted_commit"] == ACCEPT_COMMIT
    assert back["relayed_by"] == "key:accept-relay"
    assert back["governing"] is True


def test_rest_accept_route_records_the_signed_in_person(client, auth, db, pid):
    """POST /api/specs/accept is the person's form: the session's own identity is recorded,
    an empty commit is refused, and a signed-in stranger without write changes nothing."""
    from app.models import User

    idea = _idea(db, pid, "## Flow\n" + _SPEC_DIAGRAM + "built\n\n## Rules\nmust hold")
    # Before acceptance the person's reader omits the fields: absent is not "nobody accepted".
    pre = client.get(f"/api/specs/documents/{idea['id']}",
                     params={"project_id": pid}, headers=auth)
    assert pre.status_code == 200, pre.text
    assert "accepted_by" not in pre.json() and "accepted_commit" not in pre.json()
    empty = client.post("/api/specs/accept", headers=auth, json={
        "project_id": pid, "slug": "auth-flow", "commit": ""})
    assert empty.status_code == 422 and "commit" in empty.json()["detail"]

    res = client.post("/api/specs/accept", headers=auth, json={
        "project_id": pid, "slug": "auth-flow", "commit": ACCEPT_COMMIT})
    assert res.status_code == 200, res.text
    out = res.json()
    uid = db.scalars(select(User).where(User.email == "alex@ascme-labs.com")).first().id
    assert out["accepted_by"] == f"user:{uid}"
    assert out["accepted_commit"] == ACCEPT_COMMIT
    assert "relayed_by" not in out  # the person accepted signed in: no relay to record
    assert out["status"] == docs.LOCKED and out["spec_version"] == "1.0"
    assert out["governing"] is True
    # The person's reader shows the acceptance (GRPH-3269): the record is visible where a
    # person reads the spec, not only on the agent's get_document.
    read = client.get(f"/api/specs/documents/{out['id']}",
                      params={"project_id": pid}, headers=auth)
    assert read.status_code == 200, read.text
    view = read.json()
    assert view["accepted_by"] == f"user:{uid}" and view["accepted_commit"] == ACCEPT_COMMIT
    assert "relayed_by" not in view

    assert client.post("/api/auth/register", json={
        "name": "No Seat", "handle": "noseat", "email": "noseat@example.com",
        "password": "sup3rsecret", "accept_license": True}).status_code == 201
    login = client.post("/api/auth/login", json={"email": "noseat@example.com",
                                                 "password": "sup3rsecret"})
    stranger = {"Authorization": f"Bearer {login.json()['access_token']}"}
    _idea(db, pid, "## Flow\nanother", slug="other-system")
    refused = client.post("/api/specs/accept", headers=stranger, json={
        "project_id": pid, "slug": "other-system", "commit": ACCEPT_COMMIT})
    assert refused.status_code in (403, 404), refused.text
    db.expire_all()
    assert [r.status for r in _history(db, pid, "other-system")] == [docs.IDEA]


def test_accept_refuses_what_is_not_an_idea(db, pid):
    """An unknown slug is 404; a locked spec and a PRD's draft have no idea to accept."""
    with pytest.raises(errors.NotFound, match="not found"):
        _accept(db, pid, slug="no-such-spec")
    _idea(db, pid, "## Flow\n" + _SPEC_DIAGRAM + "v1\n\n## Rules\nmust hold")
    _accept(db, pid)
    with pytest.raises(errors.Validation, match="no idea to accept"):
        _accept(db, pid)
    prd = prd_svc.create_prd(db, title="Drafting", project_id=pid, body=BODY)
    _idea(db, pid, "## Flow\nv1", slug="drafted")
    docs.link_spec(db, project_id=pid, slug="drafted", prd_id=prd.id)
    with pytest.raises(errors.Validation, match="no idea to accept"):
        _accept(db, pid, slug="drafted")


def test_accept_needs_the_commit_and_refuses_an_idea_only_diagram(db, pid):
    """The commit the spec was written against is required; a mind map in the idea holds
    the acceptance the way it holds a link, naming the block."""
    _idea(db, pid, "## Flow\nv1", slug="needs-commit")
    with pytest.raises(errors.Validation, match="commit"):
        _accept(db, pid, slug="needs-commit", commit="")
    _idea(db, pid, "## Flow\n" + _mm(_MINDMAP), slug="mind")
    with pytest.raises(errors.Validation, match="mind map"):
        _accept(db, pid, slug="mind")
    db.expire_all()
    assert [r.status for r in _history(db, pid, "mind")] == [docs.IDEA]


def test_accept_refuses_an_invented_person(db, pid):
    """A name that resolves to no user locks nothing: an agent cannot make up a person,
    and `user:<unknown id>` cannot wear the form a signed-in acceptance stores."""
    _idea(db, pid, "## Flow\nagent wrote this")
    for who in ("Nobody Atall", "claude", "admin", "user:does-not-exist"):
        with pytest.raises(errors.Validation, match="not a person with write"):
            _accept(db, pid, by=who, actor="key:agent")
    db.expire_all()
    assert [r.status for r in _history(db, pid, "auth-flow")] == [docs.IDEA]


def test_accept_refuses_a_real_member_without_write(db, pid):
    """A real user who cannot write this project is not an accepting person: u4 (Kate)
    has read on the first project, by handle, id or email alike."""
    _idea(db, pid, "## Flow\nagent wrote this")
    for who in ("a11y_kate", "user:u4", "kate@ascme-labs.com"):
        with pytest.raises(errors.Validation, match="not a person with write"):
            _accept(db, pid, by=who, actor="key:agent")
    db.expire_all()
    assert [r.status for r in _history(db, pid, "auth-flow")] == [docs.IDEA]


def test_accept_records_the_relay_and_omits_it_when_signed_in(db, pid):
    """A relayed acceptance shows the person and the credential that passed it on, in
    to_dict and in the reader; a signed-in acceptance has no relay in either."""
    _idea(db, pid, "## Flow\n" + _SPEC_DIAGRAM + "agent drafted, member accepts\n\n## Rules\nmust hold")
    out = _accept(db, pid, by="dev_ren", actor="key:relay")
    assert out["accepted_by"] == "user:u2" and out["relayed_by"] == "key:relay"
    view = specs_svc.reference_view(db, pid, out["id"])
    assert view["accepted_by"] == "user:u2" and view["relayed_by"] == "key:relay"
    _idea(db, pid, "## Flow\n" + _SPEC_DIAGRAM + "built\n\n## Rules\nmust hold", slug="signed")
    mine = _accept(db, pid, slug="signed")
    assert "relayed_by" not in mine
    assert "relayed_by" not in specs_svc.reference_view(db, pid, mine["id"])


def _spec_org_project(db):
    """A project in an org with two writers whose seat handles differ from their account
    handles: u_a goes by 'seat-a' there (account 'shared-name'), u_b goes by 'shared-name'
    there (account 'other-b'). Returns the project id."""
    from app.models import Membership, OrgMembership, Organization, Project, User
    db.add_all([
        Organization(id="org_spec", name="Spec Org"),
        Project(id="p_spec", name="Spec", tag="SPC", org_id="org_spec"),
        User(id="u_a", name="", handle="shared-name", email="a@spec.test", password_hash="x"),
        User(id="u_b", name="", handle="other-b", email="b@spec.test", password_hash="x"),
    ])
    db.flush()
    db.add_all([
        OrgMembership(org_id="org_spec", user_id="u_a", role="member", handle="seat-a"),
        OrgMembership(org_id="org_spec", user_id="u_b", role="member", handle="shared-name"),
        Membership(user_id="u_a", project_id="p_spec", role="member", access="write"),
        Membership(user_id="u_b", project_id="p_spec", role="member", access="write"),
    ])
    db.commit()
    return "p_spec"


def test_accept_resolves_the_org_seat_handle_and_not_the_account_handle(db):
    """In an org project the accepting person is found by the handle they go by THERE:
    'seat-a' locks as user:u_a; the name 'shared-name' is u_b's seat handle here, so it
    picks u_b and never u_a (whose account handle that is); an account handle that is no
    seat handle here resolves to nobody (GRPH-3269 handle-read regression)."""
    pid = _spec_org_project(db)
    _idea(db, pid, "## Flow\n" + _SPEC_DIAGRAM + "built\n\n## Rules\nmust hold", by="user:u_a")
    out = docs.accept_spec(db, project_id=pid, slug="auth-flow", accepted_by="seat-a",
                           at_commit=ACCEPT_COMMIT, actor="key:relay")
    assert out["accepted_by"] == "user:u_a" and out["status"] == docs.LOCKED
    # 'shared-name' is u_a's account handle but u_b's seat handle in this org: it picks u_b.
    _idea(db, pid, "## Flow\n" + _SPEC_DIAGRAM + "built again\n\n## Rules\nmust hold",
          slug="second", by="user:u_a")
    out2 = docs.accept_spec(db, project_id=pid, slug="second", accepted_by="shared-name",
                            at_commit=ACCEPT_COMMIT, actor="key:relay")
    assert out2["accepted_by"] == "user:u_b"
    # 'other-b' is u_b's account handle, not a seat handle here: it locks nothing.
    _idea(db, pid, "## Flow\nthird", slug="third", by="user:u_a")
    with pytest.raises(errors.Validation, match="not a person with write"):
        docs.accept_spec(db, project_id=pid, slug="third", accepted_by="other-b",
                         at_commit=ACCEPT_COMMIT, actor="key:relay")
    db.expire_all()
    assert [r.status for r in _history(db, pid, "third")] == [docs.IDEA]


def test_accept_refuses_an_ambiguous_name_and_locks_nothing(db):
    """A name that identifies two writers (one by handle, one by email) is refused asking
    for the id; nothing locks until the id disambiguates."""
    from app.models import Membership, Project, User
    db.add_all([
        Project(id="p_amb", name="Amb", tag="AMB"),
        User(id="u_p", name="", handle="dup-name", email="p@amb.test", password_hash="x"),
        User(id="u_q", name="", handle="q-handle", email="dup-name", password_hash="x"),
    ])
    db.flush()
    db.add_all([
        Membership(user_id="u_p", project_id="p_amb", role="member", access="write"),
        Membership(user_id="u_q", project_id="p_amb", role="member", access="write"),
    ])
    db.commit()
    _idea(db, "p_amb", "## Flow\n" + _SPEC_DIAGRAM + "built\n\n## Rules\nmust hold", by="user:u_p")
    with pytest.raises(errors.Validation, match="more than one person"):
        docs.accept_spec(db, project_id="p_amb", slug="auth-flow", accepted_by="dup-name",
                         at_commit=ACCEPT_COMMIT, actor="key:relay")
    db.expire_all()
    assert [r.status for r in _history(db, "p_amb", "auth-flow")] == [docs.IDEA]
    out = docs.accept_spec(db, project_id="p_amb", slug="auth-flow", accepted_by="user:u_p",
                           at_commit=ACCEPT_COMMIT, actor="key:relay")
    assert out["accepted_by"] == "user:u_p" and out["status"] == docs.LOCKED


# ---- GRPH-3270 (PRD-156): the Rules gate, and a correction from the live version ----


def test_accepting_an_idea_with_no_rules_section_is_refused_naming_it(client, auth, db, pid):
    """Acceptance: accepting an idea with no Rules section is refused with an error naming
    it, through the service and the MCP accept path; nothing locks. Adding the section
    clears the gate and the same flow accepts at 1.0."""
    _idea(db, pid, "## Flow\n" + _SPEC_DIAGRAM + "built but no rules")
    with pytest.raises(errors.Validation, match="Rules"):
        _accept(db, pid)
    # The MCP accept path consults the same gate (the caller, not just the function).
    key = client.post("/api/api-keys", json={"name": "rules-gate"},
                      headers=auth).json()["plaintext"]
    res = _mcp(client, {"X-API-Key": key}, "put_document", {
        "kind": "system_spec", "slug": "auth-flow", "accept": True,
        "accepted_by": "dev_ren", "commit": ACCEPT_COMMIT, "project_id": pid})
    assert _refused(res) and "Rules" in res.text
    db.expire_all()
    rows = _history(db, pid, "auth-flow")
    assert [r.status for r in rows] == [docs.IDEA] and not rows[0].governing
    # A Rules section clears the gate: the idea now accepts as built at 1.0.
    _idea(db, pid, "## Flow\n" + _SPEC_DIAGRAM + "built but no rules\n\n## Rules\nmust hold")
    out = _accept(db, pid)
    assert out["status"] == docs.LOCKED and out["spec_version"] == "1.0"
    assert out["governing"] is True


def test_a_correction_from_the_live_version_accepts_at_the_next_major_and_supersedes(db, pid):
    """Part 4: start an idea from the live 1.0, change it, a person accepts it as built —
    the result is 2.0 and live, 1.0 no longer governs, and its text is unchanged in the
    history. The locked 1.0 is never edited, not even renamed by a same-text save."""
    _idea(db, pid, "## Flow\n" + _SPEC_DIAGRAM + "the wrong flow\n\n## Rules\nmust hold")
    live = _accept(db, pid)
    assert live["spec_version"] == "1.0" and live["governing"] is True
    locked = _history(db, pid, "auth-flow")[-1]
    before = (locked.content_hash, locked.spec_text_hash, locked.title)

    # A same-text save on the live lock is a no-op: it returns the lock, never a rename.
    same = _idea(db, pid, "## Flow\n" + _SPEC_DIAGRAM + "the wrong flow\n\n## Rules\nmust hold",
                 title="Renamed")
    assert same["id"] == locked.id and same["title"] == before[2]

    # The correction is a new idea row above the lock, based on the live version.
    fix = _idea(db, pid, "## Flow\n" + _SPEC_DIAGRAM + "the corrected flow\n\n## Rules\nmust hold",
                base="1.0")
    assert fix["status"] == docs.IDEA and fix["spec_version"] == "1.1"
    assert fix["id"] != locked.id and fix["prd_id"] is None
    db.refresh(locked)
    assert (locked.content_hash, locked.spec_text_hash, locked.title) == before
    assert locked.status == docs.LOCKED

    # A person accepts the correction as built: 2.0 live, 1.0 superseded and unchanged.
    out = _accept(db, pid)
    assert out["spec_version"] == "2.0" and out["status"] == docs.LOCKED
    assert out["governing"] is True and out["spec_base"] == "1.0"
    db.expire_all()
    rows = _history(db, pid, "auth-flow")
    assert [r.governing for r in rows] == [False, False, False, True]
    old = next(r for r in rows if r.id == locked.id)
    assert old.status == docs.LOCKED and not old.governing
    assert (old.content_hash, old.spec_text_hash, old.title) == before
    assert "the wrong flow" in docs.body_text(old)
    assert "the corrected flow" in docs.body_text(rows[-1])


def test_an_idea_save_with_no_base_or_the_drafts_base_is_refused_as_linked(db, pid):
    """Acceptance (GRPH-3334): while a PRD holds the spec's newest draft, an idea save
    naming no base, or naming the draft 1.1, is still refused naming the PRD — nobody
    forks a draft by accident. Only a base naming the live version starts a correction."""
    _idea(db, pid, "## Flow\n" + _SPEC_DIAGRAM + "live\n\n## Rules\nmust hold")
    _accept(db, pid)  # 1.0, accepted as built
    prd = prd_svc.create_prd(db, title="Drafting the change", project_id=pid, body=BODY)
    draft = _save_draft(db, pid, prd, "## Flow\nthe PRD's change\n\n## Rules\nmust hold",
                        base="1.0")
    assert draft["status"] == docs.DRAFT and draft["spec_version"] == "1.1"
    for kw in ({}, {"base": "1.1"}):
        with pytest.raises(errors.Validation, match="linked to a PRD"):
            _idea(db, pid, "## Flow\na correction\n\n## Rules\nmust hold", **kw)
    db.expire_all()
    rows = _history(db, pid, "auth-flow")
    assert rows[-1].id == draft["id"] and rows[-1].status == docs.DRAFT
    assert rows[-1].prd_id == prd.id
    assert len(rows) == 3  # idea 0.1, lock 1.0, draft 1.1: neither refusal stored a row


def test_accepting_a_correction_leaves_a_prds_draft_from_the_same_base_stale(db, pid):
    """Same-version decision: a PRD draft based on the live 1.0 is never edited or stolen
    by a correction accepted as built. The correction makes 2.0 live; the PRD's draft stays
    its own, based on 1.0, and is now stale — its approval is held until it re-bases."""
    _idea(db, pid, "## Flow\n" + _SPEC_DIAGRAM + "live\n\n## Rules\nmust hold")
    _accept(db, pid)  # 1.0, accepted as built
    fix = _idea(db, pid, "## Flow\n" + _SPEC_DIAGRAM + "the correction\n\n## Rules\nmust hold",
                base="1.0")
    prd = prd_svc.create_prd(db, title="Also drafting", project_id=pid, body=BODY)
    # Naming the approved base opens a fresh draft from it and leaves the correction idea.
    draft = _save_draft(db, pid, prd, "## Flow\nthe PRD's change\n\n## Rules\nmust hold",
                        base="1.0")
    assert draft["spec_version"] == "1.2" and draft["spec_base"] == "1.0"
    assert _history(db, pid, "auth-flow")[-1].prd_id == prd.id

    out = _accept(db, pid)  # accepts the correction idea, not the PRD's draft
    assert out["spec_version"] == "2.0" and out["governing"] is True
    assert out["spec_base"] == "1.0"
    db.expire_all()
    rows = {r.id: r for r in _history(db, pid, "auth-flow")}
    mine = rows[draft["id"]]
    assert mine.status == docs.DRAFT and mine.prd_id == prd.id
    assert mine.spec_base == "1.0" and not mine.governing
    assert "the PRD's change" in docs.body_text(mine)
    assert rows[fix["id"]].status == docs.IDEA  # the accepted idea stays history
    # The draft is stale against the new live version, and the hold names both versions.
    held = docs.unlockable_drafts(db, prd)
    assert any("auth-flow" in s and "1.0" in s and "2.0" in s for s in held)


def test_a_correction_from_a_prd_approved_live_version_accepts_at_2_0(db, pid):
    """Part 4 for a PRD-produced lock (P156 Risks): a person starts an idea from the live
    1.0, changes it, and accepts it as built. The result is 2.0 and live; the PRD's 1.0
    no longer governs and its text is unchanged in the history."""
    original = _lockable("## Flow\nthe PRD flow")
    prd, locked = _locked_at_1_0(db, pid, body=original)
    before = (locked.content_hash, locked.spec_text_hash, locked.title)
    assert locked.prd_id == prd.id and locked.governing is True
    same = _idea(db, pid, original, title="Renamed")
    assert same["id"] == locked.id and same["title"] == before[2]
    fix = _idea(db, pid, "## Flow\n" + _SPEC_DIAGRAM + "the corrected flow\n\n## Rules\nmust hold",
                base="1.0")
    assert fix["status"] == docs.IDEA and fix["spec_version"] == "1.1"
    assert fix["id"] != locked.id and fix["prd_id"] is None
    db.refresh(locked)
    assert (locked.content_hash, locked.spec_text_hash, locked.title) == before
    out = _accept(db, pid)
    assert out["spec_version"] == "2.0" and out["status"] == docs.LOCKED
    assert out["governing"] is True and out["spec_base"] == "1.0"
    db.expire_all()
    rows = _history(db, pid, "auth-flow")
    old = next(r for r in rows if r.id == locked.id)
    assert old.status == docs.LOCKED and not old.governing
    assert (old.content_hash, old.spec_text_hash, old.title) == before
    assert "the PRD flow" in docs.body_text(old)
    assert "the corrected flow" in docs.body_text(rows[-1])
    assert rows[-1].governing is True


def test_accepting_an_unchanged_correction_is_refused_and_1_0_still_governs(db, pid):
    """No change, no version (P156): accept 1.0, save a changed idea (1.1), save the
    original text again (1.2), then accept — refused, nothing locks, 1.0 still governs.
    put_idea compares only with the newest idea, so accept_spec compares with the lock."""
    original = "## Flow\n" + _SPEC_DIAGRAM + "live\n\n## Rules\nmust hold"
    _idea(db, pid, original)
    live = _accept(db, pid)
    assert live["spec_version"] == "1.0" and live["governing"] is True
    locked = _history(db, pid, "auth-flow")[-1]
    changed = _idea(db, pid, "## Flow\nchanged\n\n## Rules\nmust hold", base="1.0")
    assert changed["spec_version"] == "1.1"
    back = _idea(db, pid, original, base="1.1")
    assert back["spec_version"] == "1.2" and back["status"] == docs.IDEA
    with pytest.raises(errors.Validation, match="unchanged"):
        _accept(db, pid)
    db.expire_all()
    rows = _history(db, pid, "auth-flow")
    assert all(r.status != docs.LOCKED or r.id == locked.id for r in rows)
    live_row = next(r for r in rows if r.id == locked.id)
    assert live_row.governing is True and live_row.spec_major == 1
    assert not any(r.spec_major == 2 for r in rows)


# ---- GRPH-3334 (PRD-156): the diagram gate, and a correction while a PRD drafts ----


def test_accepting_an_idea_with_rules_but_no_diagram_is_refused_naming_it(client, auth, db, pid):
    """Acceptance: a Rules section alone is not a spec — accepting an idea with no diagram
    that can be a spec is refused naming the missing diagram, through the service and the
    MCP accept path; nothing locks. One diagram tagged as a spec type clears the gate and
    the same idea accepts at 1.0."""
    _idea(db, pid, "## Flow\nbuilt, rules but no diagram\n\n## Rules\nmust hold")
    with pytest.raises(errors.Validation, match="diagram"):
        _accept(db, pid)
    # The MCP accept path consults the same gate (the caller, not just the function).
    key = client.post("/api/api-keys", json={"name": "diagram-gate"},
                      headers=auth).json()["plaintext"]
    res = _mcp(client, {"X-API-Key": key}, "put_document", {
        "kind": "system_spec", "slug": "auth-flow", "accept": True,
        "accepted_by": "dev_ren", "commit": ACCEPT_COMMIT, "project_id": pid})
    assert _refused(res) and "diagram" in res.text
    db.expire_all()
    rows = _history(db, pid, "auth-flow")
    assert [r.status for r in rows] == [docs.IDEA] and not rows[0].governing
    # A diagram tagged as a spec type clears the gate: the idea now accepts as built.
    _idea(db, pid, "## Flow\n" + _SPEC_DIAGRAM + "built, rules but no diagram\n\n## Rules\nmust hold")
    out = _accept(db, pid)
    assert out["status"] == docs.LOCKED and out["spec_version"] == "1.0"
    assert out["governing"] is True


def test_a_correction_naming_the_live_base_is_stored_while_a_prd_holds_the_draft(db, pid):
    """Acceptance: with 1.0 live and a PRD's draft 1.1 based on it, an idea save naming
    base 1.0 is stored as 1.2 and the PRD's draft is unchanged. Accepting the correction
    makes 2.0 live; the draft stays the PRD's and is stale against 2.0. The outcome does
    not depend on who saved first (GRPH-3270's test covers the other order)."""
    _idea(db, pid, "## Flow\n" + _SPEC_DIAGRAM + "live\n\n## Rules\nmust hold")
    _accept(db, pid)  # 1.0, accepted as built
    prd = prd_svc.create_prd(db, title="Drafting the change", project_id=pid, body=BODY)
    draft = _save_draft(db, pid, prd, "## Flow\nthe PRD's change\n\n## Rules\nmust hold",
                        base="1.0")
    assert draft["status"] == docs.DRAFT and draft["spec_version"] == "1.1"

    fix = _idea(db, pid, "## Flow\n" + _SPEC_DIAGRAM + "the correction\n\n## Rules\nmust hold",
                base="1.0")
    assert fix["status"] == docs.IDEA and fix["spec_version"] == "1.2"
    assert fix["prd_id"] is None and fix["id"] != draft["id"]
    db.expire_all()
    rows = {r.id: r for r in _history(db, pid, "auth-flow")}
    mine = rows[draft["id"]]
    assert mine.status == docs.DRAFT and mine.prd_id == prd.id
    assert (mine.spec_major, mine.spec_minor) == (1, 1) and mine.spec_base == "1.0"
    assert "the PRD's change" in docs.body_text(mine)

    out = _accept(db, pid)  # accepts the correction idea, not the PRD's draft
    assert out["spec_version"] == "2.0" and out["status"] == docs.LOCKED
    assert out["governing"] is True and out["spec_base"] == "1.0"
    db.expire_all()
    rows = {r.id: r for r in _history(db, pid, "auth-flow")}
    mine = rows[draft["id"]]
    assert mine.status == docs.DRAFT and mine.prd_id == prd.id
    assert mine.spec_base == "1.0" and not mine.governing
    assert "the PRD's change" in docs.body_text(mine)
    assert rows[fix["id"]].status == docs.IDEA  # the accepted idea stays history
    # The draft is stale against the new live version, and the hold names both versions.
    held = docs.unlockable_drafts(db, prd)
    assert any("auth-flow" in s and "1.0" in s and "2.0" in s for s in held)


# ---- GRPH-3338 (PRD-156): a stale idea is never accepted over the live version ----


def _stale_idea_over_a_correction(db, pid, slug="auth-flow"):
    """GRPH-3338's first three steps: 1.0 live, a PRD's draft based on it, a correction
    accepted as 2.0, then that PRD's stale draft saved again and unlinked — so an idea
    edited from 1.0 sits above the live 2.0. Returns the PRD, the live correction, the idea.
    """
    _idea(db, pid, "## Flow\n" + _SPEC_DIAGRAM + "live\n\n## Rules\nmust hold", slug=slug)
    _accept(db, pid, slug=slug)  # 1.0, accepted as built
    prd = prd_svc.create_prd(db, title="Stale drafting", project_id=pid, body=BODY)
    draft = _save_draft(db, pid, prd, "## Flow\n" + _SPEC_DIAGRAM + "the PRD's change\n\n"
                        "## Rules\nmust hold", base="1.0", slug=slug)
    assert draft["spec_version"] == "1.1" and draft["spec_base"] == "1.0"
    _idea(db, pid, "## Flow\n" + _SPEC_DIAGRAM + "the correction\n\n## Rules\nmust hold",
          base="1.0", slug=slug)
    live = _accept(db, pid, slug=slug)
    assert live["spec_version"] == "2.0" and live["governing"] is True
    # Saving the stale draft again is allowed, and keeps the base it records: only an
    # author naming the live version rebases it on purpose.
    again = _save_draft(db, pid, prd, "## Flow\n" + _SPEC_DIAGRAM + "the PRD's change again\n\n"
                        "## Rules\nmust hold", base="1.1", slug=slug)
    assert again["spec_version"] == "1.3" and again["spec_base"] == "1.0"
    stale = docs.unlink_spec(db, project_id=pid, slug=slug, prd_id=prd.id)
    assert stale["status"] == docs.IDEA and stale["spec_version"] == "1.3"
    return prd, live, stale


def test_accepting_a_stale_idea_is_refused_and_the_correction_stays_live(db, pid):
    """Acceptance (GRPH-3338): accepting the idea the four steps leave is refused naming
    both versions and the way out — it was edited from 1.0 while 2.0 is live. Nothing
    locks, the correction keeps governing, and no second 2.0 exists. The way out works:
    a correction based on the live 2.0 accepts at 3.0, and every locked number is unique."""
    _, live, stale = _stale_idea_over_a_correction(db, pid)
    before = _snap(db, pid)
    with pytest.raises(errors.Validation) as ei:
        _accept(db, pid)
    message = f"{ei.value} {ei.value.hint}"
    assert stale["spec_version"] in message and live["spec_version"] in message
    assert "put_document" in message and "base=" in message
    db.expire_all()
    assert _snap(db, pid) == before  # the refusal stored and changed nothing
    rows = _history(db, pid, "auth-flow")
    assert [docs.spec_label(r) for r in rows if r.status == docs.LOCKED] == ["1.0", "2.0"]
    assert next(r for r in rows if r.id == live["id"]).governing is True

    fix = _idea(db, pid, "## Flow\n" + _SPEC_DIAGRAM + "rebased correction\n\n"
                "## Rules\nmust hold", base="2.0")
    assert fix["status"] == docs.IDEA and fix["spec_version"] == "2.1"
    out = _accept(db, pid)
    assert out["spec_version"] == "3.0" and out["governing"] is True
    assert out["spec_base"] == "2.0"
    db.expire_all()
    labels = [docs.spec_label(r) for r in _history(db, pid, "auth-flow")
              if r.status == docs.LOCKED]
    assert labels == ["1.0", "2.0", "3.0"] and len(labels) == len(set(labels))


def test_mcp_accept_refuses_a_stale_idea_and_still_accepts_one_from_the_live_version(
        client, auth, db, pid):
    """The caller, not just the function: the MCP accept path refuses the stale idea with
    nothing locked, and an idea based on the live version still accepts through it."""
    _, live, stale = _stale_idea_over_a_correction(db, pid)
    h = _write_key(client, auth, "stale-accept")
    args = {"project_id": pid, "kind": "system_spec", "slug": "auth-flow", "accept": True,
            "accepted_by": "dev_ren", "commit": ACCEPT_COMMIT}
    res = _mcp(client, h, "put_document", args)
    assert _refused(res), res.text
    assert stale["spec_version"] in res.text and live["spec_version"] in res.text
    db.expire_all()
    rows = _history(db, pid, "auth-flow")
    assert [docs.spec_label(r) for r in rows if r.status == docs.LOCKED] == ["1.0", "2.0"]
    assert next(r for r in rows if r.id == live["id"]).governing is True

    _idea(db, pid, "## Flow\n" + _SPEC_DIAGRAM + "rebased correction\n\n## Rules\nmust hold",
          base="2.0")
    res = _mcp(client, h, "put_document", args, 2)
    assert not _refused(res), res.text
    out = res.json()["result"]["structuredContent"]
    assert out["spec_version"] == "3.0" and out["governing"] is True


def _assert_stale_link_holds(db, pid, prd, live, slug):
    """Linking a stale idea leaves the PRD held, the correction live, locks 1.0 and 2.0."""
    held = docs.unlockable_drafts(db, prd)
    assert any(slug in s and "1.0" in s and "2.0" in s for s in held), held
    with pytest.raises(errors.Validation) as ei:
        docs.lock_prd_drafts(db, prd, commit=False)
    message = f"{ei.value} {ei.value.hint}"
    assert "1.0" in message and "2.0" in message
    assert "unlink" not in (ei.value.hint or "").lower()
    assert "link it again" not in (ei.value.hint or "").lower()
    db.rollback()
    approve(db, prd)
    assert prd_svc.get_prd(db, prd.id).status != "approved"
    db.expire_all()
    rows = _history(db, pid, slug)
    assert [docs.spec_label(r) for r in rows if r.status == docs.LOCKED] == ["1.0", "2.0"]
    assert next(r for r in rows if r.id == live["id"]).governing is True


def test_linking_a_stale_idea_holds_approval_until_saved_from_the_live_version(db, pid):
    """Linking a stale idea records the version it was edited from, so approval stays
    held and the live correction keeps governing. Three routes: another PRD's link_spec,
    another PRD's put_draft naming 1.3, and the same PRD linking again. Saving from 2.0
    then lets approval lock 3.0 with the new text live."""
    stale_body = ("## Flow\n" + _SPEC_DIAGRAM + "the PRD's change again\n\n"
                  "## Rules\nmust hold")

    # Route 1: link_spec to another PRD.
    _, live, stale = _stale_idea_over_a_correction(db, pid, slug="stale-link")
    other = prd_svc.create_prd(db, title="Takes the stale idea", project_id=pid, body=BODY)
    adopted = docs.link_spec(db, project_id=pid, slug="stale-link", prd_id=other.id)
    assert adopted["id"] == stale["id"] and adopted["status"] == docs.DRAFT
    assert adopted["spec_base"] == "1.0"
    _assert_stale_link_holds(db, pid, other, live, "stale-link")

    # Route 2: put_draft on another PRD naming the stale idea.
    _, live, stale = _stale_idea_over_a_correction(db, pid, slug="stale-draft")
    other = prd_svc.create_prd(db, title="Saves the stale idea", project_id=pid, body=BODY)
    adopted = _save_draft(
        db, pid, other, stale_body + "\nedited", base="1.3", slug="stale-draft")
    assert adopted["spec_version"] == "1.4" and adopted["spec_base"] == "1.0"
    _assert_stale_link_holds(db, pid, other, live, "stale-draft")

    # Route 3: the same PRD unlinked and links again — the hint that used to lose the hold.
    original, live, stale = _stale_idea_over_a_correction(db, pid, slug="stale-relink")
    adopted = docs.link_spec(db, project_id=pid, slug="stale-relink", prd_id=original.id)
    assert adopted["id"] == stale["id"] and adopted["spec_base"] == "1.0"
    _assert_stale_link_holds(db, pid, original, live, "stale-relink")

    # The way out: save from the live version, then approval locks 3.0.
    fresh = _save_draft(
        db, pid, original,
        "## Flow\n" + _SPEC_DIAGRAM + "rebased on the correction\n\n## Rules\nmust hold",
        base="2.0", slug="stale-relink")
    assert fresh["spec_base"] == "2.0"
    approve(db, original)
    assert prd_svc.get_prd(db, original.id).status == "approved"
    db.expire_all()
    rows = _history(db, pid, "stale-relink")
    labels = [docs.spec_label(r) for r in rows if r.status == docs.LOCKED]
    assert labels == ["1.0", "2.0", "3.0"] and len(labels) == len(set(labels))
    newest = rows[-1]
    assert newest.governing is True and newest.prd_id == original.id
    assert "rebased on the correction" in docs.body_text(newest)
    assert next(r for r in rows if r.id == live["id"]).governing is False


# ---- GRPH-3299: a draft save needs a body; unlink takes none ----


def _write_key(client, auth, name):
    return {"X-API-Key": client.post("/api/api-keys", json={"name": name},
                                     headers=auth).json()["plaintext"]}


def _refused(res):
    out = res.json()
    return "error" in out or out.get("result", {}).get("isError")


def test_mcp_put_document_refuses_a_missing_body_on_a_held_draft(client, auth, db, pid):
    """Acceptance: no body — absent, empty or whitespace-only — on a PRD that already
    holds a draft is a validation error naming the body, not a success returning the old
    draft. Nothing is stored."""
    first, locked, a, b, da, dbb = _two_prds_on_a_locked_spec(db, pid)
    before = _snap(db, pid)
    h = _write_key(client, auth, "body-held")
    args = {"project_id": pid, "kind": "system_spec", "slug": "auth-flow", "prd_id": a.id}
    for i, extra in enumerate(({}, {"body": ""}, {"body": " \n\t"})):
        res = _mcp(client, h, "put_document", {**args, **extra}, i + 1)
        assert _refused(res), res.text
        assert "body" in res.text
        db.expire_all()
        assert _snap(db, pid) == before


def test_mcp_put_document_refuses_a_missing_body_on_a_locked_spec(client, auth, db, pid):
    """Acceptance: no body on a locked spec opens no draft copied from the locked text —
    the call that used to return a fresh 1.1 is refused and the rows are unchanged."""
    first, locked = _locked_at_1_0(db, pid)
    b = prd_svc.create_prd(db, title="Change B", project_id=pid, body=BODY)
    before = _snap(db, pid)
    h = _write_key(client, auth, "body-locked")
    args = {"project_id": pid, "kind": "system_spec", "slug": "auth-flow", "prd_id": b.id}
    for i, extra in enumerate(({}, {"body": ""}, {"body": "  \n"})):
        res = _mcp(client, h, "put_document", {**args, **extra}, i + 1)
        assert _refused(res), res.text
        assert "body" in res.text
        db.expire_all()
        assert _snap(db, pid) == before


def test_mcp_put_document_refuses_a_missing_body_that_would_link_an_idea(client, auth, db, pid):
    """Acceptance: no body does not silently link an idea either. Linking without new
    text stays possible through the path the tool description names: send the current
    text, which keeps the row's id, number and text."""
    idea = _idea(db, pid, "## Flow\nkeep me")
    prd = prd_svc.create_prd(db, title="Link no text", project_id=pid, body=BODY)
    before = _snap(db, pid)
    h = _write_key(client, auth, "body-link")
    args = {"project_id": pid, "kind": "system_spec", "slug": "auth-flow", "prd_id": prd.id}
    res = _mcp(client, h, "put_document", args)
    assert _refused(res), res.text
    assert "body" in res.text
    db.expire_all()
    assert _snap(db, pid) == before  # the idea is still an idea

    entry = next(t for t in TOOLS if t["name"] == "put_document")
    assert "current text" in entry["description"]  # the description names the link path
    ok = _mcp(client, h, "put_document", {**args, "body": "## Flow\nkeep me"}, 2)
    assert not _refused(ok), ok.text
    linked = ok.json()["result"]["structuredContent"]
    assert linked["id"] == idea["id"] and linked["status"] == docs.DRAFT
    assert linked["prd_id"] == prd.id and linked["version"] == idea["version"]
    assert linked["content_hash"] == idea["content_hash"]


def test_mcp_put_document_refuses_unlink_with_a_body(client, auth, db, pid):
    """Acceptance: unlink=true with a non-empty body is refused saying the two cannot be
    combined, and nothing changes. A whitespace-only body is no body: unlink still works
    as it did in 2026.12.89."""
    first, locked, a, b, da, dbb = _two_prds_on_a_locked_spec(db, pid)
    before = _snap(db, pid)
    h = _write_key(client, auth, "body-unlink")
    args = {"project_id": pid, "kind": "system_spec", "slug": "auth-flow",
            "prd_id": a.id, "unlink": True}
    res = _mcp(client, h, "put_document", {**args, "body": "## Flow\nnew text"})
    assert _refused(res), res.text
    assert "cannot be combined" in res.text
    db.expire_all()
    assert _snap(db, pid) == before  # the draft is still a draft

    ok = _mcp(client, h, "put_document", {**args, "body": "  "}, 2)
    assert not _refused(ok), ok.text
    back = ok.json()["result"]["structuredContent"]
    assert back["id"] == da["id"] and back["status"] == docs.IDEA and back["prd_id"] is None


def test_rest_idea_save_refuses_a_missing_or_empty_body(client, auth, db, pid):
    """Acceptance: PUT /api/specs/ideas already refuses a missing body (a required field)
    and an empty or whitespace-only one (put_idea's refusal). Nothing is stored."""
    base = {"project_id": pid, "slug": "auth-flow", "title": "Auth flow"}
    missing = client.put("/api/specs/ideas", headers=auth, json=base)
    assert missing.status_code == 422
    for body in ("", " \n\t"):
        res = client.put("/api/specs/ideas", headers=auth, json={**base, "body": body})
        assert res.status_code == 422 and "body" in res.text
    assert _snap(db, pid) == []


def test_create_only_same_title_is_two_ideas_and_the_first_text_is_unchanged(client, auth, db, pid):
    """GRPH-3272: New diagram always stores a new idea. Two creates with the same title
    (and so the same slug) are two ideas; the first one's text stays as written."""
    first_body = "# New diagram\n\n```mermaid\nerDiagram\n  %% type: data-model\n  USER ||--o{ ORDER : places\n```\n"
    second_body = "# New diagram\n\n```mermaid\nflowchart TD\n  %% type: user-flow\n  A[Start] --> B[Done]\n```\n"
    payload = {"project_id": pid, "slug": "new-diagram", "title": "New diagram", "create": True}
    first = client.put("/api/specs/ideas", headers=auth, json={**payload, "body": first_body})
    second = client.put("/api/specs/ideas", headers=auth, json={**payload, "body": second_body})
    assert first.status_code == 200, first.text
    assert second.status_code == 200, second.text
    a, b = first.json(), second.json()
    assert a["slug"] == "new-diagram" and b["slug"] == "new-diagram-2"
    assert a["id"] != b["id"]
    held = client.get(f"/api/specs/documents/{a['id']}?project_id={pid}", headers=auth)
    assert held.status_code == 200, held.text
    assert "data-model" in (held.json().get("body") or "")
    assert "user-flow" not in (held.json().get("body") or "")


def test_create_only_a_locked_slug_gets_a_new_idea_and_the_lock_is_unchanged(client, auth, db, pid):
    """GRPH-3272: a title whose slug is already a locked spec still creates a new idea."""
    lock_body = "## Flow\n" + _SPEC_DIAGRAM + "already built\n\n## Rules\nmust hold"
    created = client.put("/api/specs/ideas", headers=auth, json={
        "project_id": pid, "slug": "auth-flow", "title": "Auth flow",
        "body": lock_body, "create": True,
    })
    assert created.status_code == 200, created.text
    locked = _accept(db, pid)
    assert locked["status"] == docs.LOCKED
    again = client.put("/api/specs/ideas", headers=auth, json={
        "project_id": pid, "slug": "auth-flow", "title": "Auth flow",
        "body": "# Auth flow\n\n```mermaid\nflowchart TD\n  %% type: user-flow\n  A --> B\n```\n",
        "create": True,
    })
    assert again.status_code == 200, again.text
    assert again.json()["slug"] == "auth-flow-2" and again.json()["id"] != locked["id"]
    held = client.get(f"/api/specs/documents/{locked['id']}?project_id={pid}", headers=auth)
    assert held.status_code == 200, held.text
    assert held.json()["status"] == "approved"
    assert "already built" in (held.json().get("body") or "")


def test_create_only_retries_when_another_create_took_the_slug_first(
        client, auth, db, pid, monkeypatch):
    """GRPH-3272: two people create the same title at once. The second request's free-slug
    check (and the re-check after it) answer from before the first row existed, so its
    insert breaks the unique slug. The retry then stores it as `<slug>-2`; the first idea
    is not written over and the person gets no error."""
    first_body = "# Race\n\n```mermaid\nerDiagram\n  %% type: data-model\n  USER ||--o{ ORDER : places\n```\n"
    second_body = "# Race\n\n```mermaid\nflowchart TD\n  %% type: user-flow\n  A[Start] --> B[Done]\n```\n"
    payload = {"project_id": pid, "slug": "race", "title": "Race", "create": True}
    first = client.put("/api/specs/ideas", headers=auth, json={**payload, "body": first_body})
    assert first.status_code == 200, first.text
    assert first.json()["slug"] == "race"

    # What the second request sees when both checked before either stored: `race` is free
    # during its first pass through the loop, and held from the second pass on.
    passes = []
    real_free, real_rows = docs._next_free_slug, docs._spec_rows

    def free_slug(db_, project_id, slug):
        passes.append(slug)
        return real_free(db_, project_id, slug)

    def rows(db_, project_id, slug):
        if len(passes) == 1 and slug == "race":
            return []
        return real_rows(db_, project_id, slug)

    monkeypatch.setattr(docs, "_next_free_slug", free_slug)
    monkeypatch.setattr(docs, "_spec_rows", rows)
    second = client.put("/api/specs/ideas", headers=auth, json={**payload, "body": second_body})
    monkeypatch.undo()

    assert second.status_code == 200, second.text
    assert passes == ["race", "race"]  # the refused insert was retried once
    b = second.json()
    assert b["slug"] == "race-2" and b["version"] == 1 and b["id"] != first.json()["id"]
    db.expire_all()
    held = docs._spec_rows(db, pid, "race")
    assert [r.id for r in held] == [first.json()["id"]]  # one row, the first idea
    assert docs.body_text(held[0]).strip() == first_body.strip()
    assert [docs.body_text(r).strip() for r in docs._spec_rows(db, pid, "race-2")] == [
        second_body.strip()]


def test_rest_unlink_refuses_a_body_sent_with_unlink(client, auth, db, pid):
    """Acceptance: POST /api/specs/unlink refuses a body sent with unlink (extra fields
    are forbidden), the same combination the MCP tool refuses. Nothing changes."""
    first, locked, a, b, da, dbb = _two_prds_on_a_locked_spec(db, pid)
    before = _snap(db, pid)
    res = client.post("/api/specs/unlink", headers=auth, json={
        "project_id": pid, "slug": "auth-flow", "prd_id": a.id,
        "body": "## Flow\nnew text"})
    assert res.status_code == 422, res.text
    db.expire_all()
    assert _snap(db, pid) == before


# ---- GRPH-3255: a branch or a section starts a flow; the source is never written ----

import json  # noqa: E402

from app.services import diagram_edit  # noqa: E402

MINDMAP_BODY = (
    "A map of the product.\n\n"
    "```mermaid\n"
    "mindmap\n"
    "  root((Product))\n"
    "    Sign in\n"
    "      Email\n"
    "      SSO\n"
    "    Billing\n"
    "```"
)


def _map_idea(db, pid, body=MINDMAP_BODY):
    return _idea(db, pid, body, slug="product-map", title="Product map")


def _text_of(db, doc_id):
    return docs.body_text(db.get(Document, doc_id))


def test_starting_a_user_flow_from_a_branch_cites_the_mind_map_and_its_hash_is_unchanged(db, pid):
    """Acceptance: starting a user flow from a branch makes a new idea that cites the mind
    map, and the mind map's hash is unchanged. Both are asserted."""
    idea = _map_idea(db, pid)
    created = diagram_edit.start_flow(db, project_id=pid, doc_id=idea["id"], branch="Sign in",
                                      kind="user-flow", created_by=PERSON)
    assert created["status"] == "idea" and created["prd_id"] is None
    assert created["governing"] is False and created["slug"] == "sign-in-user-flow"
    text = _text_of(db, created["id"])
    assert f"@doc:{idea['id']}" in text
    assert "%% type: user-flow" in text
    assert 'n1["Sign in"]' in text and 'n2["Email"]' in text and 'n3["SSO"]' in text
    assert "n1 --> n2" in text and "n1 --> n3" in text
    assert "Billing" not in text  # the branch, not the whole map
    token = f"@doc:{idea['id']}"
    rows = prd_svc.resolve_diagram_citations(db, pid, [token])["citations"]
    assert rows[0]["status"] == "resolved", rows
    # The new idea reads back as stored text, not an unreadable row.
    assert specs_svc.reference_view(db, pid, created["id"])["body_state"] == "stored"
    db.expire_all()
    after = _history(db, pid, "product-map")[-1]  # the current version
    assert after.id == idea["id"] and after.content_hash == idea["content_hash"]
    assert _text_of(db, after.id) == MINDMAP_BODY


def test_changing_the_mind_map_afterwards_leaves_the_new_diagram_s_text_unchanged(db, pid):
    """Acceptance: changing the mind map afterwards leaves the new diagram's text
    unchanged. The citation is a link, not a dependency."""
    idea = _map_idea(db, pid)
    created = diagram_edit.start_flow(db, project_id=pid, doc_id=idea["id"], branch="Sign in",
                                      kind="user-flow", created_by=PERSON)
    # A new idea, not the source or one of its versions: an old version's text is also
    # "unchanged", and would pass this test while no new diagram exists at all.
    assert created["id"] != idea["id"]
    assert f"@doc:{idea['id']}" in _text_of(db, created["id"])
    before = _text_of(db, created["id"])
    edited = _idea(db, pid, MINDMAP_BODY.replace("Email", "Email and password"),
                   slug="product-map", title="Product map")
    assert edited["content_hash"] != idea["content_hash"]  # the source really changed
    db.expire_all()
    assert _text_of(db, created["id"]) == before


def test_start_flow_from_a_board_section_seeds_its_notes_and_tags_the_kind(db, pid):
    scene = {"shapes": [
        {"id": "s1", "kind": "rectangle", "x": 0, "y": 0, "w": 200, "h": 100,
         "label": "Onboarding", "style": {}},
        {"id": "t1", "kind": "text", "x": 10, "y": 10, "w": 80, "h": 20,
         "label": "Welcome", "style": {}},
        {"id": "t2", "kind": "text", "x": 10, "y": 40, "w": 80, "h": 20,
         "label": "Invite", "style": {}},
        {"id": "t3", "kind": "text", "x": 300, "y": 10, "w": 80, "h": 20,
         "label": "Elsewhere", "style": {}},
        {"id": "f1", "kind": "freehand", "x": 0, "y": 0, "w": 5, "h": 5,
         "label": "", "style": {}},
    ], "arrows": []}
    board = _idea(db, pid, "A board.\n\n```sketch\n" + json.dumps(scene) + "\n```",
                  slug="onboarding-board", title="Onboarding board")
    created = diagram_edit.start_flow(db, project_id=pid, doc_id=board["id"],
                                      branch="Onboarding", kind="logic-flow", created_by=PERSON)
    text = _text_of(db, created["id"])
    assert f"@doc:{board['id']}" in text and "%% type: logic-flow" in text
    assert 'n1["Onboarding"]' in text and 'n2["Welcome"]' in text and 'n3["Invite"]' in text
    assert "n1 --> n2" in text and "n1 --> n3" in text
    assert "Elsewhere" not in text  # a note outside the section is not seeded
    arch = diagram_edit.start_flow(db, project_id=pid, doc_id=board["id"],
                                   branch="Onboarding", kind="architecture", created_by=PERSON)
    assert "%% type: architecture" in _text_of(db, arch["id"])
    db.expire_all()
    current = _history(db, pid, "onboarding-board")[-1]
    assert current.id == board["id"] and current.content_hash == board["content_hash"]


def test_start_flow_refuses_an_unknown_kind_an_empty_or_missing_branch_and_a_missing_doc(db, pid):
    idea = _map_idea(db, pid)
    with pytest.raises(errors.Validation, match="kind"):
        diagram_edit.start_flow(db, project_id=pid, doc_id=idea["id"], branch="Sign in",
                                kind="sequence", created_by=PERSON)
    with pytest.raises(errors.Validation, match="branch is empty"):
        diagram_edit.start_flow(db, project_id=pid, doc_id=idea["id"], branch="  ",
                                kind="user-flow", created_by=PERSON)
    with pytest.raises(errors.Validation, match="no mind map branch"):
        diagram_edit.start_flow(db, project_id=pid, doc_id=idea["id"], branch="Nope",
                                kind="user-flow", created_by=PERSON)
    with pytest.raises(errors.NotFound):
        diagram_edit.start_flow(db, project_id=pid, doc_id="DOC-missing", branch="Sign in",
                                kind="user-flow", created_by=PERSON)
    doubled = MINDMAP_BODY.replace("    Billing", "    Sign in")
    other = _idea(db, pid, doubled, slug="doubled-map", title="Doubled map")
    with pytest.raises(errors.Validation, match="names 2"):
        diagram_edit.start_flow(db, project_id=pid, doc_id=other["id"], branch="Sign in",
                                kind="user-flow", created_by=PERSON)


def test_start_flow_citation_is_unresolved_when_the_source_is_gone(db, pid):
    idea = _map_idea(db, pid)
    created = diagram_edit.start_flow(db, project_id=pid, doc_id=idea["id"], branch="Sign in",
                                      kind="user-flow", created_by=PERSON)
    db.delete(db.get(Document, idea["id"]))
    db.commit()
    token = f"@doc:{idea['id']}"
    rows = prd_svc.resolve_diagram_citations(db, pid, [token])["citations"]
    assert rows[0]["status"] == "unresolved", rows
    assert _text_of(db, created["id"]).count(token) == 1  # the link stays as written


def test_a_second_start_is_a_new_idea_not_a_new_version(db, pid):
    idea = _map_idea(db, pid)
    first = diagram_edit.start_flow(db, project_id=pid, doc_id=idea["id"], branch="Sign in",
                                    kind="user-flow", created_by=PERSON)
    second = diagram_edit.start_flow(db, project_id=pid, doc_id=idea["id"], branch="Sign in",
                                     kind="user-flow", created_by=PERSON)
    assert second["id"] != first["id"]
    assert second["slug"] == "sign-in-user-flow-2" and second["version"] == 1


def test_mindmap_parsers_read_the_shared_mermaid_sources():
    """One set of sources, expected labels from mermaid 13.0.0: web and server alike."""
    from pathlib import Path

    fixtures = json.loads(
        (Path(__file__).resolve().parents[2] / "web/src/lib/canvas/mindmap.fixtures.json").read_text()
    )
    for case in fixtures["cases"]:
        nodes = diagram_edit.read_mindmap(case["source"])
        got = None if nodes is None else [n["label"] for n in nodes]
        assert got == case["labels"], case["name"]


def test_mindmap_marks_are_the_styled_runs_the_web_reader_reads(monkeypatch):
    """GRPH-3332: `_mindmap_marks` mirrors the web reader's `markSpans`, styles included.
    The server keeps only the words, but a run's style decides where a line's edge
    spaces come off, so the two stay one algorithm: the shared fixtures' `marks` are
    mermaid's own styled runs, and both readers must produce them."""
    from pathlib import Path

    fixtures = json.loads(
        (Path(__file__).resolve().parents[2] / "web/src/lib/canvas/mindmap.fixtures.json").read_text()
    )
    names = (("bold", diagram_edit._BOLD), ("italic", diagram_edit._ITALIC),
             ("mono", diagram_edit._MONO), ("underline", diagram_edit._UNDERLINE),
             ("strike", diagram_edit._STRIKE), ("sub", diagram_edit._SUB),
             ("sup", diagram_edit._SUP))
    read: list[list[dict]] = []
    real = diagram_edit._mindmap_marks

    def recorded(label, markdown_string=False):
        marks = real(label, markdown_string)
        if marks is not None:
            runs = []
            for text, style in marks:
                run = {"text": text}
                for name, bit in names:
                    if style & bit:
                        run[name] = True
                runs.append(run)
            read.append(runs)
        return marks

    monkeypatch.setattr(diagram_edit, "_mindmap_marks", recorded)
    checked = 0
    for case in fixtures["cases"]:
        if "marks" not in case:
            continue
        read.clear()
        assert diagram_edit.read_mindmap(case["source"]) is not None, case["name"]
        assert read == case["marks"], case["name"]
        checked += 1
    assert checked >= 25


def test_mindmap_label_holding_a_link_or_an_image_is_not_read():
    """Mermaid draws a link in a label as a link and shortens an image's source; nothing
    here can follow one, so the map is not read rather than read with the wrong words
    (GRPH-3332). Brackets that are not a link are words."""
    def labels(line):
        nodes = diagram_edit.read_mindmap("mindmap\n  root\n    " + line)
        return None if nodes is None else [n["label"] for n in nodes]

    assert labels('id1["[docs](https://example.com)"]') is None
    assert labels("id1[\"<a href='https://example.com'>docs</a>\"]") is None
    assert labels("id1[\"<img src='https://example.com/a.png'>\"]") is None
    assert labels('id1["[x] done"]') == ["root", "[x] done"]
    assert labels('id1["<abbr>HTML</abbr>"]') == ["root", "<abbr>HTML</abbr>"]


def test_start_flow_from_a_branch_holding_an_icon_line_adds_no_box_for_it(db, pid):
    body = (
        "A map.\n\n```mermaid\n"
        "mindmap\n"
        "  root((mindmap))\n"
        "    Origins\n"
        "      Long history\n"
        "      ::icon(fa fa-book)\n"
        "      Popularisation\n"
        "```"
    )
    idea = _idea(db, pid, body, slug="origins-map", title="Origins map")
    created = diagram_edit.start_flow(db, project_id=pid, doc_id=idea["id"], branch="Origins",
                                      kind="user-flow", created_by=PERSON)
    text = _text_of(db, created["id"])
    assert 'n1["Origins"]' in text
    assert 'n2["Long history"]' in text and 'n3["Popularisation"]' in text
    assert "::icon" not in text
    db.expire_all()
    after = _history(db, pid, "origins-map")[-1]
    assert after.id == idea["id"] and after.content_hash == idea["content_hash"]


def test_start_flow_from_a_branch_with_marks_seeds_the_plain_words(db, pid):
    """Acceptance (GRPH-3332): a flow started from a branch with bold/italic marks has
    the plain words in its box labels — the marks are styling, not text."""
    body = (
        "A map.\n\n```mermaid\n"
        "mindmap\n"
        "  root((Product))\n"
        '    id1["`**Sign** in`"]\n'
        "      <b>Email</b> address\n"
        "      *SSO*\n"
        "```"
    )
    idea = _idea(db, pid, body, slug="marked-map", title="Marked map")
    created = diagram_edit.start_flow(db, project_id=pid, doc_id=idea["id"], branch="Sign in",
                                      kind="user-flow", created_by=PERSON)
    text = _text_of(db, created["id"])
    assert 'n1["Sign in"]' in text
    assert 'n2["Email address"]' in text and 'n3["SSO"]' in text
    assert "**" not in text and "<b>" not in text and "*SSO*" not in text
    assert created["slug"] == "sign-in-user-flow"
    db.expire_all()
    after = _history(db, pid, "marked-map")[-1]
    assert after.id == idea["id"] and after.content_hash == idea["content_hash"]


def test_start_flow_seeds_the_words_mermaid_draws_for_every_mark_it_reads(db, pid):
    """The second bounce's cases (GRPH-3332): `_` marks, strong/em, a backslash-escaped
    mark and a backtick span. The branch is named by the words mermaid draws, and those
    words are the seeded boxes — no underscores, tags or backslashes left in them."""
    body = (
        "A map.\n\n```mermaid\n"
        "mindmap\n"
        "  root((Product))\n"
        "    __Bold__ word\n"
        "      _it_ plain\n"
        "      <strong>Strong</strong> and <em>Em</em>\n"
        "      \\*not\\* it\n"
        "      snake_case_name\n"
        '      id1["a `code *x*` b"]\n'
        "```"
    )
    idea = _idea(db, pid, body, slug="underscore-map", title="Underscore map")
    created = diagram_edit.start_flow(db, project_id=pid, doc_id=idea["id"], branch="Bold word",
                                      kind="user-flow", created_by=PERSON)
    text = _text_of(db, created["id"])
    assert 'n1["Bold word"]' in text
    assert 'n2["it plain"]' in text
    assert 'n3["Strong and Em"]' in text
    # The escaped mark is the mark itself, with no backslash: `\not\ it` was the bug.
    assert 'n4["*not* it"]' in text
    assert 'n5["snake_case_name"]' in text
    assert 'n6["a code *x* b"]' in text
    assert "__" not in text and "_it_" not in text and "<strong>" not in text and "<em>" not in text
    assert "\\" not in text and "`" not in text.replace("```", "")
    assert created["slug"] == "bold-word-user-flow"
    db.expire_all()
    after = _history(db, pid, "underscore-map")[-1]
    assert after.id == idea["id"] and after.content_hash == idea["content_hash"]


def test_start_flow_from_overlapping_marks_seeds_the_plain_words(db, pid):
    """The words mermaid draws from overlapping delimiters, spaced HTML and a dotted
    capital I are the branch name and the seeded boxes (GRPH-3332)."""
    dotted = "\u0130"
    body = (
        "A map.\n\n```mermaid\n"
        "mindmap\n"
        "  root((Product))\n"
        "    ***Both***\n"
        "      **Bold *inner***\n"
        "      <b> Bold </b>\n"
        f"      {dotted} **bold**\n"
        "```"
    )
    idea = _idea(db, pid, body, slug="overlap-map", title="Overlap map")
    created = diagram_edit.start_flow(db, project_id=pid, doc_id=idea["id"], branch="Both",
                                      kind="user-flow", created_by=PERSON)
    text = _text_of(db, created["id"])
    assert 'n1["Both"]' in text
    assert 'n2["Bold inner"]' in text
    assert 'n3["Bold"]' in text
    assert f'n4["{dotted} bold"]' in text
    assert "***" not in text and "<b>" not in text and "*inner*" not in text and "*old*" not in text
    assert created["slug"] == "both-user-flow"


def test_rest_start_flow_round_trip(client, auth, db, pid):
    idea = _map_idea(db, pid)
    res = client.post("/api/specs/ideas/start-flow", headers=auth, json={
        "project_id": pid, "doc_id": idea["id"], "branch": "Sign in", "kind": "user-flow"})
    assert res.status_code == 200, res.text
    out = res.json()
    assert out["status"] == "idea" and out["prd_id"] is None
    assert f"@doc:{idea['id']}" in out["chunks"][0]["text"]
    bad = client.post("/api/specs/ideas/start-flow", headers=auth, json={
        "project_id": pid, "doc_id": idea["id"], "branch": "Sign in", "kind": "sequence"})
    assert bad.status_code == 422
    missing = client.post("/api/specs/ideas/start-flow", headers=auth, json={
        "project_id": pid, "doc_id": "DOC-missing", "branch": "Sign in", "kind": "user-flow"})
    assert missing.status_code == 404
    db.expire_all()
    current = _history(db, pid, "product-map")[-1]
    assert current.id == idea["id"] and current.content_hash == idea["content_hash"]


# ---- GRPH-3278: Stack snapshots ----


def _fake_map(monkeypatch, *, live="up", edges=()):
    from app.services import stack as stack_svc

    doc = {"boxes": [{"id": "api", "label": "API", "kind": "service", "liveness": live},
                     {"id": "db", "label": "DB", "kind": "database", "liveness": live}],
           "connections": [{"from": "api", "to": "db", "protocol": "sql", "label": ""}
                           for _ in edges],
           "gaps": [], "freshness": "mapped", "commit": "abc123"}
    monkeypatch.setattr(stack_svc, "export_map", lambda db, project_id, **_k: doc)


def test_stack_snapshots_store_one_version_per_architecture(db, pid, monkeypatch):
    """Unchanged map: one version. Liveness alone: none. New connection: the next."""
    _fake_map(monkeypatch)
    first = docs.snapshot_stack(db, pid, created_by=PERSON)
    again = docs.snapshot_stack(db, pid, created_by=PERSON)
    assert first["spec_version"] == "1.0" and again["id"] == first["id"]
    _fake_map(monkeypatch, live="down")
    assert docs.snapshot_stack(db, pid, created_by=PERSON)["id"] == first["id"]
    _fake_map(monkeypatch, edges=[1])
    third = docs.snapshot_stack(db, pid, created_by=PERSON)
    assert third["spec_version"] == "2.0" and third["id"] != first["id"]
    stored = list(db.scalars(select(Document).where(
        Document.project_id == pid, Document.slug == "stack")))
    assert len(stored) == 2


def test_approving_a_prd_that_cites_the_stack_map_takes_a_snapshot(db, pid, monkeypatch):
    _fake_map(monkeypatch)
    _baselined(db, pid, title="Cites stack",
               body=BODY + "\n\nRelies on @spec:stack for the topology.\n")
    rows = list(db.scalars(select(Document).where(
        Document.project_id == pid, Document.slug == "stack")))
    assert [docs.spec_label(r) for r in rows] == ["1.0"]
    _baselined(db, pid, title="Cites stack again",
               body=BODY + "\n\nAlso @spec:stack.\n")
    assert len(list(db.scalars(select(Document).where(
        Document.project_id == pid, Document.slug == "stack")))) == 1


def _stack_rows(db, pid):
    return list(db.scalars(select(Document).where(
        Document.project_id == pid, Document.slug == "stack")))


def _fleet_write_key(db):
    from app.models import ApiKey, User

    owner = db.scalars(select(User)).first()
    row = ApiKey(id="k_stack_snap", user_id=owner.id, project_id=None,
                 name="stack-snap", prefix="gb_sk_snp1", hashed_key="x",
                 scopes=["read", "write"], roles=[])
    db.add(row)
    db.commit()
    return row


def test_a_vendor_agent_coming_online_does_not_store_a_new_stack_version(db, pid):
    """Real export_map: registering a vendor agent and taking it offline stores no new version."""
    from datetime import datetime, timedelta, timezone

    from app.services import fleet as fleet_svc
    from app.services import stack as stack_svc

    first = docs.snapshot_stack(db, pid, created_by=PERSON)
    key = _fleet_write_key(db)
    agent = fleet_svc.register_agent(
        db, project_id=pid, api_key=key, label="vendor-snap",
        capabilities={"vendor": "xai"})
    db.commit()
    live = stack_svc.export_map(db, pid)
    assert any(b.get("id") == "vendor_agents" for b in live["boxes"])
    assert docs.snapshot_stack(db, pid, created_by=PERSON)["id"] == first["id"]
    agent.last_seen_at = datetime.now(timezone.utc) - timedelta(days=1)
    db.commit()
    gone = stack_svc.export_map(db, pid)
    assert not any(b.get("id") == "vendor_agents" for b in gone["boxes"])
    assert docs.snapshot_stack(db, pid, created_by=PERSON)["id"] == first["id"]
    assert len(_stack_rows(db, pid)) == 1


def test_approving_a_prd_still_lands_when_the_stack_map_cannot_be_built(db, pid, monkeypatch):
    from app.services import stack as stack_svc

    def boom(*_a, **_k):
        raise RuntimeError("map unreadable")

    monkeypatch.setattr(stack_svc, "export_map", boom)
    prd = _baselined(db, pid, title="Cites stack unreadably",
                     body=BODY + "\n\nRelies on @spec:stack.\n")
    assert prd.status == "approved"
    assert _stack_rows(db, pid) == []
    # The session is usable after the failed snapshot.
    assert docs.snapshot_stack.__name__ == "snapshot_stack"
    db.flush()


def test_snapshot_on_approval_does_not_commit_while_building_the_map(db, pid):
    from datetime import datetime, timedelta, timezone

    from app.models import Item
    from app.services import fleet as fleet_svc
    from app.services import items as items_svc

    key = _fleet_write_key(db)
    agent = fleet_svc.register_agent(
        db, project_id=pid, api_key=key, label="offline-holder",
        capabilities={"vendor": "xai"})
    item = items_svc.create_item(db, title="held by offline", project_id=pid,
                                 status="in_progress")
    row = db.get(Item, item.id)
    past = datetime.now(timezone.utc) - timedelta(days=1)
    row.claimed_by = agent.id
    row.claimed_at = past
    row.status = "in_progress"
    agent.last_seen_at = past
    db.commit()

    prd = prd_svc.create_prd(db, title="Cites stack commits", project_id=pid,
                             body=BODY + "\n\n@spec:stack\n")
    commits = []
    real = db.commit

    def counting():
        commits.append(1)
        return real()

    db.commit = counting
    try:
        docs.snapshot_for_approval(db, prd)
    finally:
        db.commit = real
    assert commits == []
    db.flush()
    assert len(_stack_rows(db, pid)) == 1
    held = db.get(Item, item.id)
    assert held.claimed_by == agent.id


def test_approving_a_prd_that_cites_the_stack_map_by_own_tag_takes_a_snapshot(db, pid, monkeypatch):
    from app.models import Project

    _fake_map(monkeypatch)
    tag = db.get(Project, pid).tag
    _baselined(db, pid, title="Cites stack by tag",
               body=BODY + f"\n\nRelies on @spec:{tag}/stack.\n")
    assert [docs.spec_label(r) for r in _stack_rows(db, pid)] == ["1.0"]


def _break_stack_map(monkeypatch):
    from app.services import stack as stack_svc

    def boom(*_a, **_k):
        raise RuntimeError("map unreadable")

    monkeypatch.setattr(stack_svc, "export_map", boom)


def test_unrefreshable_map_with_a_snapshot_records_the_last_one_as_stale(db, pid, monkeypatch):
    _fake_map(monkeypatch)
    _baselined(db, pid, title="Cites stack first",
               body=BODY + "\n\nRelies on @spec:stack.\n")
    _break_stack_map(monkeypatch)
    prd = _baselined(db, pid, title="Cites stack stale",
                     body=BODY + "\n\nAlso relies on @spec:stack.\n")
    assert prd.status == "approved"
    assert len(_stack_rows(db, pid)) == 1
    entry = [s for s in docs.specs_for_prd(db, prd.id, pid) if s["slug"] == "stack"]
    assert len(entry) == 1
    assert entry[0]["version"] == "1.0" and entry[0]["stack_state"] == "stale"


def test_unrefreshable_map_with_no_snapshot_records_that_none_was_available(db, pid, monkeypatch):
    _break_stack_map(monkeypatch)
    prd = _baselined(db, pid, title="Cites stack none",
                     body=BODY + "\n\nRelies on @spec:stack.\n")
    assert prd.status == "approved"
    entry = [s for s in docs.specs_for_prd(db, prd.id, pid) if s["slug"] == "stack"]
    assert len(entry) == 1
    assert entry[0]["version"] is None and entry[0]["stack_state"] == "none"


def test_a_refreshed_map_carries_no_stack_mark(db, pid, monkeypatch):
    _fake_map(monkeypatch)
    prd = _baselined(db, pid, title="Cites stack fresh",
                     body=BODY + "\n\nRelies on @spec:stack.\n")
    entry = [s for s in docs.specs_for_prd(db, prd.id, pid) if s["slug"] == "stack"]
    assert entry and "stack_state" not in entry[0]


def _stack_entry_after_break(db, pid, monkeypatch, cite):
    _fake_map(monkeypatch)
    _baselined(db, pid, title="Cites stack first",
               body=BODY + "\n\nRelies on @spec:stack.\n")
    _break_stack_map(monkeypatch)
    prd = _baselined(db, pid, title="Cites stack by " + cite.replace("@", "_"),
                     body=BODY + "\n\nRelies on " + cite + ".\n")
    return [s for s in docs.specs_for_prd(db, prd.id, pid) if s["slug"] == "stack"]


def test_an_exact_stack_version_is_the_snapshot_asked_for_and_is_not_marked(db, pid, monkeypatch):
    entry = _stack_entry_after_break(db, pid, monkeypatch, "@spec:stack@1.0")
    assert len(entry) == 1 and entry[0]["version"] == "1.0"
    assert "stack_state" not in entry[0]


def test_both_stack_citations_are_marked_in_either_order(db, pid, monkeypatch):
    for n, cite in enumerate(("@spec:stack@1.0 and @spec:stack", "@spec:stack and @spec:stack@1.0")):
        entry = _stack_entry_after_break(db, pid, monkeypatch, cite + " " * n)
        assert len(entry) == 1, entry
        assert entry[0]["version"] == "1.0" and entry[0]["stack_state"] == "stale"


def test_spec_stack_reads_current_map_past_the_newest_snapshot_and_versioned_reads_the_snapshot(
        db, pid, monkeypatch):
    """`stack` is the current generated map; `stack@1.0` is that saved snapshot (GRPH-3276)."""
    _fake_map(monkeypatch)
    first = docs.snapshot_stack(db, pid, created_by=PERSON)
    assert first["spec_version"] == "1.0"
    unchanged = docs.get_document(db, pid, slug="stack")
    snap_same = docs.get_document(db, pid, slug="stack@1.0")
    assert snap_same["body"] == unchanged["body"]
    assert "## Boxes" in snap_same["body"] and "## Connections" in snap_same["body"]
    _fake_map(monkeypatch, edges=[1])  # the map moves past the newest snapshot
    current = docs.get_document(db, pid, slug="stack")
    assert current["generated"] is True and current["version"] == 0
    assert "sql" in current["body"]
    snap = docs.get_document(db, pid, slug="stack@1.0")
    assert snap["id"] == first["id"] and snap["spec_version"] == "1.0"
    assert docs.get_document(db, pid, slug="stack", version="1.0")["id"] == first["id"]
    assert snap["body"] == snap_same["body"]
    assert "sql" not in snap["body"]
    assert snap["body"] != current["body"]
    with pytest.raises(errors.NotFound):
        docs.get_document(db, pid, slug="stack@9.0")


def test_versionless_spec_stack_resolves_to_the_current_map_and_versioned_to_the_snapshot(
        db, pid, monkeypatch):
    """`@spec:stack` opens the current map; `@spec:stack@1.0` opens that snapshot (GRPH-3276)."""
    from app.models import Project

    _fake_map(monkeypatch)
    none_yet = prd_svc.resolve_diagram_citations(db, pid, ["@spec:stack"])["citations"][0]
    assert none_yet["status"] == "resolved" and none_yet["spec"]["id"] == "stack"
    first = docs.snapshot_stack(db, pid, created_by=PERSON)
    _fake_map(monkeypatch, edges=[1])
    current = prd_svc.resolve_diagram_citations(db, pid, ["@spec:stack"])["citations"][0]
    assert current["status"] == "resolved" and current["spec"]["id"] == "stack"
    assert current["spec"]["id"] != first["id"]
    pinned = prd_svc.resolve_diagram_citations(db, pid, ["@spec:stack@1.0"])["citations"][0]
    assert pinned["status"] == "resolved" and pinned["spec"]["id"] == first["id"]
    missing = prd_svc.resolve_diagram_citations(db, pid, ["@spec:stack@9.0"])["citations"][0]
    assert missing["status"] == "unresolved" and missing["reason"] == "no such version"
    tag = db.get(Project, pid).tag
    linked = prd_svc.resolve_diagram_citations(db, pid, [f"@spec:{tag}/stack"])["citations"][0]
    assert linked["status"] == "resolved" and linked["spec"]["id"] == "stack"
    view = specs_svc.reference_view(db, pid, "stack")
    assert view["id"] == "stack" and view["status"] == "generated"
    assert view["body"] == docs.get_document(db, pid, slug="stack")["body"]
    snap_view = specs_svc.reference_view(db, pid, first["id"])
    assert snap_view["body"] == docs.get_document(db, pid, slug="stack@1.0")["body"]


def test_the_grill_question_source_text_includes_the_current_spec_draft(db, pid, monkeypatch):
    """GRPH-3266: the text passed to the grader holds the PRD body and the newest draft of
    every spec the PRD changes; a later save replaces the earlier one. Sabotage: drop
    `grill_specs` from the call and both asserts fail."""
    from app.services.platform import Resolved

    prd = prd_svc.create_prd(db, title="Changes auth", project_id=pid, body=BODY)
    _save_draft(db, pid, prd, "## Flow\nDRAFT-ONE-TOKEN-REFRESH")
    captured: dict = {}

    class Chat:
        model = "fake"

        def chat(self, **kwargs):
            captured.update(kwargs)
            return "- What expires the token?"

    monkeypatch.setattr(prd_svc.platform_svc, "resolve_role",
                        lambda _db, _pid, _role: Resolved("anthropic", Chat(), model="fake"))
    prd_svc.grill_questions(db, prd.id)
    assert "Use the teal accent everywhere." in captured["context"]
    assert "DRAFT-ONE-TOKEN-REFRESH" in captured["context"]

    _save_draft(db, pid, prd, "## Flow\nDRAFT-TWO-SESSION-EXPIRY", base="0.1")
    prd_svc.grill_questions(db, prd.id)
    assert "DRAFT-TWO-SESSION-EXPIRY" in captured["context"]
    assert "DRAFT-ONE-TOKEN-REFRESH" not in captured["context"]


_DRAFT_ANSWER = "The refresh token expires after thirty days of no use."


def _record_answer(db, prd, text):
    history = prd_svc.grill_history(db, prd.id, since=prd_svc.grill_window(db, prd.id))
    prd_svc.record_grill_turns(db, prd.id, history + [{"role": "user", "text": text}],
                               via="agent", actor="agent:test")


def test_an_edit_to_the_current_spec_draft_absorbs_a_grill_answer(db, pid):
    """GRPH-3266 bounce: an edit to the draft answers a grill question the same way an
    edit to the body does. Save a draft, record the answer, save the next draft holding
    that sentence: absorption and unfolded_answers both clear. The same sentence in the
    body already did. Sabotage: search only `prd.body` and both still report it missing."""
    prd = prd_svc.create_prd(db, title="Changes auth", project_id=pid, body=BODY)
    _save_draft(db, pid, prd, "## Flow\nDRAFT-ONE")
    _record_answer(db, prd, _DRAFT_ANSWER)

    behind = prd_svc.grill_absorption(db, prd.id)
    unfolded = prd_svc.unfolded_answers(db, prd)
    assert behind["absorbed"] is False and behind["answers_behind"] == 1
    assert unfolded and _DRAFT_ANSWER in unfolded[0]["missing_sentences"]

    _save_draft(db, pid, prd, f"## Flow\n{_DRAFT_ANSWER}", base="0.1")

    cleared = prd_svc.grill_absorption(db, prd.id)
    assert cleared["absorbed"] is True and cleared["answers_behind"] == 0
    assert prd_svc.unfolded_answers(db, prd) == []


def test_the_spec_version_an_approval_locked_still_absorbs_a_grill_answer(db, pid):
    """GRPH-3387: the answer was folded into the draft; approval locks that draft and the
    locked version is where it is written down, so it stays absorbed."""
    prd = prd_svc.create_prd(db, title="Changes auth", project_id=pid, body=BODY)
    _save_draft(db, pid, prd, "## Flow\nDRAFT-ONE")
    _record_answer(db, prd, _DRAFT_ANSWER)
    _save_draft(db, pid, prd, f"## Flow\n{_DRAFT_ANSWER}", base="0.1")
    assert prd_svc.grill_absorption(db, prd.id)["absorbed"] is True
    assert prd_svc.unfolded_answers(db, prd) == []

    approve(db, prd)
    db.refresh(prd)
    assert prd_svc.grill_specs(db, prd) == []
    # The approval helper records its own filler answer; only ours is under test.
    assert not any(_DRAFT_ANSWER in u["missing_sentences"]
                   for u in prd_svc.unfolded_answers(db, prd))
    assert not any(t.text == _DRAFT_ANSWER and t.seq in prd_svc.grill_absorption(
        db, prd.id)["behind_seqs"] for t in prd_svc.grill_turns(db, prd.id))


def test_text_only_in_a_version_an_earlier_approval_locked_does_not_absorb_a_new_answer(db, pid):
    """After a rebaseline the version the earlier approval locked is history: it does not
    absorb an answer recorded in the new interrogation."""
    prd = prd_svc.create_prd(db, title="Changes auth", project_id=pid, body=BODY)
    _save_draft(db, pid, prd, f"## Flow\n{_DRAFT_ANSWER}")
    approve(db, prd)
    prd_svc.request_rebaseline(db, prd, reason_type="learning",
                               reason="x", requested_by=PERSON)
    _record_answer(db, prd, _DRAFT_ANSWER)
    missing = prd_svc.unfolded_answers(db, prd)
    assert any(_DRAFT_ANSWER in u["missing_sentences"] for u in missing)
    assert prd_svc.grill_absorption(db, prd.id)["absorbed"] is False


# ---- GRPH-3267: a grill cannot finish while a spec draft cannot lock -----------------


def _holds(db, pid, prd):
    return prd_svc.completion(db, prd.id, project_id=pid)["outstanding_questions"]


def _raw_draft(db, pid, prd, body, base=""):
    return docs.put_document(db, project_id=pid, kind="system_spec", body=body,
                             title="Auth flow", slug="auth-flow", prd_id=prd.id,
                             created_by=PERSON, base=base)


def test_an_undrawable_mermaid_block_in_a_spec_draft_holds_the_grill_until_fixed(db, pid):
    """GRPH-3267: the hold names the block; a fixed draft clears it. Sabotage: drop
    `diagram_problems` from `draft_content_holds` and the first assert fails."""
    prd = prd_svc.create_prd(db, title="Bad block", project_id=pid, body=BODY)
    good = _lockable("## Flow\nv1")
    broken = good + "\n" + _mm("%% type: user-flow\nflowchart TD\n  A --> ")
    _raw_draft(db, pid, prd, good)
    _raw_draft(db, pid, prd, broken)
    held = [q for q in _holds(db, pid, prd) if "cannot be drawn" in q]
    assert held and "auth-flow" in held[0] and "block 2" in held[0]
    _raw_draft(db, pid, prd, good, base="")
    assert not [q for q in _holds(db, pid, prd) if "cannot be drawn" in q]


def test_a_mind_map_or_freeform_tag_in_a_linked_draft_holds_the_grill_until_removed(db, pid):
    prd = prd_svc.create_prd(db, title="Idea only", project_id=pid, body=BODY)
    good = _lockable("## Flow\nv1")
    _raw_draft(db, pid, prd, good)
    _raw_draft(db, pid, prd, good + "\n" + _mm(_MINDMAP))
    assert any("idea-only" in q and "block 2" in q for q in _holds(db, pid, prd))
    _raw_draft(db, pid, prd, good)
    assert not any("idea-only" in q for q in _holds(db, pid, prd))
    freeform = good.replace("%% type: user-flow", "%% type: freeform")
    assert freeform != good
    _raw_draft(db, pid, prd, freeform)
    assert any("idea-only" in q for q in _holds(db, pid, prd))
    _raw_draft(db, pid, prd, good)
    assert not any("idea-only" in q for q in _holds(db, pid, prd))


def test_a_linked_draft_with_no_rules_or_no_spec_diagram_holds_the_grill_and_says_what(db, pid):
    prd = prd_svc.create_prd(db, title="Missing", project_id=pid, body=BODY)
    _raw_draft(db, pid, prd, "## Flow\n" + _SPEC_DIAGRAM)
    held = _holds(db, pid, prd)
    assert any("no Rules section" in q for q in held)
    assert not any("no diagram" in q for q in held)
    _raw_draft(db, pid, prd, "## Flow\nprose only\n\n## Rules\nmust hold")
    held = _holds(db, pid, prd)
    assert any("no diagram that can be a spec" in q for q in held)
    assert not any("no Rules" in q for q in held)


def _resolve_grill(db, prd):
    for name in prd_svc.DIMENSIONS:
        prd_svc.set_dimension(db, prd.id, name, "resolved")


def _locked_bodies(db, pid, slug="auth-flow"):
    return [docs.body_text(r) for r in _history(db, pid, slug) if r.status == docs.LOCKED]


def test_a_spec_draft_saved_after_the_last_answer_reopens_the_grill(db, pid):
    prd = prd_svc.create_prd(db, title="Unread", project_id=pid, body=BODY)
    _save_draft(db, pid, prd, "## Flow\nDRAFT-ONE")
    _record_answer(db, prd, _DRAFT_ANSWER)
    assert not [q for q in _holds(db, pid, prd) if "saved after the last answer" in q]
    _save_draft(db, pid, prd, "## Flow\nDRAFT-TWO-UNREAD", base="0.1")
    held = [q for q in _holds(db, pid, prd) if "saved after the last answer" in q]
    assert held and "auth-flow" in held[0]
    assert prd_svc.completion(db, prd.id, project_id=pid)["complete"] is False
    _resolve_grill(db, prd)
    prd_svc.sync_status(db, prd)
    db.refresh(prd)
    assert prd.status != "approved"
    assert not any("DRAFT-TWO-UNREAD" in body for body in _locked_bodies(db, pid))


def test_a_draft_that_folds_the_answer_and_adds_text_reopens_the_grill(db, pid):
    """Folding the answer in is the normal flow; extra unread text still holds, and
    that text is not locked. Sabotage: restore the all-folded exemption and the hold
    is missing."""
    prd = prd_svc.create_prd(db, title="Folded unread", project_id=pid, body=BODY)
    _save_draft(db, pid, prd, "## Flow\nDRAFT-ONE")
    _record_answer(db, prd, _DRAFT_ANSWER)
    _save_draft(db, pid, prd, f"## Flow\n{_DRAFT_ANSWER}\nBRAND-NEW-UNREAD-RULE", base="0.1")
    held = [q for q in _holds(db, pid, prd) if "saved after the last answer" in q]
    assert held and "auth-flow" in held[0]
    _resolve_grill(db, prd)
    prd_svc.sync_status(db, prd)
    db.refresh(prd)
    assert prd.status != "approved"
    assert not any("BRAND-NEW-UNREAD-RULE" in body for body in _locked_bodies(db, pid))


def test_an_idea_linked_after_the_last_answer_reopens_the_grill(db, pid):
    """`link_spec` keeps the idea row, so created_at is older than the answer. The
    spec was not among the drafts at that answer, so it holds and is not locked."""
    _idea(db, pid, _lockable("## Flow\nIDEA NEVER READ"))
    prd = prd_svc.create_prd(db, title="Linked unread", project_id=pid, body=BODY)
    _record_answer(db, prd, _DRAFT_ANSWER)
    docs.link_spec(db, project_id=pid, slug="auth-flow", prd_id=prd.id)
    held = [q for q in _holds(db, pid, prd) if "saved after the last answer" in q]
    assert held and "auth-flow" in held[0]
    _resolve_grill(db, prd)
    prd_svc.sync_status(db, prd)
    db.refresh(prd)
    assert prd.status != "approved"
    assert not any("IDEA NEVER READ" in body for body in _locked_bodies(db, pid))


# ---- Going live (GRPH-3268, P156) -------------------------------------------------------

from app.services import items as items_svc  # noqa: E402
from tests import attest  # noqa: E402


def _prd_with_drafts(db, pid, *slugs, base=None):
    """An approved PRD that changed each slug, with no items yet."""
    prd = prd_svc.create_prd(db, title="Going live", project_id=pid, body=BODY)
    for slug in slugs:
        _save_draft(db, pid, prd, f"## Flow\nchange for {slug}", slug=slug, title=slug)
    approve(db, prd)
    return prd


def _state(db, pid, slug, label):
    db.expire_all()
    row = next(r for r in _history(db, pid, slug)
               if r.status == docs.LOCKED and docs.spec_label(r) == label)
    return row.spec_state, row.spec_flag


def _open_item(db, pid, prd, title):
    return items_svc.create_item(db, title=title, project_id=pid, prd_id=prd.id)


def test_the_last_item_done_makes_the_produced_version_live_and_one_open_does_not(db, pid):
    prd = _prd_with_drafts(db, pid, "auth-flow")
    one, two = _open_item(db, pid, prd, "one"), _open_item(db, pid, prd, "two")
    assert _state(db, pid, "auth-flow", "1.0") == ("", "")
    attest.complete(db, one.id)
    assert _state(db, pid, "auth-flow", "1.0") == ("", "")  # still approved, not live
    attest.complete(db, two.id)
    assert _state(db, pid, "auth-flow", "1.0") == ("live", "")


def test_a_prd_that_changed_two_specs_makes_both_live_on_its_last_item(db, pid):
    prd = _prd_with_drafts(db, pid, "auth-flow", "billing-flow")
    one, two = _open_item(db, pid, prd, "one"), _open_item(db, pid, prd, "two")
    attest.complete(db, one.id)
    assert _state(db, pid, "auth-flow", "1.0")[0] == ""
    assert _state(db, pid, "billing-flow", "1.0")[0] == ""
    attest.complete(db, two.id)
    assert _state(db, pid, "auth-flow", "1.0")[0] == "live"
    assert _state(db, pid, "billing-flow", "1.0")[0] == "live"


def test_a_prd_with_no_items_leaves_its_version_approved(db, pid):
    prd = _prd_with_drafts(db, pid, "auth-flow")
    # The check runs on a status change with nothing of this PRD's in the ledger.
    from app.models import Item
    ghost = Item(project_id=pid, prd_id=prd.id, status="done", title="not stored")
    docs.on_item_status(db, ghost, "in_progress")
    assert _state(db, pid, "auth-flow", "1.0") == ("", "")


def test_closing_with_deferred_work_leaves_the_version_approved_until_answered(db, pid):
    prd = _prd_with_drafts(db, pid, "auth-flow")
    item = _open_item(db, pid, prd, "only")
    prd_svc.close_prd(db, prd, dispositions=[
        {"section": sec, "disposition": "deferred", "reason": "later"}
        for sec in ("Spacing", "Tokens")], closed_by="user:u1")
    attest.complete(db, item.id)
    assert _state(db, pid, "auth-flow", "1.0") == ("", "")
    docs.answer_live(db, prd, {"auth-flow@1.0": True})
    assert _state(db, pid, "auth-flow", "1.0") == ("live", "")


def test_a_newer_version_live_first_supersedes_the_older_prd_version(db, pid):
    prd2 = _prd_with_drafts(db, pid, "auth-flow")           # 1.0 approved
    prd3 = prd_svc.create_prd(db, title="Second", project_id=pid, body=BODY)
    _save_draft(db, pid, prd3, "## Flow\nsecond change", base="1.0")
    approve(db, prd3)                                         # 2.0 approved
    assert _state(db, pid, "auth-flow", "2.0") == ("", "")
    attest.complete(db, _open_item(db, pid, prd3, "three").id)
    assert _state(db, pid, "auth-flow", "2.0")[0] == "live"
    assert _state(db, pid, "auth-flow", "1.0")[0] == "superseded"
    attest.complete(db, _open_item(db, pid, prd2, "two").id)
    assert _state(db, pid, "auth-flow", "2.0")[0] == "live"
    assert _state(db, pid, "auth-flow", "1.0")[0] == "superseded"


def test_reopening_an_item_flags_the_live_version_and_finishing_it_clears_the_flag(db, pid):
    prd = _prd_with_drafts(db, pid, "auth-flow")
    item = _open_item(db, pid, prd, "only")
    attest.complete(db, item.id)
    assert _state(db, pid, "auth-flow", "1.0") == ("live", "")
    items_svc.update_item(db, item.id, status="in_progress")
    assert _state(db, pid, "auth-flow", "1.0") == ("live", item.key)
    attest.complete(db, item.id)
    assert _state(db, pid, "auth-flow", "1.0") == ("live", "")



def test_two_reopened_items_keep_the_flag_until_both_are_done(db, pid):
    prd = _prd_with_drafts(db, pid, "auth-flow")
    a, b = _open_item(db, pid, prd, "a"), _open_item(db, pid, prd, "b")
    attest.complete(db, a.id)
    attest.complete(db, b.id)
    items_svc.update_item(db, a.id, status="in_progress")
    items_svc.update_item(db, b.id, status="in_progress")
    assert _state(db, pid, "auth-flow", "1.0") == ("live", f"{a.key},{b.key}")
    attest.complete(db, b.id)
    assert _state(db, pid, "auth-flow", "1.0") == ("live", a.key)
    attest.complete(db, a.id)
    assert _state(db, pid, "auth-flow", "1.0") == ("live", "")


def test_specs_for_prd_reports_the_produced_version_state(db, pid):
    """GRPH-3388: `live` is whether `live_version` is live. `version_state` is the
    state of the version this PRD recorded, so a later approved 2.0 is `approved`
    while 1.0 is still live, then `live` when it goes live and 1.0 is `superseded`."""
    prd = _prd_with_drafts(db, pid, "auth-flow")
    first = next(e for e in docs.specs_for_prd(db, prd.id, pid) if e["slug"] == "auth-flow")
    assert first["version"] == "1.0" and first["version_state"] == "approved"
    attest.complete(db, _open_item(db, pid, prd, "one").id)
    first = next(e for e in docs.specs_for_prd(db, prd.id, pid) if e["slug"] == "auth-flow")
    assert first["version_state"] == "live" and first["live"] is True

    prd2 = prd_svc.create_prd(db, title="Next", project_id=pid, body=BODY)
    _save_draft(db, pid, prd2, "## Flow\nnext", base="1.0")
    approve(db, prd2)
    second = next(e for e in docs.specs_for_prd(db, prd2.id, pid) if e["slug"] == "auth-flow")
    assert second["version"] == "2.0" and second["live_version"] == "1.0"
    assert second["live"] is True and second["version_state"] == "approved"
    first = next(e for e in docs.specs_for_prd(db, prd.id, pid) if e["slug"] == "auth-flow")
    assert first["version_state"] == "live"

    attest.complete(db, _open_item(db, pid, prd2, "two").id)
    second = next(e for e in docs.specs_for_prd(db, prd2.id, pid) if e["slug"] == "auth-flow")
    first = next(e for e in docs.specs_for_prd(db, prd.id, pid) if e["slug"] == "auth-flow")
    assert second["version_state"] == "live"
    assert first["version_state"] == "superseded"


def test_no_version_named_reads_the_live_one_not_a_newer_approved_one(db, pid):
    prd = _prd_with_drafts(db, pid, "auth-flow")
    attest.complete(db, _open_item(db, pid, prd, "one").id)           # 1.0 live
    prd2 = prd_svc.create_prd(db, title="Next", project_id=pid, body=BODY)
    _save_draft(db, pid, prd2, "## Flow\nnext", base="1.0")
    approve(db, prd2)                                                   # 2.0 approved
    _open_item(db, pid, prd2, "open")
    rows = docs._spec_rows(db, pid, "auth-flow")
    hit, is_live = docs.live_or_newest(rows)
    assert docs.spec_label(hit) == "1.0" and is_live
    entry = next(e for e in docs.specs_for_prd(db, prd2.id, pid))
    assert entry["live_version"] == "1.0" and entry["live"] is True


def test_with_nothing_live_the_newest_approved_is_read_marked_not_live(db, pid):
    _prd_with_drafts(db, pid, "auth-flow")
    hit, is_live = docs.live_or_newest(docs._spec_rows(db, pid, "auth-flow"))
    assert docs.spec_label(hit) == "1.0" and is_live is False


def test_bouncing_a_done_item_flags_the_live_version(db, pid):
    from app.services import fleet as fleet_svc
    prd = _prd_with_drafts(db, pid, "auth-flow")
    item = _open_item(db, pid, prd, "only")
    attest.complete(db, item.id)
    assert _state(db, pid, "auth-flow", "1.0") == ("live", "")
    row = db.get(Item, item.id)
    row.evidence = items_svc.append_evidence(row.evidence, [{
        "kind": "url", "detail": "draft PR opened by gbfleet for gb/x", "url": "https://x/1"}])
    db.commit()
    fleet_svc.bounce(db, item_id=item.id, agent_id="rev", reason="merge failed")
    assert _state(db, pid, "auth-flow", "1.0") == ("live", item.key)


def _defer_every_section(db, prd):
    return [{"section": s, "disposition": "deferred", "reason": "later"}
            for s in prd_svc.dropped_intent(db, prd)]


def test_close_over_http_answers_whether_the_version_is_live(client, auth, db, pid):
    prd = _prd_with_drafts(db, pid, "auth-flow")
    _open_item(db, pid, prd, "one")
    res = client.post(f"/api/prds/{prd.id}/close", headers=auth, json={
        "dispositions": _defer_every_section(db, prd), "spec_live": {"auth-flow@1.0": True}})
    assert res.status_code == 200, res.text
    assert _state(db, pid, "auth-flow", "1.0")[0] == "live"


def test_a_person_answers_later_and_an_unknown_name_is_refused(client, auth, db, pid):
    prd = _prd_with_drafts(db, pid, "auth-flow")
    _open_item(db, pid, prd, "one")
    res = client.post(f"/api/prds/{prd.id}/close", headers=auth,
                      json={"dispositions": _defer_every_section(db, prd)})
    assert res.status_code == 200, res.text
    assert _state(db, pid, "auth-flow", "1.0")[0] == ""
    bad = client.post(f"/api/prds/{prd.id}/spec-live", headers=auth,
                      json={"answers": {"auth-flow@9.0": True}})
    assert bad.status_code == 422 and _state(db, pid, "auth-flow", "1.0")[0] == ""
    ok = client.post(f"/api/prds/{prd.id}/spec-live", headers=auth,
                     json={"answers": {"auth-flow@1.0": True}})
    assert ok.status_code == 200, ok.text
    assert _state(db, pid, "auth-flow", "1.0")[0] == "live"


def test_an_unknown_name_at_close_leaves_the_prd_open(client, auth, db, pid):
    prd = _prd_with_drafts(db, pid, "auth-flow")
    res = client.post(f"/api/prds/{prd.id}/close", headers=auth, json={
        "dispositions": _defer_every_section(db, prd), "spec_live": {"auth-flow@9.0": True}})
    assert res.status_code == 409
    db.refresh(prd)
    assert prd.status == "approved" and prd.close_record is None


def test_an_answer_for_a_prd_that_is_not_closed_with_deferred_work_is_refused(client, auth, db, pid):
    prd = _prd_with_drafts(db, pid, "auth-flow")
    _open_item(db, pid, prd, "backlog")
    res = client.post(f"/api/prds/{prd.id}/spec-live", headers=auth,
                      json={"answers": {"auth-flow@1.0": True}})
    assert res.status_code == 409 and "no deferred work" in res.text
    assert _state(db, pid, "auth-flow", "1.0")[0] == ""
    # Closing with nothing deferred (all delivered) takes no answer either.
    res = client.post(f"/api/prds/{prd.id}/close", headers=auth, json={
        "dispositions": _defer_every_section(db, prd), "spec_live": {"auth-flow@1.0": True}})
    assert res.status_code == 200 and _state(db, pid, "auth-flow", "1.0")[0] == "live"


def test_answering_no_for_a_live_version_is_refused_and_an_agent_key_cannot_answer(
        client, auth, db, pid):
    prd = _prd_with_drafts(db, pid, "auth-flow")
    attest.complete(db, _open_item(db, pid, prd, "one").id)
    assert _state(db, pid, "auth-flow", "1.0")[0] == "live"
    with pytest.raises(errors.Validation, match="already live"):
        docs.check_live_answers(db, prd, {"auth-flow@1.0": False},
                                dispositions=[{"disposition": "deferred"}])
    res = client.post(f"/api/prds/{prd.id}/spec-live", json={"answers": {}})
    assert res.status_code == 401


# ---- GRPH-3265 (PRD-156): specs and PRDs, remainder ----


def test_an_idea_holding_only_a_mind_map_is_saved_and_cited_but_not_linked_or_accepted(db, pid):
    """Acceptance: saved, cited, and refused a link and an acceptance, naming the block and
    `mindmap`."""
    from app.services import prds as prds_svc

    body = "## Flow\n" + _mm(_MINDMAP)
    saved = _idea(db, pid, body, slug="mind-only")
    assert saved["status"] == docs.IDEA
    token = f"@doc:{saved['id']}"
    cites = prds_svc.resolve_diagram_citations(db, pid, [token])["citations"]
    assert cites and cites[0]["status"] == "resolved", cites
    assert cites[0]["label"] == "idea"
    # `@spec:` names a locked version. This idea has none, so the token is unresolved.
    spec_cites = prds_svc.resolve_diagram_citations(db, pid, ["@spec:mind-only"])["citations"]
    assert spec_cites and spec_cites[0]["status"] == "unresolved"
    prd = prd_svc.create_prd(db, title="Mind link", project_id=pid, body=BODY)
    with pytest.raises(errors.Validation, match=r"block 1 \(mindmap\)"):
        docs.link_spec(db, project_id=pid, slug="mind-only", prd_id=prd.id)
    with pytest.raises(errors.Validation, match=r"block 1 \(mindmap\)"):
        _accept(db, pid, slug="mind-only")
    db.expire_all()
    assert [r.status for r in _history(db, pid, "mind-only")] == [docs.IDEA]


def test_doc_citation_labels_an_idea_a_draft_and_a_locked_version(client, auth, db, pid):
    """`@doc:` labels an idea as an idea; a draft and a locked version carry their own
    state, never `idea` (GRPH-3265)."""
    from app.services import prds as prds_svc

    idea = _idea(db, pid, _lockable("## Flow\ncite statuses"), slug="cite-status", raw=True)
    idea_token = f"@doc:{idea['id']}"
    idea_row = prds_svc.resolve_diagram_citations(db, pid, [idea_token])["citations"][0]
    assert idea_row["status"] == "resolved" and idea_row["label"] == "idea"
    idea_http = client.post("/api/documents/citations/resolve", headers=auth,
                            json={"project_id": pid, "citations": [idea_token]})
    assert idea_http.status_code == 200, idea_http.text
    assert idea_http.json()["citations"][0]["label"] == "idea"

    prd = prd_svc.create_prd(db, title="Cite statuses", project_id=pid, body=BODY)
    draft = docs.link_spec(db, project_id=pid, slug="cite-status", prd_id=prd.id)
    assert draft["status"] == docs.DRAFT
    draft_token = f"@doc:{draft['id']}"
    draft_row = prds_svc.resolve_diagram_citations(db, pid, [draft_token])["citations"][0]
    assert draft_row["status"] == "resolved" and draft_row["label"] == "draft"
    assert draft_row["label"] != "idea"
    draft_http = client.post("/api/documents/citations/resolve", headers=auth,
                             json={"project_id": pid, "citations": [draft_token]})
    assert draft_http.status_code == 200, draft_http.text
    assert draft_http.json()["citations"][0]["label"] == "draft"

    approve(db, prd)
    locked = [r for r in _history(db, pid, "cite-status") if r.status == docs.LOCKED][-1]
    locked_token = f"@doc:{locked.id}"
    locked_row = prds_svc.resolve_diagram_citations(db, pid, [locked_token])["citations"][0]
    assert locked_row["status"] == "resolved"
    assert locked_row["label"] in ("approved", "live", "superseded")
    assert locked_row["label"] != "idea"
    locked_http = client.post("/api/documents/citations/resolve", headers=auth,
                              json={"project_id": pid, "citations": [locked_token]})
    assert locked_http.status_code == 200, locked_http.text
    assert locked_http.json()["citations"][0]["label"] == locked_row["label"]


def _drawing_block(family: str, tag: str) -> str:
    """One diagram block of `family`, tagged `tag`. Samples cover every family in
    `diagrams.SPEC_DRAWINGS`; a family added later with no sample fails the walk."""
    import json

    samples = {
        "flowchart": "flowchart LR\n  A-->B\n",
        "journey": "journey\n  title t\n  section s\n    a: 5: Me\n",
        "sequence": "sequenceDiagram\n  A->>B: hi\n",
        "state": "stateDiagram-v2\n  [*] --> A\n",
        "er": "erDiagram\n  A ||--o{ B : has\n",
        "class": "classDiagram\n  class A\n",
        "architecture": "architecture-beta\n  service a(server)[A]\n",
        "c4": "C4Context\n  Person(a, \"A\")\n",
        "mindmap": _MINDMAP,
        "gantt": "gantt\n  title t\n  section s\n  a :a1, 2026-01-01, 1d\n",
        "pie": "pie\n  title t\n  \"A\" : 1\n",
    }
    if family == "sketch":
        scene = {"shapes": [{"id": "s1", "kind": "rectangle", "x": 0, "y": 0,
                             "w": 10, "h": 10, "label": "A", "style": {}}],
                 "arrows": []}
        return "```sketch\n" + json.dumps(scene) + "\n```\n"
    inner = samples.get(family, f"{family}\n")
    return _mm(f"%% type: {tag}\n" + inner)


def test_every_spec_type_links_in_its_drawings_and_is_refused_in_every_other(db, pid):
    """Acceptance: walks the server's own lists of types and drawings, and links."""
    from app.services import diagrams as dg

    drawings = dg.SPEC_DRAWINGS
    assert {"gantt", "pie", "sketch", "mindmap"} <= drawings
    assert drawings >= {f for allowed in dg._TYPE_DRAWINGS.values() for f in allowed}
    prd = prd_svc.create_prd(db, title="Type walk", project_id=pid, body=BODY)
    for tag in sorted(dg.SPEC_TYPE_TAGS):
        allowed = dg._TYPE_DRAWINGS[tag]
        for fam in sorted(drawings):
            slug = f"{tag}-{fam}"
            body = "## Flow\n" + _drawing_block(fam, tag)
            _idea(db, pid, body, slug=slug, raw=True)
            if fam in allowed:
                linked = docs.link_spec(db, project_id=pid, slug=slug, prd_id=prd.id)
                assert linked["status"] == docs.DRAFT, (tag, fam, linked)
            else:
                with pytest.raises(errors.Validation):
                    docs.link_spec(db, project_id=pid, slug=slug, prd_id=prd.id)


def test_changing_only_the_tag_of_a_draft_stores_a_minor_and_a_locked_tag_cannot_change(db, pid):
    from tests.prd_approve import approve

    prd = prd_svc.create_prd(db, title="Tag only", project_id=pid, body=BODY)
    one = _lockable("## Flow\nv1")
    first = docs.put_document(db, project_id=pid, kind="system_spec", body=one, title="Flow",
                              slug="tag-only", prd_id=prd.id, created_by=PERSON)
    other = one.replace("%% type: user-flow", "%% type: logic-flow")
    assert other != one
    second = docs.put_document(db, project_id=pid, kind="system_spec", body=other, title="Flow",
                               slug="tag-only", prd_id=prd.id, created_by=PERSON,
                               base=first["spec_version"])
    assert second["spec_version"] != first["spec_version"] and second["status"] == docs.DRAFT
    approve(db, prd)
    locked = [r for r in _history(db, pid, "tag-only") if r.status == docs.LOCKED][-1]
    before = docs.body_text(locked)
    with pytest.raises(errors.Validation):
        docs.put_document(db, project_id=pid, kind="system_spec",
                          body=before.replace("logic-flow", "user-flow"), title="Flow",
                          slug="tag-only", prd_id=prd.id, created_by=PERSON,
                          base=docs.spec_label(locked))
    db.expire_all()
    assert docs.body_text(
        [r for r in _history(db, pid, "tag-only") if r.status == docs.LOCKED][-1]) == before


def test_a_person_and_an_agent_key_can_each_set_the_type_of_an_idea(db, pid):
    for who, slug in ((PERSON, "typed-by-person"), ("key:agent", "typed-by-agent")):
        _idea(db, pid, "## Flow\n" + _mm(_FLOW), slug=slug, by=who)
        typed = _idea(db, pid, "## Flow\n" + _mm("%% type: auth-flow\n" + _FLOW),
                      slug=slug, by=who)
        assert typed["status"] == docs.IDEA
        assert "type: auth-flow" in docs.body_text(_history(db, pid, slug)[-1])
        assert all(r.status == docs.IDEA for r in _history(db, pid, slug))


def test_a_prd_that_is_behind_can_still_have_its_items_claimed_and_completed(db, pid):
    prd2 = _prd_with_drafts(db, pid, "auth-flow")
    prd3 = prd_svc.create_prd(db, title="Second", project_id=pid, body=BODY)
    _save_draft(db, pid, prd3, "## Flow\nsecond change", base="1.0")
    approve(db, prd3)
    attest.complete(db, _open_item(db, pid, prd3, "three").id)
    assert _state(db, pid, "auth-flow", "1.0")[0] == "superseded"  # prd2 is behind
    item = _open_item(db, pid, prd2, "late")
    items_svc.update_item(db, item.id, status="next")
    claimed = items_svc.claim_item(db, item.id, "agent-late")
    assert claimed is not None and claimed.status == "in_progress"
    attest.complete(db, item.id)
    db.expire_all()
    assert db.get(Item, item.id).status == "done"


# ---- GRPH-3271: the Diagrams tab reads specs and diagram_type from the library ----


def _library(client, auth, pid):
    r = client.get("/api/specs/library", params={"project_id": pid}, headers=auth)
    assert r.status_code == 200, r.text
    return r.json()


def test_library_lists_a_live_spec_with_a_newer_approved_version(client, auth, db, pid):
    """1.0 live and 2.0 approved: `live` is 1.0, `newer` holds 2.0 as approved."""
    prd = _prd_with_drafts(db, pid, "auth-flow")
    attest.complete(db, _open_item(db, pid, prd, "ship").id)
    prd2 = prd_svc.create_prd(db, title="Second", project_id=pid, body=BODY)
    _save_draft(db, pid, prd2, "## Flow\nsecond change", base="1.0")
    approve(db, prd2)

    out = _library(client, auth, pid)
    row = next(s for s in out["specs"] if s["slug"] == "auth-flow")
    live = next(r for r in _history(db, pid, "auth-flow")
                if r.status == docs.LOCKED and docs.spec_label(r) == "1.0")
    approved = next(r for r in _history(db, pid, "auth-flow")
                    if r.status == docs.LOCKED and docs.spec_label(r) == "2.0")
    assert row["kind"] == "system_spec" and row["title"]
    assert row["diagram_type"] == "user-flow"
    assert row["live"] == {"id": live.id, "spec_version": "1.0",
                           "content_hash": live.content_hash}
    assert row["newer"] == [{"id": approved.id, "spec_version": "2.0", "status": "approved"}]
    assert "auth-flow" not in {i["slug"] for i in out["ideas"]}


def test_library_lists_a_spec_with_nothing_live_yet(client, auth, db, pid):
    """Approved and not live: `live` is null and the approved version is in `newer`."""
    _prd_with_drafts(db, pid, "auth-flow")
    out = _library(client, auth, pid)
    row = next(s for s in out["specs"] if s["slug"] == "auth-flow")
    locked = next(r for r in _history(db, pid, "auth-flow")
                  if r.status == docs.LOCKED and docs.spec_label(r) == "1.0")
    assert row["live"] is None
    assert row["newer"] == [{"id": locked.id, "spec_version": "1.0", "status": "approved"}]
    assert row["diagram_type"] == "user-flow"


_SKETCH = "```sketch\n" + json.dumps({"shapes": [
    {"id": "s1", "kind": "rectangle", "x": 0, "y": 0, "w": 10, "h": 10, "label": "A",
     "style": {}}], "arrows": []}) + "\n```\n"


def test_library_idea_carries_its_diagram_type(client, auth, db, pid):
    """An idea's type comes from the drawing first: a mind map is mind-map with a tag,
    with no tag and with the wrong tag; a sketch is freeform; any other drawing is its
    known tag, and freeform with none. An idea-only slug is not a spec."""
    ideas = {
        "tagged": _mm("%% type: mind-map\n" + _MINDMAP),
        "untagged": _mm(_MINDMAP),
        "mistagged": _mm("%% type: auth-flow\n" + _MINDMAP),
        "board": _SKETCH,
        "flow": _mm("%% type: user-flow\n" + _FLOW),
        "bare-flow": _mm(_FLOW),
        "odd-tag": _mm("%% type: wombat\n" + _FLOW),
    }
    for slug, block in ideas.items():
        _idea(db, pid, "## Flow\n" + block, slug=slug, title=slug, raw=True)
    _idea(db, pid, "## Notes\nno diagram here", slug="plain", title="Plain", raw=True)

    out = _library(client, auth, pid)
    assert {i["slug"]: i["diagram_type"] for i in out["ideas"]} == {
        "tagged": "mind-map", "untagged": "mind-map", "mistagged": "mind-map",
        "board": "freeform", "flow": "user-flow", "bare-flow": "freeform",
        "odd-tag": "freeform", "plain": "freeform",
    }
    assert {s["slug"] for s in out["specs"]}.isdisjoint({*ideas, "plain"})


def test_library_idea_lists_every_diagram_type_it_holds(client, auth, db, pid):
    """GRPH-3398: the type filter matches any diagram in the document, so the reply names
    each distinct type once; the row's main type is unchanged."""
    flow = _mm("%% type: user-flow\n" + _FLOW)
    logic = _mm("%% type: logic-flow\n" + _FLOW)
    _idea(db, pid, "## Flows\n" + flow + logic + flow, slug="two", title="Two", raw=True)
    _idea(db, pid, "## Flow\n" + flow, slug="one", title="One", raw=True)
    _idea(db, pid, "## Notes\nnone", slug="plain", title="Plain", raw=True)

    got = {i["slug"]: i for i in _library(client, auth, pid)["ideas"]}
    assert got["two"]["diagram_types"] == ["user-flow", "logic-flow"]
    assert got["two"]["diagram_type"] == "user-flow"
    assert got["one"]["diagram_types"] == ["user-flow"]
    assert got["plain"]["diagram_types"] == ["freeform"]


def test_diagram_type_of_a_document_with_several_diagrams():
    """One type per document: the first block that can be a spec, else the first block
    that is not freeform, else freeform. Always a known type."""
    from app.services import diagrams

    flow = _mm("%% type: user-flow\n" + _FLOW)
    auth_flow = _mm("%% type: auth-flow\n" + _FLOW)
    mind = _mm(_MINDMAP)
    misfit = _mm("%% type: data-model\n" + _FLOW)  # a known tag on a drawing it does not fit
    cases = [
        (mind + flow, "user-flow"),          # the spec diagram wins over a mind map above it
        (_SKETCH + flow + auth_flow, "user-flow"),  # the first spec diagram of two
        (_SKETCH + mind + misfit, "mind-map"),      # no spec diagram: first non-freeform block
        (misfit + mind, "data-model"),
        (_SKETCH + _mm(_FLOW), "freeform"),
        ("## Notes\nno diagram", "freeform"),
        ("", "freeform"),
        (None, "freeform"),
    ]
    for body, want in cases:
        got = diagrams.diagram_type(body)
        assert got == want, (body, got)
        assert got in diagrams.ALL_TYPE_TAGS


def test_library_lists_one_draft_for_a_prd_that_saved_four_times(client, auth, db, pid):
    """A PRD has one current draft, its newest save: four saves on a live 1.0 are one
    entry in `newer`, the last one."""
    prd = _prd_with_drafts(db, pid, "auth-flow")
    attest.complete(db, _open_item(db, pid, prd, "ship").id)
    editing = prd_svc.create_prd(db, title="Editing", project_id=pid, body=BODY)
    saves = [_save_draft(db, pid, editing, f"## Flow\nsave {n}") for n in range(1, 5)]
    assert [s["spec_version"] for s in saves] == ["1.1", "1.2", "1.3", "1.4"]

    row = next(s for s in _library(client, auth, pid)["specs"] if s["slug"] == "auth-flow")
    assert row["live"]["spec_version"] == "1.0"
    assert row["newer"] == [{"id": saves[-1]["id"], "spec_version": "1.4", "status": "draft"}]


def test_library_lists_a_draft_for_each_of_two_prds_on_one_spec(client, auth, db, pid):
    """Two PRDs drafting the same spec are two entries, each PRD's newest save."""
    first, locked, a, b, da, dbb = _two_prds_on_a_locked_spec(db, pid)
    again = _save_draft(db, pid, a, "## Flow\nAAA again")
    assert (da["spec_version"], dbb["spec_version"], again["spec_version"]) == (
        "1.1", "1.2", "1.3")

    row = next(s for s in _library(client, auth, pid)["specs"] if s["slug"] == "auth-flow")
    assert row["live"] is None
    assert row["newer"] == [
        {"id": locked.id, "spec_version": "1.0", "status": "approved"},
        {"id": dbb["id"], "spec_version": "1.2", "status": "draft"},
        {"id": again["id"], "spec_version": "1.3", "status": "draft"},
    ]


def test_library_lists_a_draft_only_slug_as_a_spec_not_an_idea(client, auth, db, pid):
    """A PRD draft with no locked version is listed under specs with live null, not twice."""
    prd = prd_svc.create_prd(db, title="Draft only", project_id=pid, body=BODY)
    draft = _save_draft(db, pid, prd, "## Flow\nstill drafting")

    out = _library(client, auth, pid)
    row = next(s for s in out["specs"] if s["slug"] == "auth-flow")
    assert row["live"] is None
    assert row["newer"] == [{"id": draft["id"], "spec_version": draft["spec_version"],
                             "status": "draft"}]
    assert "auth-flow" not in {i["slug"] for i in out["ideas"]}


def test_prd_facts_lists_a_live_draft_before_approval(client, auth, db, pid):
    """GRPH-3273: a saved draft is on GET /specs/prds/{id} as `drafts`. `specs` stays
    the approval record, so it is empty until the PRD is approved."""
    prd = prd_svc.create_prd(db, title="Draft holder", project_id=pid, body=BODY)
    draft = _save_draft(db, pid, prd, "## Flow\nv1")
    facts = client.get(f"/api/specs/prds/{prd.id}", params={"project_id": pid}, headers=auth)
    assert facts.status_code == 200, facts.text
    out = facts.json()
    assert out["specs"] == []
    assert len(out["drafts"]) == 1
    row = out["drafts"][0]
    assert row["id"] == draft["id"] and row["slug"] == "auth-flow"
    assert row["spec_version"] == draft["spec_version"]


def test_prd_facts_names_the_document_id_of_a_recorded_version(client, auth, db, pid):
    """A superseded version is in neither library `live` nor `newer`; the facts carry its id."""
    first, locked = _locked_at_1_0(db, pid)
    second = prd_svc.create_prd(db, title="Next", project_id=pid, body=BODY)
    _save_draft(db, pid, second, "## Flow\nv2", base="1.0")
    approve(db, second)
    rest = client.get(f"/api/specs/prds/{first.id}", params={"project_id": pid}, headers=auth).json()
    row = rest["specs"][0]
    assert row["version"] == "1.0" and row["id"] == locked.id
    view = client.get(f"/api/specs/documents/{locked.id}", params={"project_id": pid}, headers=auth).json()
    assert view["version_state"] in ("approved", "live", "superseded")


def test_rest_link_and_draft_save_as_the_person(client, auth, db, pid):
    """POST /specs/link turns an idea into a draft; PUT /specs/drafts saves the next version."""
    idea = _idea(db, pid, "## Flow\nv1")
    prd = prd_svc.create_prd(db, title="Link it", project_id=pid, body=BODY)
    linked = client.post("/api/specs/link", headers=auth, json={
        "project_id": pid, "slug": "auth-flow", "prd_id": prd.id})
    assert linked.status_code == 200, linked.text
    assert linked.json()["status"] == docs.DRAFT and linked.json()["prd_id"] == prd.id
    saved = client.put("/api/specs/drafts", headers=auth, json={
        "project_id": pid, "slug": "auth-flow", "title": "Auth flow",
        "body": _lockable("## Flow\nv2"), "prd_id": prd.id, "base": idea["spec_version"]})
    assert saved.status_code == 200, saved.text
    assert saved.json()["status"] == docs.DRAFT
    extra = client.post("/api/specs/link", headers=auth, json={
        "project_id": pid, "slug": "auth-flow", "prd_id": prd.id, "body": "no"})
    assert extra.status_code == 422


def test_document_read_carries_slug_prd_id_version_state_and_spec_version(client, auth, db, pid):
    """The page's draft editors, link and accept all need `slug` on the document read."""
    idea = _idea(db, pid, "## Flow\nv1")
    idea_view = client.get(f"/api/specs/documents/{idea['id']}",
                           params={"project_id": pid}, headers=auth)
    assert idea_view.status_code == 200, idea_view.text
    got = idea_view.json()
    assert got["slug"] == "auth-flow" and got["prd_id"] is None
    assert got["version_state"] == "idea" and got["spec_version"] == idea["spec_version"]
    prd = prd_svc.create_prd(db, title="Draft holder", project_id=pid, body=BODY)
    draft = _save_draft(db, pid, prd, "## Flow\nv2")
    draft_view = client.get(f"/api/specs/documents/{draft['id']}",
                            params={"project_id": pid}, headers=auth).json()
    assert draft_view["slug"] == "auth-flow" and draft_view["prd_id"] == prd.id
    assert draft_view["version_state"] == "draft"
    assert draft_view["spec_version"] == draft["spec_version"]
    assert all("prd_id" in h and "version_state" in h for h in draft_view["history"])


def test_a_prds_own_draft_is_named_when_another_prd_holds_a_newer_row(db, pid):
    """PRD A holds 1.1 and PRD B holds 1.2 on locked 1.0. A's 1.1 is still A's draft."""
    _locked_at_1_0(db, pid)
    a = prd_svc.create_prd(db, title="Change A", project_id=pid, body=BODY)
    b = prd_svc.create_prd(db, title="Change B", project_id=pid, body=BODY)
    da = _save_draft(db, pid, a, "## Flow\nAAA", base="1.0")
    db_ = _save_draft(db, pid, b, "## Flow\nBBB", base="1.0")
    assert da["spec_version"] == "1.1" and db_["spec_version"] == "1.2"
    view = specs_svc.reference_view(db, pid, da["id"])
    mine = [h for h in view["history"] if h.get("prd_id") == a.id and h["status"] == docs.DRAFT]
    assert mine[-1]["id"] == da["id"]
    assert view["history"][-1]["id"] == db_["id"]


def test_prd_facts_returns_no_id_when_the_linked_project_cannot_be_read(client, auth, db, pid):
    """A gone link must not look the other project's locked row up and return its id."""
    from app.models import PrdSpec, Project

    other = "gone-home"
    db.add(Project(id=other, name="Gone home", tag="GONE",
                   org_id=db.get(Project, pid).org_id))
    db.commit()
    _idea(db, other, "## Flow\nv1", slug="remote-auth")
    remote_prd = prd_svc.create_prd(db, title="Remote lock", project_id=other, body=BODY)
    docs.link_spec(db, project_id=other, slug="remote-auth", prd_id=remote_prd.id)
    approve(db, remote_prd)
    remote = _history(db, other, "remote-auth")[-1]
    local = prd_svc.create_prd(db, title="Relies remotely", project_id=pid, body=BODY)
    db.add(PrdSpec(id="pin-gone-link", project_id=pid, prd_id=local.id, slug="remote-auth",
                   relies_on="1.0", produces="", settled_version=0, spec_project=other))
    db.commit()
    facts = client.get(f"/api/specs/prds/{local.id}", params={"project_id": pid}, headers=auth)
    assert facts.status_code == 200, facts.text
    row = next(s for s in facts.json()["specs"] if s["slug"] == "remote-auth")
    assert row["project"] == other and row["id"] is None
    assert docs.spec_document_id(db, other, "remote-auth", "1.0") == remote.id


@pytest.mark.parametrize("sep", ["\n\n", "\n\n\n", "\n  \n", "\n\t\n\n"])
def test_a_section_over_the_embed_limit_reads_back_equal_to_the_saved_body(db, pid, sep):
    """GRPH-3393: a long section is split for search but `body_text` rebuilds the saved text:
    each heading once, and a long diagram block unbroken."""
    para = "word " * 300  # 1500 chars; five of them are over embed_max_chars
    prose = sep.join(f"p{i} {para.strip()}" for i in range(5))
    sketch = '{"shapes":[' + ",".join('{"id":"s%d"}' % i for i in range(900)) + "]}"
    # A hard cut at 5000 can land on a run of spaces; those characters must survive.
    pad = ("x" * 5000) + (" " * 5000) + "y\n\n"
    assert len(prose) > 5000 and len(sketch) > 5000
    assert "".join(j + p for j, p in docs._split_pieces(pad[:-2], 5000)) == pad[:-2]
    body = f"## Big\n{prose}\n\n## Flow\n{pad}```sketch\n{sketch}\n```\n\n## Tail\nshort"
    saved = docs.put_document(db, project_id=pid, kind="reference", title="Big", body=body, prd_id=None,
                              created_by=KEY)
    row = db.scalars(select(Document).where(Document.id == saved["id"])).one()
    assert len(row.chunks) > 3  # still split for search
    out = docs.body_text(row)
    assert out == body
    assert out.count("## Big") == 1 and out.count("## Flow") == 1


_AS_WRITTEN = [
    "## Rules\n- Pay once.\n\n## Flow\n\n" + _SPEC_DIAGRAM + "\n",
    "## Rules\n- Pay once.\n## Flow\ntext\n## Notes\nmore",
    "# Title\n\nintro\n\n## Rules\n\n- Pay once.\n\n### Detail\n\nnested\n\n## Flow\n\nx",
    "## Rules\n\n- Pay once.\n\n\n## Flow\n\nx\n\n",
]


@pytest.mark.parametrize("body", _AS_WRITTEN)
def test_a_spec_with_odd_heading_spacing_reads_back_as_written_and_locks_as_written(
        client, auth, db, pid, body):
    """GRPH-3390: ideas and drafts read back `stored` with the exact text, and the locked
    version after accepting reads back the same."""
    res = client.put("/api/specs/ideas", headers=auth, json={
        "project_id": pid, "slug": "odd-idea", "title": "Odd", "body": body})
    assert res.status_code == 200, res.text
    ids = [res.json()["id"]]
    prd = prd_svc.create_prd(db, title="Owns odd draft", project_id=pid, body=BODY)
    draft = docs.put_document(db, project_id=pid, kind="system_spec", body=body, title="Odd",
                              slug="odd-draft", prd_id=prd.id, created_by=PERSON)
    ids.append(draft["id"])
    for doc_id in ids:
        db.expire_all()
        view = specs_svc.reference_view(db, pid, doc_id)
        assert view["body_state"] == "stored" and view["body"] == body
        assert docs.body_text(db.get(Document, doc_id)) == body


def _odd_lockable(body):
    """Odd spacing plus the Rules section and diagram accepting or approving needs."""
    if "```" in body and "## Rules" in body:
        return body
    return body.rstrip() + "\n" + _SPEC_DIAGRAM + "\n## Rules\nmust hold\n"


def test_accepting_or_approving_locks_odd_heading_spacing_as_stored(client, auth, db, pid):
    """GRPH-3390: accepting an idea, or approving a PRD draft, locks the same text, and
    the locked version reads back `stored` with that text."""
    body = _odd_lockable("## Rules\n- Pay once.\n\n## Flow\n\n" + _SPEC_DIAGRAM + "\n")
    idea = client.put("/api/specs/ideas", headers=auth, json={
        "project_id": pid, "slug": "odd-lock-idea", "title": "Odd lock", "body": body})
    assert idea.status_code == 200, idea.text
    locked_idea = _accept(db, pid, slug="odd-lock-idea")
    db.expire_all()
    view = specs_svc.reference_view(db, pid, locked_idea["id"])
    assert view["body_state"] == "stored" and view["body"] == body

    prd = prd_svc.create_prd(db, title="Owns odd lock draft", project_id=pid, body=BODY)
    draft = docs.put_document(db, project_id=pid, kind="system_spec", body=body, title="Odd",
                              slug="odd-lock-draft", prd_id=prd.id, created_by=PERSON)
    approve(db, prd)
    locked = _history(db, pid, "odd-lock-draft")[-1]
    assert locked.status == docs.LOCKED
    db.expire_all()
    view = specs_svc.reference_view(db, pid, locked.id)
    assert view["body_state"] == "stored" and view["body"] == body
    assert draft["id"] != locked.id


def _rewrite_as_extractor_1(db, doc_id, body):
    """Turn a saved row into the extractor-1 shape a server wrote before GRPH-3390."""
    row = db.get(Document, doc_id)
    row.chunks.clear()
    db.flush()
    for i, (heading, text) in enumerate(docs.extract(body) or [("", body or "")]):
        row.chunks.append(DocumentChunk(
            project_id=row.project_id, kind=row.kind, ordinal=i, heading=heading, text=text,
            version=str(row.version or ""), content_hash=content_hash(text),
            extractor_version="1", governing=row.governing, embedding=None))
    db.commit()
    db.expire_all()
    return db.get(Document, doc_id)


def test_a_legacy_extractor_1_row_is_not_relabelled_stored_unless_its_hash_matches(db, pid):
    """GRPH-3390: a row saved before this change keeps the old hash-verified read. Mixed
    spacing matches neither kept shape, so it stays unreadable rather than `stored`."""
    mixed = "## Rules\nmust hold\n\n## Flow\n\n" + _SPEC_DIAGRAM + "\n"
    idea = docs.put_document(db, project_id=pid, kind="system_spec", body=mixed, title="Legacy",
                             slug="legacy-mixed", prd_id=None, created_by=PERSON)
    row = _rewrite_as_extractor_1(db, idea["id"], mixed)
    assert all(c.extractor_version == "1" for c in row.chunks)
    view = specs_svc.reference_view(db, pid, row.id)
    assert view["body_state"] == "unreadable" and view["body"] is None
    assert docs.stored_text(row) is None


def test_a_legacy_spaced_row_still_reads_stored_and_locks_the_same_text(db, pid):
    """GRPH-3390: an extractor-1 row with a blank line after each heading still reads
    `stored`, and accepting, approving, or opening a draft from it keeps that text."""
    spaced = "## Rules\n\nmust hold\n\n## Flow\n\n" + _SPEC_DIAGRAM + "\n"
    idea = docs.put_document(db, project_id=pid, kind="system_spec", body=spaced, title="Spaced",
                             slug="legacy-spaced", prd_id=None, created_by=PERSON)
    row = _rewrite_as_extractor_1(db, idea["id"], spaced)
    view = specs_svc.reference_view(db, pid, row.id)
    # Today's hash ignores a trailing newline, so the spaced rebuild is what the reader
    # already returns; locking must keep that same text.
    assert view["body_state"] == "stored" and view["body"].rstrip() == spaced.rstrip()
    shown = view["body"]

    locked = _accept(db, pid, slug="legacy-spaced")
    db.expire_all()
    view = specs_svc.reference_view(db, pid, locked["id"])
    assert view["body_state"] == "stored" and view["body"] == shown

    prd = prd_svc.create_prd(db, title="Legacy draft", project_id=pid, body=BODY)
    draft = docs.put_document(db, project_id=pid, kind="system_spec", body=spaced, title="Spaced",
                              slug="legacy-spaced-draft", prd_id=prd.id, created_by=PERSON)
    _rewrite_as_extractor_1(db, draft["id"], spaced)
    approve(db, prd)
    locked_draft = _history(db, pid, "legacy-spaced-draft")[-1]
    db.expire_all()
    view = specs_svc.reference_view(db, pid, locked_draft.id)
    assert view["body_state"] == "stored" and view["body"] == shown

    nxt = prd_svc.create_prd(db, title="Draft from legacy lock", project_id=pid, body=BODY)
    opened = docs.link_spec(db, project_id=pid, slug="legacy-spaced", prd_id=nxt.id,
                            created_by=PERSON)
    db.expire_all()
    view = specs_svc.reference_view(db, pid, opened["id"])
    assert view["body_state"] == "stored" and view["body"] == shown


def test_heading_lines_with_extra_spaces_keep_the_rules_heading(db, pid):
    """GRPH-3390: `## Rules  ` and `##  Rules` still list as Rules, as they did before."""
    for slug, heading_line in (("trail", "## Rules  "), ("wide", "##  Rules")):
        body = f"{heading_line}\nmust hold\n\n## Flow\n\n" + _SPEC_DIAGRAM + "\n"
        idea = docs.put_document(db, project_id=pid, kind="system_spec", body=body,
                                 title="Heading", slug=slug, prd_id=None, created_by=PERSON)
        view = specs_svc.reference_view(db, pid, idea["id"])
        assert view["body_state"] == "stored" and view["body"] == body
        assert "Rules" in [s["heading"] for s in view["sections"]]
        assert "" not in [s["heading"] for s in view["sections"] if s["text"].strip()]


def test_a_long_system_spec_section_is_still_split_for_readers(db, pid, monkeypatch):
    """GRPH-3390: exact storage does not hand search or get_document one huge piece."""
    from app.config import settings

    monkeypatch.setattr(settings, "embed_max_chars", 40)
    body = "## Rules\nmust hold\n\n## Flow\n\n" + "\n\n".join(
        f"Paragraph number {i} of the section." for i in range(4)) + "\n" + _SPEC_DIAGRAM + "\n"
    idea = docs.put_document(db, project_id=pid, kind="system_spec", body=body, title="Long",
                             slug="long-flow", prd_id=None, created_by=PERSON)
    got = docs.get_document(db, pid, idea["id"])
    flow = [c for c in got["chunks"] if c["heading"] == "Flow"]
    assert len(flow) > 1 and all(len(c["text"]) <= 40 for c in flow)
    assert all(c["text"] == c["text"].strip() and c["text"] for c in got["chunks"])
    view = specs_svc.reference_view(db, pid, idea["id"])
    assert view["body_state"] == "stored" and view["body"] == body


# ---- GRPH-3274 (PRD-156): agents read specs by slug and search them ----

def test_get_document_by_slug_reads_live_names_newer_approved_and_types_diagrams(db, pid):
    prd = _prd_with_drafts(db, pid, "auth-flow")
    attest.complete(db, _open_item(db, pid, prd, "one").id)             # 1.0 live
    prd2 = prd_svc.create_prd(db, title="Next", project_id=pid, body=BODY)
    _save_draft(db, pid, prd2, "## Flow\nnext", base="1.0")
    approve(db, prd2)                                                    # 2.0 approved
    _open_item(db, pid, prd2, "open")
    out = docs.get_document(db, pid, slug="auth-flow")
    assert out["spec_version"] == "1.0" and out["live"] is True
    assert out["version_state"] == "live" and out["newer_approved"] == "2.0"
    assert isinstance(out["diagrams"], list)
    assert docs.get_document(db, pid, slug="auth-flow", version="2.0")["version_state"] == "approved"
    assert docs.get_document(db, pid, slug="auth-flow@2.0")["spec_version"] == "2.0"


def test_get_document_by_slug_with_nothing_live_returns_approved_marked_not_live(db, pid):
    _prd_with_drafts(db, pid, "auth-flow")
    out = docs.get_document(db, pid, slug="auth-flow")
    assert out["spec_version"] == "1.0" and out["live"] is False
    assert out["version_state"] == "approved" and out["newer_approved"] is None


def test_get_document_by_slug_with_only_an_idea_returns_it_marked_an_idea(db, pid):
    _idea(db, pid, "## Flow\n" + _mm("%% type: user-flow\n" + _FLOW) + "\n## Rules\nr",
          slug="only-idea")
    out = docs.get_document(db, pid, slug="only-idea")
    assert out["version_state"] == "idea" and out["live"] is False
    assert out["diagrams"] == [{"block": 1, "type": "user-flow"}]
    with pytest.raises(errors.NotFound):
        docs.get_document(db, pid, slug="no-such-spec")


def test_search_docs_hides_spec_drafts_and_ideas_and_labels_an_idea_as_idea(db, pid):
    _idea(db, pid, "## Flow\nzebrafish idea text", slug="only-idea", raw=True)
    prd = _prd_with_drafts(db, pid, "auth-flow")
    attest.complete(db, _open_item(db, pid, prd, "one").id)             # live
    hits = docs.search_docs(db, pid, "zebrafish change")["results"]
    assert all(h["status"] == "live" for h in hits if h["kind"] == "system_spec")
    assert not any("zebrafish" in h["text"] for h in hits)
    assert any(h["kind"] == "system_spec" and h["status"] == "live" for h in hits)
    hits = docs.search_docs(db, pid, "zebrafish", include_drafts=True)["results"]
    idea = next(h for h in hits if h["kind"] == "system_spec")
    assert idea["status"] == "idea" and idea["version"] == "0.1"


def _crowd_body(tag):
    return (f"## Flow\n{tag} zebrafish\n\n## Rules\n{tag} must hold\n" + _SPEC_DIAGRAM)


def _five_saves_then_two_accepts(db, pid, slug="crowd-flow"):
    """Five idea saves, accepted as 1.0, a correction accepted as 2.0 — the bounce probe."""
    for i in range(1, 6):
        _idea(db, pid, _crowd_body(f"save {i}"), slug=slug, raw=True)
    _accept(db, pid, slug=slug)
    _idea(db, pid, _crowd_body("correction"), slug=slug, raw=True, base="1.0")
    return _accept(db, pid, slug=slug)


def test_search_docs_old_saves_do_not_crowd_out_the_live_version(db, pid):
    """Five saves then two accepts: live 2.0 is in the hits, and the spec gives no idea."""
    live = _five_saves_then_two_accepts(db, pid)
    assert live["spec_version"] == "2.0"
    for kwargs in ({"kinds": "prd,draft"}, {"kinds": "draft"}, {"include_drafts": True}):
        hits = docs.search_docs(db, pid, "zebrafish", **kwargs)["results"]
        spec = [h for h in hits if h.get("kind") == "system_spec" and h.get("slug") == "crowd-flow"]
        assert any(h["status"] == "live" and h["version"] == "2.0" for h in spec), kwargs
        ideas = [h for h in spec if h["status"] == "idea"]
        assert len({h["document_id"] for h in ideas}) <= 1, kwargs
        assert not ideas, kwargs


def test_search_docs_returns_only_the_newest_unlocked_idea(db, pid):
    for i in range(1, 6):
        _idea(db, pid, _crowd_body(f"save {i}"), slug="crowd-flow", raw=True)
    hits = docs.search_docs(db, pid, "zebrafish", include_drafts=True)["results"]
    ideas = [h for h in hits if h.get("kind") == "system_spec" and h.get("slug") == "crowd-flow"]
    assert ideas and all(h["status"] == "idea" and h["version"] == "0.5" for h in ideas)
    assert len({h["document_id"] for h in ideas}) == 1


def test_search_docs_ranks_a_live_hit_ahead_of_an_idea_of_the_same_spec(db, pid):
    _five_saves_then_two_accepts(db, pid)
    _idea(db, pid, _crowd_body("later idea"), slug="crowd-flow", raw=True, base="2.0")
    hits = docs.search_docs(db, pid, "zebrafish", include_drafts=True)["results"]
    spec = [h for h in hits if h.get("kind") == "system_spec" and h.get("slug") == "crowd-flow"]
    assert spec[0]["status"] == "live" and spec[0]["version"] == "2.0"
    assert any(h["status"] == "idea" and h["version"] == "2.1" for h in spec)
    live_at = next(i for i, h in enumerate(spec) if h["status"] == "live")
    idea_at = next(i for i, h in enumerate(spec) if h["status"] == "idea")
    assert live_at < idea_at


def _spec_hits(db, pid, slug, **kwargs):
    hits = docs.search_docs(db, pid, "zebrafish", top_k=50, **kwargs)["results"]
    return [h for h in hits if h.get("kind") == "system_spec" and h.get("slug") == slug]


def test_search_docs_never_calls_a_current_idea_or_open_draft_superseded(db, pid):
    """One idea that nothing replaced and one open PRD draft: asking for history returns
    neither, with no kinds and with kinds='prd' (the second bounce probe)."""
    _idea(db, pid, _crowd_body("lone idea"), slug="lone-idea", raw=True)
    prd = prd_svc.create_prd(db, title="Open change", project_id=pid, body=BODY)
    draft = docs.put_document(
        db, project_id=pid, kind="system_spec", body=_crowd_body("open draft"),
        title="Open draft", slug="open-draft", prd_id=prd.id, created_by=PERSON)
    assert draft["spec_version"] == "0.1"
    for kwargs in ({}, {"kinds": "prd"}, {"kinds": "prd,draft"}, {"include_drafts": True}):
        for slug in ("lone-idea", "open-draft"):
            assert _spec_hits(db, pid, slug, status="superseded", **kwargs) == [], (kwargs, slug)
    # without include_drafts no status lets an idea's or a draft's text in
    for status in ("idea", "draft", "idea,draft,superseded"):
        for kwargs in ({}, {"kinds": "prd"}):
            hits = docs.search_docs(db, pid, "zebrafish", status=status, **kwargs)["results"]
            assert not any("zebrafish" in h["text"] for h in hits), (status, kwargs)
    # with it each keeps its own label, also when history is asked for alongside
    for status in (None, "idea,draft,superseded"):
        idea = _spec_hits(db, pid, "lone-idea", include_drafts=True, status=status)
        assert idea and {h["status"] for h in idea} == {"idea"}, status
        mine = _spec_hits(db, pid, "open-draft", kinds="prd,draft", status=status)
        assert mine and {h["status"] for h in mine} == {"draft"}, status
    # a row stored under another reference to the PRD is still that PRD's open draft
    _history(db, pid, "open-draft")[-1].prd_id = prd.id.lower()
    db.commit()
    mine = _spec_hits(db, pid, "open-draft", kinds="prd,draft", status="draft,superseded")
    assert mine and {h["status"] for h in mine} == {"draft"}


def test_search_docs_history_is_replaced_locks_and_with_drafts_older_saves(db, pid):
    """An accepted 1.0 replaced by 2.0 comes back as superseded for kinds='prd',
    status='superseded'. Older idea saves are history only with include_drafts."""
    _five_saves_then_two_accepts(db, pid)
    later = _idea(db, pid, _crowd_body("later idea"), slug="crowd-flow", raw=True, base="2.0")
    for kwargs in ({"kinds": "prd"}, {}):
        old = _spec_hits(db, pid, "crowd-flow", status="superseded", **kwargs)
        assert old and {(h["status"], h["version"]) for h in old} == {("superseded", "1.0")}, kwargs
    both = _spec_hits(db, pid, "crowd-flow", kinds="prd", status="live,superseded")
    assert {(h["status"], h["version"]) for h in both} == {("live", "2.0"), ("superseded", "1.0")}
    old = _spec_hits(db, pid, "crowd-flow", kinds="prd,draft", status="superseded")
    assert {h["status"] for h in old} == {"superseded"}
    versions = {h["version"] for h in old}
    assert {"1.0", "0.1", "0.5", "1.1"} <= versions           # the lock and the old saves
    assert "2.0" not in versions and later["id"] not in {h["document_id"] for h in old}
    assert later["spec_version"] == "2.1"


def test_search_docs_keeps_an_approved_version_that_is_not_live_out_of_history(db, pid):
    """Approved and waiting on its items is a current state: `approved`, never superseded."""
    _prd_with_drafts(db, pid, "auth-flow")                               # 1.0 approved, not live
    for kwargs in ({}, {"kinds": "prd"}):
        hits = docs.search_docs(db, pid, "change", top_k=50, status="superseded", **kwargs)
        assert not [h for h in hits["results"] if h.get("kind") == "system_spec"], kwargs
    # with include_drafts the draft that approval settled is history; the 1.0 it made is not
    hits = docs.search_docs(db, pid, "change", top_k=50, status="superseded",
                            include_drafts=True)["results"]
    assert {h["version"] for h in hits if h.get("kind") == "system_spec"} == {"0.1"}
    hits = docs.search_docs(db, pid, "change", top_k=50, include_drafts=True)["results"]
    spec = [h for h in hits if h.get("kind") == "system_spec"]
    assert spec and {(h["status"], h["version"]) for h in spec} == {("approved", "1.0")}


def test_mcp_search_docs_history_holds_no_current_idea_or_draft(client, auth, db, pid):
    """The tool itself: status='superseded' returns the replaced 1.0 and no current row."""
    _five_saves_then_two_accepts(db, pid)
    _idea(db, pid, _crowd_body("lone idea"), slug="lone-idea", raw=True)
    key = client.post("/api/api-keys", json={"name": "spec-search"}, headers=auth).json()["plaintext"]
    for n, extra in enumerate(({}, {"kinds": "prd"}), 1):
        out = _mcp(client, {"X-API-Key": key}, "search_docs", {
            "query": "zebrafish", "project_id": pid, "status": "superseded", "top_k": 50,
            **extra}, n)
        assert "error" not in out.json(), out.text
        spec = [h for h in out.json()["result"]["structuredContent"]["results"]
                if h.get("kind") == "system_spec"]
        assert {(h["slug"], h["status"], h["version"]) for h in spec} == {
            ("crowd-flow", "superseded", "1.0")}, extra


def test_search_docs_named_kinds_decide_whether_a_spec_is_searched(db, pid):
    """A live spec comes back by default and for kinds naming prd, draft or design; a
    kinds list naming only reference, contract or preamble returns no spec hit."""
    _five_saves_then_two_accepts(db, pid)
    live = {("live", "2.0")}
    for kwargs in ({}, {"kinds": "prd,draft"}, {"kinds": "prd"}, {"kinds": "draft"},
                   {"kinds": "design"}, {"kinds": "reference,prd"}, {"include_reference": True}):
        got = _spec_hits(db, pid, "crowd-flow", **kwargs)
        assert {(h["status"], h["version"]) for h in got} == live, kwargs
    for kinds in ("reference", "contract", "preamble", "reference,contract,preamble"):
        for status in (None, "live", "superseded", "idea,draft,approved,live,superseded"):
            hits = docs.search_docs(db, pid, "zebrafish", top_k=50, kinds=kinds,
                                    status=status)["results"]
            assert not [h for h in hits if h.get("kind") == "system_spec"], (kinds, status)
            assert not any("zebrafish" in h["text"] for h in hits), (kinds, status)


def test_get_document_by_slug_carries_alignment_and_cited_by(db, pid):
    idea = _idea(db, pid, _crowd_body("slug read"), slug="crowd-flow", raw=True)
    by_id = docs.get_document(db, pid, idea["id"])
    by_slug = docs.get_document(db, pid, slug="crowd-flow")
    for key in ("alignment", "cited_by", "cited_by_state"):
        assert key in by_slug and by_slug[key] == by_id[key]


def test_search_docs_reads_a_long_live_spec_section_in_reader_pieces(db, pid, monkeypatch):
    """A live spec section longer than embed_max_chars gives hits no longer than that,
    whose text does not start with the heading, each still labelled live with its slug
    and version (GRPH-3274 on GRPH-3390's exact rows)."""
    from app.config import settings

    monkeypatch.setattr(settings, "embed_max_chars", 60)
    body = "## Rules\nzebrafish must hold\n\n## Flow\n\n" + "\n\n".join(
        f"Zebrafish paragraph number {i} of the flow." for i in range(5)) + "\n" + _SPEC_DIAGRAM + "\n"
    _idea(db, pid, body, slug="long-live", title="Long live", raw=True)
    live = _accept(db, pid, slug="long-live")
    assert len(body.split("## Flow")[1]) > 60
    for kwargs in ({}, {"kinds": "prd,draft"}, {"include_drafts": True}):
        hits = _spec_hits(db, pid, "long-live", **kwargs)
        flow = [h for h in hits if h["heading"] == "Flow"]
        assert len(flow) == 5, kwargs                      # one hit per piece, none repeated
        assert len({h["text"] for h in flow}) == 5, kwargs
        for h in hits:
            assert len(h["text"]) <= 60 and h["text"] == h["text"].strip(), kwargs
            assert not h["text"].startswith(("#", "Flow", "Rules", " Flow", " Rules")), kwargs
            assert (h["status"], h["slug"], h["spec_version"], h["version"]) == (
                "live", "long-live", "1.0", "1.0"), kwargs
            assert h["document_id"] == live["id"] and h["content_hash"], kwargs
        assert [h["text"] for h in hits if h["heading"] == "Rules"] == ["zebrafish must hold"]


def test_search_docs_and_the_slug_read_keep_a_legacy_spec_row_as_it_was_written(db, pid):
    """A row stored before the saved text was kept: search still gives one hit a section
    with its label, and get_document by slug returns the text that hashes to the row."""
    spaced = "## Rules\n\nzebrafish must hold\n\n## Flow\n\n" + _SPEC_DIAGRAM + "\n"
    idea = docs.put_document(db, project_id=pid, kind="system_spec", body=spaced, title="Spaced",
                             slug="legacy-spaced", prd_id=None, created_by=PERSON)
    row = _rewrite_as_extractor_1(db, idea["id"], spaced)
    assert docs.body_text(row) != docs.stored_text(row)       # the tight rebuild is not it
    got = docs.get_document(db, pid, slug="legacy-spaced")
    assert got["body"] == docs.stored_text(row)
    assert content_hash(got["body"]) == row.content_hash == got["content_hash"]
    assert got["version_state"] == "idea" and got["diagrams"] == [{"block": 1, "type": "user-flow"}]
    hits = _spec_hits(db, pid, "legacy-spaced", include_drafts=True)
    assert [(h["heading"], h["text"], h["status"], h["version"]) for h in hits] == [
        ("Rules", "zebrafish must hold", "idea", "0.1")]
