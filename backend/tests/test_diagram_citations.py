"""GRPH-2705 — one batched resolve for every diagram citation in a document.

A miss is unresolved with a reason. It is not an error, and it is not resolved.
A token that exists only in another project is the same miss as one that does not exist.
"""
from __future__ import annotations

import pytest
from sqlalchemy import select

from app.models import AppTopology, CodeNode, Project
from app.services import items as items_svc
from app.services import prds as prd_svc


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


def _row(result: dict, token: str) -> dict:
    hits = [row for row in result["citations"] if row["token"] == token]
    assert len(hits) == 1, result
    return hits[0]


def test_every_token_comes_back_in_order_and_a_miss_is_not_resolved(db, pid, decoy):
    item = items_svc.create_item(db, title="cited", project_id=pid)
    prd = prd_svc.create_prd(
        db, title="Cited spec", project_id=pid, body="## Citations\n\nA diagram.\n\n## Foo\n\na\n\n## Foo\n\nb\n",
    )
    db.add(CodeNode(
        id="cn_cite_here", project_id=pid, path="web/src/lib/markdown.tsx", kind="file", fresh=True,
    ))
    db.add(CodeNode(
        id="cn_cite_moved", project_id=pid, path="web/src/gone.tsx", kind="file", fresh=False,
    ))
    db.add(CodeNode(
        id="cn_cite_other", project_id=decoy["project_id"], path="secret.py", kind="file", fresh=True,
    ))
    db.add(AppTopology(
        project_id=pid,
        components=[{"id": "webapp", "label": "Web", "dir": "web"}],
    ))
    db.commit()

    other_item = decoy["item_ids"][0]
    assert items_svc.get_item(db, other_item) is not None
    assert items_svc.get_item(db, other_item).project_id == decoy["project_id"]

    tokens = [
        f"@item:{item.id}",
        "@item:NO-SUCH",
        f"@item:{other_item}",
        "@code:web/src/lib/markdown.tsx",
        "@code:web/src/gone.tsx",
        "@code:secret.py",
        f"@prd:{prd.id}#Citations",
        f"@prd:{prd.id}#Not a section",
        "@prd:NO-SUCH#Citations",
        f"@prd:{prd.id}#Foo",
        "@stack:webapp",
        "@stack:Web",
        "@stack:api",
        "@stack:retired",
        "@nope:x",
        f"@item:{item.id}",
    ]
    result = prd_svc.resolve_diagram_citations(db, pid, tokens)
    assert [row["token"] for row in result["citations"]] == tokens
    assert result["citations"][0]["status"] == "resolved"
    assert result["citations"][-1] == result["citations"][0]
    assert _row(result, "@item:NO-SUCH") == {
        "token": "@item:NO-SUCH", "status": "unresolved", "reason": "no such item",
    }
    assert _row(result, f"@item:{other_item}")["reason"] == "no link to that project"
    assert _row(result, "@code:web/src/lib/markdown.tsx")["status"] == "resolved"
    assert _row(result, "@code:web/src/gone.tsx")["reason"] == "moved file"
    assert _row(result, "@code:secret.py")["reason"] == "not in the code graph"
    assert _row(result, f"@prd:{prd.id}#Citations")["status"] == "resolved"
    assert _row(result, f"@prd:{prd.id}#Not a section")["reason"] == "renamed section"
    assert _row(result, "@prd:NO-SUCH#Citations")["reason"] == "no such PRD"
    assert _row(result, f"@prd:{prd.id}#Foo")["reason"] == "ambiguous section"
    assert _row(result, "@stack:webapp")["status"] == "resolved"
    assert _row(result, "@stack:Web")["status"] == "resolved"
    assert _row(result, "@stack:api")["status"] == "resolved"
    assert _row(result, "@stack:retired")["reason"] == "removed component"
    assert _row(result, "@nope:x")["reason"] == "not a citation"
    assert all(row["status"] != "resolved" or row["reason"] == "" for row in result["citations"])


def test_an_empty_list_is_an_empty_check_not_a_failure(db, pid):
    assert prd_svc.resolve_diagram_citations(db, pid, []) == {"citations": []}


def test_no_stack_record_is_not_a_removed_component(db, pid):
    result = prd_svc.resolve_diagram_citations(db, pid, ["@stack:api", "@stack:webapp"])
    assert result["citations"] == [
        {"token": "@stack:api", "status": "resolved", "reason": ""},
        {"token": "@stack:webapp", "status": "unresolved", "reason": "no such component"},
    ]


def test_the_route_returns_the_batch_and_hides_another_project(client, auth, db, pid):
    item = items_svc.create_item(db, title="cited", project_id=pid)
    ok = client.post(
        "/api/documents/citations/resolve",
        headers=auth,
        json={"project_id": pid, "citations": [f"@item:{item.id}", "@code:missing.py"]},
    )
    assert ok.status_code == 200, ok.text
    body = ok.json()
    assert body["citations"][0]["status"] == "resolved"
    assert body["citations"][0]["reason"] == ""
    assert body["citations"][1] == {
        "token": "@code:missing.py", "status": "unresolved", "reason": "not in the code graph",
    }
    hidden = client.post(
        "/api/documents/citations/resolve",
        headers=auth,
        json={"project_id": "not-a-project", "citations": [f"@item:{item.id}"]},
    )
    assert hidden.status_code == 404


def test_a_linked_project_resolves_and_a_removed_link_does_not(db, pid, decoy):
    from app.services import project_links

    other = decoy["project_id"]
    other_item = decoy["item_ids"][0]
    prd = prd_svc.create_prd(db, title="Other spec", project_id=other, body="## A\n\nx\n")
    project_links.create(db, from_project_id=pid, to_project_id=other, key_id="k")
    db.commit()
    tokens = [f"@item:{other_item}", f"@prd:{prd.id}", f"@prd:{prd.id}#A"]
    rows = prd_svc.resolve_diagram_citations(db, pid, tokens)["citations"]
    assert [r["status"] for r in rows] == ["resolved"] * 3, rows
    project_links.remove(db, from_project_id=pid, to_project_id=other, key_id="k")
    db.commit()
    rows = prd_svc.resolve_diagram_citations(db, pid, tokens)["citations"]
    assert [r["reason"] for r in rows] == ["no link to that project"] * 3


def test_a_linked_project_without_that_item_is_no_such_item(db, pid, decoy):
    from app.services import project_links

    other = decoy["project_id"]
    tag = db.get(Project, other).tag
    project_links.create(db, from_project_id=pid, to_project_id=other, key_id="k")
    db.commit()
    row = prd_svc.resolve_diagram_citations(db, pid, [f"@item:{tag}-99999"])["citations"][0]
    assert row["reason"] == "no such item"


def test_whole_prd_and_doc_tokens(db, pid):
    from app.services import documents as docs

    prd = prd_svc.create_prd(db, title="Whole", project_id=pid, body="## A\n\nx\n")
    ref = docs.put_reference(db, project_id=pid, title="Notes", body="n", created_by="key:alex") \
        if hasattr(docs, "put_reference") else None
    tokens = [f"@prd:{prd.id}", "@doc:NO-SUCH"]
    if ref is not None:
        tokens.append(f"@doc:{ref['id']}")
    rows = prd_svc.resolve_diagram_citations(db, pid, tokens)["citations"]
    assert rows[0]["status"] == "resolved"
    assert rows[1]["reason"] == "no such document"
    if ref is not None:
        assert rows[2]["status"] == "resolved", rows
