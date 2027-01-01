"""A lean row says it is lean (GRPH-440).

`search_items` serialises three fields. A consumer asking a row for `built_by` got nothing
back, and in every client language absent arrives as null — `.get()` in Python, `undefined`
in TS. So **"nobody built this" and "this payload does not say" were the same answer**, on
the exact field a reviewer consults to decide what it may take.

It was misread twice in one day from two different tools, minutes after `update_item` had
returned the author for the same items.

The compact payload is defensible; the manifest has a token budget and these reads return
many rows. What was not defensible is that the compact form was indistinguishable from a
complete one. So the ENVELOPE names the projection — one short array per page rather than
four more nulls per row.
"""
from __future__ import annotations

import json

import pytest

LEAN_READS = ("search_items", "get_backlog")


@pytest.fixture()
def key(client, auth):
    return client.post("/api/api-keys", json={"name": "lean"}, headers=auth).json()["plaintext"]


def _call(client, key, tool, args=None):
    r = client.post("/api/mcp", json={"jsonrpc": "2.0", "id": 1, "method": "tools/call",
                                      "params": {"name": tool, "arguments": args or {}}},
                    headers={"X-API-Key": key}).json()["result"]
    assert not r.get("isError"), r
    return json.loads(r["content"][0]["text"])


def _args(tool, **extra):
    return {"query": "", **extra} if tool == "search_items" else dict(extra)


# ── the fix ───────────────────────────────────────────────────────────────────

@pytest.mark.parametrize("tool", LEAN_READS)
def test_a_lean_page_names_what_its_rows_carry(client, key, tool):
    page = _call(client, key, tool, _args(tool))
    assert "fields" in page, "the projection is unnamed — a caller cannot tell partial from empty"
    for f in ("id", "title", "status"):
        assert f in page["fields"]


@pytest.mark.parametrize("tool", LEAN_READS)
def test_the_declaration_matches_the_rows_actually_returned(client, auth, key, tool):
    """The declaration is only worth anything if it is true. A `fields` list that drifted from
    the rows would be worse than none: a consumer would trust it and be wrong."""
    client.post("/api/items", json={"title": "a row to return", "status": "next"}, headers=auth)
    page = _call(client, key, tool, _args(tool))
    assert page["results"], "no rows — this test would assert nothing"
    for row in page["results"]:
        assert set(row) == set(page["fields"]), (
            f"{tool} declared {sorted(page['fields'])} and returned {sorted(row)}")


def test_authorship_is_absent_from_the_lean_declaration(client, key):
    """Naming the projection is only useful if the fields that caused the misreading are
    visibly NOT in it."""
    page = _call(client, key, "search_items", {"query": ""})
    for f in ("built_by", "claimed_by", "reviewed_by", "review_claimed_by", "claimed_at"):
        assert f not in page["fields"]


def test_get_backlog_declares_its_ranking_fields_too(client, key):
    """The ranking signal is on every row whichever projection is in play — it is the reason
    to call `get_backlog` at all. A declaration listing only the item shape would be false
    about the rows it ships."""
    page = _call(client, key, "get_backlog", {})
    for f in ("ready", "blocked_by", "unblocks", "votes", "score"):
        assert f in page["fields"], f


# ── what full must still do ───────────────────────────────────────────────────

@pytest.mark.parametrize("tool", LEAN_READS)
def test_a_full_page_declares_nothing_because_it_omits_nothing(client, key, tool):
    """`fields` exists to warn about a projection. Emitting it on the complete shape would
    invite a consumer to treat that list as the item's whole vocabulary, which it is not —
    `_item_dict` adds `intent_hold` only on the rows that have one."""
    page = _call(client, key, tool, _args(tool, fields="full"))
    assert "fields" not in page


@pytest.mark.parametrize("tool", LEAN_READS)
def test_full_still_carries_the_authorship(client, auth, key, tool):
    """The escape hatch has to actually work, or naming the omission just documents a dead
    end."""
    client.post("/api/items", json={"title": "authored", "status": "next"}, headers=auth)
    page = _call(client, key, tool, _args(tool, fields="full"))
    assert page["results"]
    assert "built_by" in page["results"][0]


def test_full_search_carries_claimed_at_as_unix_seconds(client, auth, key):
    """GRPH-850: gbfleet `item_status` / `choose_resume` read this from search_items
    `fields=full`. The CALL is this payload. Declaring `claimed_at` on `_ITEM_SCHEMA`
    is not the call — it copies onto every item tool and blows CEILING."""
    claim = _call(client, key, "claim_next", {})
    assert claim["claimed"] is True and claim["item"], claim
    item_id = claim["item"]["id"]
    page = _call(client, key, "search_items", {"query": "", "fields": "full"})
    row = next(r for r in page["results"] if r["id"] == item_id)
    assert isinstance(row["claimed_at"], int), row
    assert row["claimed_at"] > 1_700_000_000


def test_full_search_carries_depends_on(client, auth, key):
    """GRPH-3612. The drain's one full search has to say what each item depends on.
    An empty list is looked-and-none; a missing field would be unknown."""
    a = client.post("/api/items", json={"title": "needs-b", "status": "next"}, headers=auth).json()
    b = client.post("/api/items", json={"title": "needed", "status": "next"}, headers=auth).json()
    linked = _call(client, key, "link_items", {"a": a["id"], "b": b["id"], "type": "dependency"})
    assert linked.get("ok", True) is not False
    page = _call(client, key, "search_items", {"query": "", "fields": "full"})
    row = next(r for r in page["results"] if r["id"] == a["id"])
    assert row["depends_on"] == [b["id"]]
    lone = next(r for r in page["results"] if r["id"] == b["id"])
    assert lone["depends_on"] == []
    lean = _call(client, key, "search_items", {"query": "", "fields": "lean"})
    assert "depends_on" not in lean["results"][0]


# ── the description ───────────────────────────────────────────────────────────

def test_the_tool_description_states_the_projection():
    """The ticket's other half: nothing told a caller the answer it was about to act on was
    partial. A caller reads the description once and the response every time, so both say it."""
    from app.mcp_server import TOOLS

    for name in LEAN_READS:
        t = next(t for t in TOOLS if t["name"] == name)
        desc = json.dumps(t["inputSchema"]["properties"]["fields"])
        assert "fields" in desc and "unreported" in desc, desc


# ---- GRPH-2964: related_work answers small rows except for a dependency ----

_HUB = "backend/app/grph2964_hub.py"
_SMALL = {"id", "title", "status", "project_id", "tags", "score", "shared", "link_types"}


def _neighbourhood(n: int, evidence_bytes: int):
    """`n` items on one hub file, each holding `evidence_bytes` of evidence, inserted in one
    statement — `create_item` would link each new item to every earlier one."""
    from app.db import SessionLocal
    from app.models import Item
    from app.services import items as items_svc

    db = SessionLocal()
    seed = items_svc.create_item(db, title="seed", project_id="core", status="next",
                                 touchpoints=[_HUB])
    base = db.query(Item.number).filter(Item.project_id == "core").order_by(
        Item.number.desc()).limit(1).scalar()
    blob = [{"kind": "note", "detail": "x" * evidence_bytes, "url": ""}]
    db.add_all([Item(id=f"GRPH2964-{i}", project_id="core", number=base + 1 + i,
                     title=f"hub {i}", status="done", touchpoints=[_HUB], evidence=blob,
                     bounce_reason="bounced once", sort_order=i)
                for i in range(n)])
    db.commit()
    seed_key, seed_id = seed.key, seed.id
    db.close()
    return seed_key, seed_id


def test_related_work_on_a_hub_file_stays_small(client, key):
    seed, _ = _neighbourhood(300, 10_000)
    r = client.post("/api/mcp", json={"jsonrpc": "2.0", "id": 1, "method": "tools/call",
                                      "params": {"name": "related_work", "arguments": {"id": seed}}},
                    headers={"X-API-Key": key})
    rows = json.loads(r.json()["result"]["content"][0]["text"])["results"]
    assert len(rows) == 300
    assert len(r.content) < 300_000, len(r.content)
    for row in rows:
        assert set(row) == _SMALL, row
        assert row["shared"] == [_HUB] and row["link_types"] == [] and row["score"] == 2


def test_a_dependency_row_stays_full_and_order_is_unchanged(client, key):
    from app.db import SessionLocal
    from app.models import Link
    from app.services import clustering as cluster_svc
    from app.services import items as items_svc

    seed, seed_id = _neighbourhood(5, 100)
    db = SessionLocal()
    dep = items_svc.create_item(db, title="the dependency", project_id="core", status="review",
                                touchpoints=["elsewhere.py"])
    db.add(Link(project_id="core", a=seed_id, b=dep.id, type="dependency"))
    db.add(Link(project_id="core", a=seed_id, b="GRPH2964-3", type="semantic"))
    items_svc.update_item(db, dep.id, evidence=[{"kind": "note", "detail": "commit abc", "url": ""}])
    db.commit()
    expected = [(r["item"].key, r["score"], r["shared"], r["link_types"])
                for r in cluster_svc.related_items(db, db.get(items_svc.Item, seed_id), "core")]
    full = items_svc.item_dict(db.get(items_svc.Item, dep.id))
    db.close()

    rows = _call(client, key, "related_work", {"id": seed})["results"]
    assert [(r["id"], r["score"], r["shared"], r["link_types"]) for r in rows] == expected
    by_id = {r["id"]: r for r in rows}
    dep_row = by_id[full["id"]]
    assert dep_row["link_types"] == ["dependency"]
    assert {k: v for k, v in dep_row.items() if k not in ("score", "shared", "link_types")} == full
    assert dep_row["evidence"] == [{"kind": "note", "detail": "commit abc", "url": ""}]
    semantic = next(r for r in rows if r["link_types"] == ["semantic"])
    assert set(semantic) == _SMALL


def test_related_work_description_names_the_full_rows():
    from app.mcp_server import TOOLS

    desc = next(t for t in TOOLS if t["name"] == "related_work")["description"]
    assert "dependency" in desc and "full" in desc
