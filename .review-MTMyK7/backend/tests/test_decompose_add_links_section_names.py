"""decompose add_links resolves a heading with a period, in either link shape (GRPH-2460).

Seen on P125: `add_links=[{a: "Wake on events", b: "Split until.py", type: "dependency"}]`
came back in `links_skipped` as "names a section this PRD does not have". The heading
was there; the entry's `{a, b}` shape — the one `link_items` takes — was read as two
blank names.
"""
import pytest
from sqlalchemy import select

from app.services import prds as prd_svc

_BODY = """\
# Until

## Split until.py
Move the wait loop into its own module.

## Wake on events
Wake the wait loop when an event arrives.

## Acceptance criteria
### Split until.py
- the wait loop lives in its own module
### Wake on events
- an event wakes the wait loop
"""

_WAKE = "Wake on events"
_SPLIT = "Split until.py"


def _decompose(client, auth, **kw):
    from app.db import SessionLocal
    from tests.prd_approve import approve_id

    prd = client.post("/api/prds", json={"title": "Until", "body": _BODY},
                      headers=auth).json()
    approve_id(prd["id"])
    db = SessionLocal()
    out = prd_svc.decompose(db, prd_svc.get_prd(db, prd["id"]), create=True, **kw)
    return db, out


@pytest.mark.parametrize("entry", [
    {"a": _WAKE, "b": _SPLIT, "type": "dependency"},
    {"section": _WAKE, "depends_on": _SPLIT},
], ids=["a_b", "section_depends_on"])
def test_add_links_resolves_a_heading_with_a_period_and_writes_the_link(
        client, auth, entry):
    from app.models import Item, Link

    db, out = _decompose(client, auth, add_links=[entry])
    try:
        assert not [s for s in out["links_skipped"]
                    if s.get("reason") == "names a section this PRD does not have"]
        items = list(db.scalars(select(Item).where(Item.id.in_(out["created"]))))
        by_section = {it.prd_section: it.id for it in items}
        assert set(by_section) == {_WAKE, _SPLIT}
        rows = list(db.scalars(select(Link).where(
            Link.type == "dependency", Link.a == by_section[_WAKE])))
        assert [r.b for r in rows] == [by_section[_SPLIT]]
    finally:
        db.close()


def test_add_links_still_skips_a_section_the_prd_does_not_have(client, auth):
    db, out = _decompose(client, auth, add_links=[
        {"a": _WAKE, "b": "Split until.rs", "type": "dependency"},
        {"section": "Nowhere", "depends_on": _SPLIT},
    ])
    try:
        skipped = [s for s in out["links_skipped"]
                   if s.get("reason") == "names a section this PRD does not have"]
        assert [s.get("b") or s.get("depends_on") for s in skipped] == [
            "Split until.rs", _SPLIT]
    finally:
        db.close()


def test_add_links_reports_an_entry_naming_no_section_and_a_non_dependency_type():
    order = [_SPLIT, _WAKE]
    kept, ignored = prd_svc.apply_link_overrides(
        [], None,
        [{"from": _WAKE, "to": _SPLIT}, {"a": _WAKE, "b": _SPLIT, "type": "semantic"}],
        order, set(order))
    assert kept == []
    assert [i["reason"] for i in ignored] == [
        "names no section: pass {section, depends_on} (or {a, b}, a depending on b)",
        "only a dependency link can be added between sections",
    ]
