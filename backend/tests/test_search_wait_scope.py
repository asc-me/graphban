"""`search_items` can answer a line or drain wait pass without a brief (GRPH-2614).

`line_id` and `scopes` are filtered in SQL. An empty scope list matches nothing,
not the project. `cross_project_waits` attaches the field from one
`prioritization.context` call. The handler does not call `delegation.brief`.

Dropping the `line_id` / `scopes_union` filter in `search_items`, or stopping
the handler from passing it, brings the outsider back. Omitting
`cross_project_waits` from the shaped row, or calling `brief` per row, fails
the flag test. `_validate_args` accepts the three arguments without advertising
them: they are not on the search schema.
"""
import json

from sqlalchemy import select

from app.db import SessionLocal
from app.models import User
from app.services import items as items_svc
from app.services import lines as lines_svc
from app.services import links as links_svc
from app.services import prds as prd_svc
from app.services import project_links


def _key(client, auth, project_id):
    minted = client.post(
        "/api/api-keys", json={"name": "wait-scope", "project_id": project_id}, headers=auth)
    assert minted.status_code == 201, minted.text
    return minted.json()["plaintext"]


def _project(client, auth, name):
    got = client.post("/api/projects", json={"name": name}, headers=auth)
    assert got.status_code == 201, got.text
    return got.json()["id"]


def _call(client, key, arguments):
    reply = client.post(
        "/api/mcp",
        json={"jsonrpc": "2.0", "id": 1, "method": "tools/call",
              "params": {"name": "search_items", "arguments": arguments}},
        headers={"X-API-Key": key},
    ).json()["result"]
    return reply


def _ok(client, key, arguments):
    reply = _call(client, key, arguments)
    assert reply.get("isError") is not True, reply
    if reply.get("structuredContent") is not None:
        return reply["structuredContent"]
    return json.loads(reply["content"][0]["text"])


def _user(db):
    return db.scalar(select(User.id).where(User.email == "alex@ascme-labs.com"))


def test_line_and_scopes_do_not_read_the_rest_of_the_project(client, auth):
    proj = _project(client, auth, "Wait scope")
    key = _key(client, auth, proj)
    with SessionLocal() as db:
        line = lines_svc.create_line(db, proj)
        prd = prd_svc.create_prd(db, title="Scoped", project_id=proj, body="## Scoped\n")
        other = prd_svc.create_prd(db, title="Elsewhere", project_id=proj, body="## Elsewhere\n")
        on_line = items_svc.create_item(
            db, title="on the line", project_id=proj, status="next", kind="fix", line_id=line.id)
        on_prd = items_svc.create_item(
            db, title="on the prd", project_id=proj, status="next", kind="feature", prd_id=prd.id)
        elsewhere = items_svc.create_item(
            db, title="on the other prd", project_id=proj, status="next",
            kind="feature", prd_id=other.id)
        loose = items_svc.create_item(
            db, title="on neither", project_id=proj, status="next", kind="feature")
        line_key, prd_key = line.key, prd.key
        on_line_key, on_prd_key = on_line.key, on_prd.key
        elsewhere_key, loose_key = elsewhere.key, loose.key

    line_page = _ok(client, key, {"line_id": line_key, "fields": "full", "limit": 100})
    assert [row["id"] for row in line_page["results"]] == [on_line_key]
    assert line_page["total"] == 1

    union = _ok(client, key, {
        "fields": "full", "limit": 100,
        "scopes": [
            {"kind": "prd", "scope": prd_key},
            {"kind": "line", "scope": line_key},
        ],
    })
    assert {row["id"] for row in union["results"]} == {on_line_key, on_prd_key}
    assert elsewhere_key not in {row["id"] for row in union["results"]}
    assert loose_key not in {row["id"] for row in union["results"]}

    empty = _ok(client, key, {"scopes": [], "fields": "full", "limit": 100})
    assert empty["results"] == []
    assert empty["total"] == 0

    with SessionLocal() as db:
        assert items_svc.search_items(db, project_id=proj, scopes_union=([], [])) == []


def test_an_unknown_line_is_refused(client, auth):
    proj = _project(client, auth, "Unknown line")
    key = _key(client, auth, proj)
    reply = _call(client, key, {"line_id": "NO-SUCH", "fields": "full"})
    assert reply.get("isError") is True, reply
    err = reply["structuredContent"]["error"]
    assert err["code"] == "validation"
    assert "unknown line" in err["message"]


def test_the_quiet_arguments_pass_validation():
    from app.mcp_server import _validate_args

    _validate_args("search_items", {
        "line_id": "GRPH-L1",
        "cross_project_waits": True,
        "scopes": [],
    })


def test_the_flag_attaches_one_context_and_does_not_brief(client, auth, monkeypatch):
    from app.services import delegation
    from app.services import prioritization

    home = _project(client, auth, "Wait home")
    other = _project(client, auth, "Wait other")
    key = _key(client, auth, home)
    with SessionLocal() as db:
        line = lines_svc.create_line(db, home)
        dep = items_svc.create_item(
            db, title="the other project's work", project_id=other, status="next")
        waiter = items_svc.create_item(
            db, title="waits", project_id=home, status="next", kind="fix", line_id=line.id)
        sibling = items_svc.create_item(
            db, title="also on the line", project_id=home, status="next", kind="fix",
            line_id=line.id)
        done = items_svc.create_item(
            db, title="already done", project_id=home, status="next", kind="fix",
            line_id=line.id)
        done.status = "done"
        db.commit()
        links_svc.create_link(
            db, a=waiter.id, b=dep.id, type_="dependency", project_id=home)
        project_links.create(
            db, from_project_id=home, to_project_id=other, user_id=_user(db))
        db.refresh(dep)
        line_key = line.key
        waiter_key, sibling_key, dep_key, done_key = (
            waiter.key, sibling.key, dep.key, done.key)

    calls = {"n": 0}
    real = prioritization.context

    def counting(db, project_id, **kwargs):
        calls["n"] += 1
        return real(db, project_id, **kwargs)

    def boom(*_args, **_kwargs):
        raise AssertionError("search_items must not build a delegation brief")

    monkeypatch.setattr(prioritization, "context", counting)
    monkeypatch.setattr(delegation, "brief", boom)

    plain = _ok(client, key, {"line_id": line_key, "fields": "full", "limit": 100})
    assert calls["n"] == 0
    assert all("cross_project_waits" not in row for row in plain["results"])
    assert done_key in {row["id"] for row in plain["results"]}

    flagged = _ok(client, key, {
        "line_id": line_key, "fields": "full", "limit": 100, "cross_project_waits": True,
    })
    assert calls["n"] == 1
    by_id = {row["id"]: row for row in flagged["results"]}
    assert set(by_id) == {waiter_key, sibling_key}
    assert done_key not in by_id
    assert by_id[waiter_key]["cross_project_waits"] == [dep_key]
    assert by_id[sibling_key]["cross_project_waits"] == []
