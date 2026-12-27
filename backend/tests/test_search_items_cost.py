"""GRPH-2972: `search_items` loads and renders the page, not every match."""
import json

import pytest
from sqlalchemy import event

from app import mcp_server
from app.db import SessionLocal, engine
from app.models import Item, Line, Link, Prd
from tests.test_lean_projection import _call, key  # noqa: F401 — `key` is a fixture

_BLOB = [{"kind": "note", "detail": "x" * 2_000, "url": ""}]


def _seed(n: int, *, status: str = "done", prds: int = 1, first: int = 0) -> None:
    """`n` items of one status, each on a PRD, blocked on the next one, with evidence."""
    with SessionLocal() as db:
        for p in range(prds):
            if db.query(Prd).filter(Prd.id == f"sp{p}").first() is None:
                db.add(Prd(id=f"sp{p}", project_id="core", number=800 + p, title="p", body="b"))
        db.flush()
        db.add_all([Item(id=f"s{i}", project_id="core", number=30_000 + i, title=f"seek {i}",
                         description="body", status=status, sort_order=i, evidence=_BLOB,
                         bounce_reason="why", prd_id=f"sp{i % prds}")
                    for i in range(first, first + n)])
        db.flush()
        db.add_all([Link(project_id="core", a=f"s{i}", b=f"s{i + 1}", type="dependency")
                    for i in range(first, first + n - 1)])
        db.commit()


@pytest.fixture()
def statements():
    seen: list[str] = []

    def note(_conn, _cur, statement, *_):
        seen.append(statement)

    event.listen(engine, "before_cursor_execute", note)
    yield seen
    event.remove(engine, "before_cursor_execute", note)


def test_one_row_costs_one_row(client, key, monkeypatch):  # noqa: F811
    _seed(300)
    rendered, with_evidence = [], set()
    real = mcp_server._item_dict
    monkeypatch.setattr(mcp_server, "_item_dict", lambda i: rendered.append(i.id) or real(i))

    def filled(target, _context, attrs=None):
        if "evidence" in target.__dict__:
            with_evidence.add(target.id)

    event.listen(Item, "load", filled)
    event.listen(Item, "refresh", filled)
    try:
        page = _call(client, key, "search_items",
                     {"query": "seek", "fields": "full", "limit": 1, "offset": 7})
    finally:
        event.remove(Item, "load", filled)
        event.remove(Item, "refresh", filled)
    assert page["total"] == 300 and page["has_more"] is True
    assert rendered == ["s7"]
    assert with_evidence <= {"s7"}
    assert page["results"][0]["evidence"] == _BLOB


@pytest.mark.parametrize("args", [
    {"fields": "full"}, {}, {"hold": True}, {"fields": "full", "cross_project_waits": True}],
    ids=["full", "lean", "hold", "waits"])
@pytest.mark.parametrize("status", ["blocked", "done"])
def test_statements_do_not_grow_with_the_page(client, key, statements, args, status):  # noqa: F811
    counts = []
    for first, n in ((0, 5), (5, 60)):
        _seed(n, status=status, prds=5, first=first)
        statements.clear()
        page = _call(client, key, "search_items",
                     {"query": "seek", "status": status, "limit": 1000, **args})
        assert len(page["results"]) == first + n
        counts.append(len(statements))
    assert counts[1] <= counts[0], counts


def test_a_row_carries_the_version_its_details_do(client, key):  # noqa: F811
    _seed(12, status="blocked", prds=3)
    with SessionLocal() as db:
        db.add(Line(id="sl", project_id="core", number=77, title="line"))
        db.flush()
        db.get(Item, "s3").line_id = "sl"
        db.commit()
    page = _call(client, key, "search_items",
                 {"query": "seek", "fields": "full", "limit": 5, "offset": 2})
    assert [r["title"] for r in page["results"]] == [f"seek {i}" for i in range(2, 7)]
    for row in page["results"]:
        one = _call(client, key, "get_item_details", {"id": row["id"], "include_brief": False})
        assert row["version"] == one["version"], row["id"]
        assert json.dumps(row["evidence"]) == json.dumps(one["evidence"])


def test_filed_from_is_named_when_only_another_page_carries_it(client, key):  # noqa: F811
    _seed(4)
    with SessionLocal() as db:
        db.get(Item, "s3").filed_from_project_id = "core"
        db.commit()
    page = _call(client, key, "search_items", {"query": "seek", "limit": 1})
    assert "filed_from" in page["fields"] and "filed_from" not in page["results"][0]
    last = _call(client, key, "search_items", {"query": "seek", "limit": 1, "offset": 3})
    assert last["results"][0]["filed_from"]["project_id"] == "core"
