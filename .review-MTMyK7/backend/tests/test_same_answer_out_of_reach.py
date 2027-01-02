"""A lookup by id answers the same whether the record is missing or outside the caller's
reach, and key creation does the same for a project. A caller who can already read the record
is still told what is missing."""
from __future__ import annotations


def _mcp(client, key, name, **args):
    return client.post("/api/mcp", json={
        "jsonrpc": "2.0", "id": 1, "method": "tools/call",
        "params": {"name": name, "arguments": args}}, headers={"X-API-Key": key}).json()["result"]


def _err(res):
    assert res.get("isError"), res
    return res["structuredContent"]["error"]


def _world(client, auth):
    """A record in `core`, and a second person who is not a member of it."""
    item = client.post("/api/items", json={"title": "mine", "project_id": "core"},
                       headers=auth).json()
    prd = client.post("/api/prds", json={"title": "P", "project_id": "core",
                                         "body": "## Goals\n\nx\n"}, headers=auth).json()
    wide = client.post("/api/api-keys", json={"name": "wide"}, headers=auth).json()["plaintext"]
    doc = _mcp(client, wide, "put_document", kind="reference", title="D", body="text",
               project_id="core")["structuredContent"]
    r = client.post("/api/auth/register", json={
        "accept_license": True, "name": "Other Person", "email": "other@example.com",
        "handle": "other", "password": "other-password"})
    assert r.status_code == 201, r.text
    theirs = {"Authorization": f"Bearer {r.json()['access_token']}"}
    outsider = client.post("/api/api-keys", json={"name": "outsider"},
                           headers=theirs).json()["plaintext"]
    return item, prd, doc, outsider, theirs, wide


def _same(out, gone, real, fake):
    norm = lambda e: {k: str(v).replace(real, "X").replace(fake, "X") for k, v in e.items()}
    assert norm(out) == norm(gone), (out, gone)


def test_item_prd_and_document_lookups_match_a_missing_record(client, auth):
    item, prd, doc, outsider, _theirs, _wide = _world(client, auth)
    for tool, arg, real, fake in [
            ("get_item_details", "id", item["id"], "ZZ9-99999"),
            ("get_prd", "prd_id", prd["id"], "ZZ9-P999")]:
        out = _err(_mcp(client, outsider, tool, **{arg: real}))
        gone = _err(_mcp(client, outsider, tool, **{arg: fake}))
        assert out["code"] == "not_found", out
        _same(out, gone, real, fake)


def test_document_lookup_from_another_project_matches_a_missing_document(client, auth):
    _item, _prd, doc, _outsider, _theirs, _wide = _world(client, auth)
    client.post("/api/projects", json={"name": "Faraway"}, headers=auth)
    scoped = client.post("/api/api-keys", json={"name": "scoped", "project_id": "faraway"},
                         headers=auth).json()["plaintext"]
    out = _err(_mcp(client, scoped, "get_document", id=doc["id"]))
    gone = _err(_mcp(client, scoped, "get_document", id="no-such-doc"))
    assert out["code"] == "not_found", out
    _same(out, gone, doc["id"], "no-such-doc")


def test_a_caller_who_can_read_the_record_is_told_what_is_missing(client, auth):
    item, _prd, _doc, _outsider, _theirs, wide = _world(client, auth)
    client.post("/api/projects", json={"name": "Faraway"}, headers=auth)
    scoped = client.post("/api/api-keys", json={"name": "scoped", "project_id": "faraway"},
                         headers=auth).json()["plaintext"]
    out = _err(_mcp(client, scoped, "get_item_details", id=item["id"]))
    assert out["code"] == "unauthorized"
    assert "outside this key's project scope" in out["message"]


def test_key_creation_for_an_unreachable_project_matches_a_missing_one(client, auth):
    _item, _prd, _doc, _outsider, theirs, _wide = _world(client, auth)
    hidden = client.post("/api/api-keys", json={"name": "k", "project_id": "core"}, headers=theirs)
    missing = client.post("/api/api-keys", json={"name": "k", "project_id": "no-such"},
                          headers=theirs)
    assert hidden.status_code == missing.status_code == 404
    assert hidden.json() == missing.json() == {"detail": "project not found"}
