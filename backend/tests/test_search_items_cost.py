"""GRPH-2972: `search_items` loads and renders the page, not every match."""
import json
from datetime import datetime, timezone

import pytest
from sqlalchemy import event

from app import mcp_server
from app.db import SessionLocal, engine
from app.services import agent_calls
from app.services import items as items_svc
from app.models import BACKPORT_TAG, Item, Line, Link, Prd
from app.security import apikey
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


#: GRPH-3322: authentication stamps `last_used` at most once a minute per key. It is not work
#: the page render does, so the count excludes it by name; `_age_key_stamp` moves the throttle
#: past its window before the second measured call so every run exercises the boundary.
_KEY_STAMP = "UPDATE api_keys SET last_used"
#: GRPH-3333: the call feed amortises a retention sweep onto every SWEEP_EVERY-th insert
#: (agent_calls.record). Whether it lands in a measured block depends on the process-global
#: insert count — how many authenticated calls ran before in this worker — not on the page.
#: The count excludes it by name too, and `_arm_sweep` makes the second measured call the one
#: that sweeps, so the exclusion is exercised on every run rather than only on a shared host.
_SWEEP = "DELETE FROM agent_calls"


def _is_key_stamp(statement: str) -> bool:
    return " ".join(statement.split()).startswith(_KEY_STAMP)


def _is_sweep(statement: str) -> bool:
    return " ".join(statement.split()).startswith(_SWEEP)


def _without_overhead(seen: list[str]) -> list[str]:
    return [s for s in seen if not _is_key_stamp(s) and not _is_sweep(s)]


def _age_key_stamp() -> None:
    for kid in apikey._last_stamped:
        apikey._last_stamped[kid] -= apikey.LAST_USED_THROTTLE_SECONDS + 1


def _arm_sweep() -> None:
    from app.services import agent_calls

    agent_calls._inserts = agent_calls.SWEEP_EVERY - 1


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


def test_a_previous_test_leaves_the_sweep_boundary_two_calls_away():
    """GRPH-3335: stand in for the earlier test in the same worker that left `_inserts` at
    SWEEP_EVERY - 2, so the NEXT test's second measured call would be the 200th and carry one
    extra DELETE. Defined immediately before the comparison below; the autouse conftest reset
    must zero the counter. Sabotage: remove `_reset_agent_call_counter` — a serial run fails
    the first parameter with exactly [20, 21]."""
    agent_calls._inserts = agent_calls.SWEEP_EVERY - 2


@pytest.mark.parametrize("args", [
    {"fields": "full"}, {}, {"hold": True}, {"fields": "full", "cross_project_waits": True},
    {"fields": "full", "claims": True}],
    ids=["full", "lean", "hold", "waits", "claims"])
@pytest.mark.parametrize("status", ["blocked", "done", "review"])
def test_statements_do_not_grow_with_the_page(client, key, statements, args, status):  # noqa: F811
    from app.services import agent_calls

    agent_calls._inserts = 0  # the first measured call is not the one that sweeps
    counts = []
    for first, n in ((0, 5), (5, 60)):
        _seed(n, status=status, prds=5, first=first)
        if counts:  # second measured call: move the throttle past its window (GRPH-3322)
            _age_key_stamp()
            _arm_sweep()  # ...and make it the insert that sweeps (GRPH-3333)
        statements.clear()
        page = _call(client, key, "search_items",
                     {"query": "seek", "status": status, "limit": 1000, **args})
        assert len(page["results"]) == first + n
        if counts:
            # The boundaries ran: the second call re-stamped `last_used` and swept, once each.
            assert sum(_is_key_stamp(s) for s in statements) == 1, counts
            assert sum(_is_sweep(s) for s in statements) == 1, counts
        counts.append(len(_without_overhead(statements)))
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


def test_a_claims_read_carries_the_full_rows_values_and_loads_no_body(client, key,  # noqa: F811
                                                                     statements):
    """GRPH-3628: a drain's board check reads every item in the project. As a full read it
    loaded, versioned and sent every item's evidence."""
    _seed(40, status="review", prds=3)
    with SessionLocal() as db:
        item = db.get(Item, "s3")
        item.claimed_by, item.claimed_at = "a-1", datetime(2026, 1, 2, tzinfo=timezone.utc)
        item.branch, item.touchpoints, item.tags = "gb/x", ["a.py"], [BACKPORT_TAG]
        db.commit()
    args = {"fields": "full", "limit": 10_000}
    full = _call(client, key, "search_items", args)
    loaded: list[str] = []

    def filled(target, _context, attrs=None):
        loaded.extend(k for k in ("evidence", "description") if k in target.__dict__)

    event.listen(Item, "load", filled)
    event.listen(Item, "refresh", filled)
    statements.clear()
    try:
        got = _call(client, key, "search_items", {**args, "claims": True})
    finally:
        event.remove(Item, "load", filled)
        event.remove(Item, "refresh", filled)
    assert loaded == []
    # Auth, the match, the project, one fill of `bounce_reason`: nothing per row.
    assert len(_without_overhead(statements)) <= 12, statements
    assert got["fields"] == list(items_svc.CLAIM_FIELDS)
    assert got["total"] == full["total"] >= 40
    assert got["results"] == [
        {k: row[k] for k in items_svc.CLAIM_FIELDS if k in row} for row in full["results"]]
    marked = [r for r in got["results"] if r.get("branch") == "gb/x"]
    assert len(marked) == 1 and marked[0]["backport"] and marked[0]["claimed_at"]
    assert any(r.get("bounce_reason") == "why" for r in got["results"])
