"""Item rows carry the holder's vendor and model (GRPH-2942, PRD-144 Build and Plan pages).

The tracker draws an Agent Face on a claimed row from `holder`; an unclaimed row carries no
`holder` at all, so its lean list row stays the pinned set.
"""
from __future__ import annotations

from collections import Counter

import pytest
from sqlalchemy import event, func, select


@pytest.fixture()
def db(client):
    from app.db import SessionLocal

    s = SessionLocal()
    try:
        yield s
    finally:
        s.close()


def _agent(db, aid, caps):
    from app.models import Agent

    n = (db.scalar(select(func.max(Agent.number)).where(Agent.project_id == "core")) or 0) + 1
    db.add(Agent(id=aid, project_id="core", number=n, capabilities=caps))
    db.flush()


def _item(db, title, holder=None):
    from app.models import Item
    from app.services import items as items_svc

    it = items_svc.create_item(db, title=title, project_id="core", status="next")
    row = db.get(Item, it.id)
    if holder:
        row.claimed_by = holder
        row.status = "in_progress"
    db.commit()
    return row.key


def _rows(client, auth, fields="lean"):
    r = client.get(f"/api/items?project_id=core&fields={fields}", headers=auth)
    assert r.status_code == 200, r.text
    return {row["id"]: row for row in r.json()}


def test_claimed_row_carries_holder_vendor_and_model(client, auth, db):
    _agent(db, "AG-OPUS", {"vendor": "anthropic", "model": "opus", "tier": "frontier"})
    claimed = _item(db, "held", holder="AG-OPUS")
    free = _item(db, "free")

    for fields in ("lean", "full"):
        rows = _rows(client, auth, fields)
        assert rows[claimed]["holder"] == {"agent": "AG-OPUS", "vendor": "anthropic", "model": "opus"}
        assert "holder" not in rows[free]

    one = client.get(f"/api/items/{claimed}", headers=auth).json()
    assert one["holder"]["vendor"] == "anthropic"


def test_undeclared_or_unknown_holder_still_has_a_holder(client, auth, db):
    _agent(db, "AG-BARE", {})
    bare = _item(db, "bare", holder="AG-BARE")
    ghost = _item(db, "ghost", holder="nobody-registered")

    rows = _rows(client, auth)
    assert rows[bare]["holder"] == {"agent": "AG-BARE", "vendor": "undeclared", "model": "undeclared"}
    assert rows[ghost]["holder"]["vendor"] == "undeclared"


def test_agent_reads_carry_holder_through_item_dict(client, db):
    from app.models import Item
    from app.services import items as items_svc

    _agent(db, "AG-GPT", {"vendor": "openai", "model": "gpt-5"})
    key = _item(db, "agent read", holder="AG-GPT")
    row = items_svc.get_item(db, key)
    out = items_svc.item_dict(row)
    assert out["holder"] == {"agent": "AG-GPT", "vendor": "openai", "model": "gpt-5"}

    free = db.get(Item, items_svc.get_item(db, _item(db, "free agent read")).id)
    assert "holder" not in items_svc.item_dict(free)


def test_holder_lookup_is_batched(client, auth, db):
    """A page of claimed rows looks the holders up in one statement, not one per row."""

    class _Count:
        def __init__(self, engine):
            self.engine, self.sql = engine, []

        def _hit(self, conn, cursor, statement, *a, **k):
            self.sql.append(" ".join(statement.split())[:80])

        def __enter__(self):
            event.listen(self.engine, "before_cursor_execute", self._hit)
            return self

        def __exit__(self, *exc):
            event.remove(self.engine, "before_cursor_execute", self._hit)

    def _seed(start, n):
        for i in range(start, start + n):
            _agent(db, f"AG-{i}", {"vendor": "anthropic", "model": "sonnet"})
            _item(db, f"held {i}", holder=f"AG-{i}")

    _seed(0, 3)
    db.expire_all()
    with _Count(db.get_bind()) as small:
        _rows(client, auth)
    _seed(3, 12)
    db.expire_all()
    with _Count(db.get_bind()) as big:
        rows = _rows(client, auth)

    assert sum(1 for r in rows.values() if r.get("holder")) == 15
    assert len(small.sql) == len(big.sql), Counter(big.sql) - Counter(small.sql)


def test_write_reply_omits_holder_for_an_unclaimed_item(client, auth):
    """A create or update reply has the read's shape: no `holder` key when nobody holds it
    (GRPH-3026). `ItemWritten` serializes itself, so it does not inherit the read's omission."""
    made = client.post("/api/items", json={"title": "probe", "project_id": "core"}, headers=auth)
    assert made.status_code == 201, made.text
    assert "holder" not in made.json()

    key = made.json()["id"]
    patched = client.patch(f"/api/items/{key}", json={"title": "probe, renamed"}, headers=auth)
    assert patched.status_code == 200, patched.text
    assert "holder" not in patched.json()

    one = client.get(f"/api/items/{key}", headers=auth).json()
    assert "holder" not in one
    # The write reply and the read agree on every null field the read leaves out.
    assert {k for k, v in patched.json().items() if v is None} <= set(one)


def test_update_reply_for_a_claimed_item_carries_its_holder(client, auth, db):
    _agent(db, "AG-OPUS", {"vendor": "anthropic", "model": "opus", "tier": "frontier"})
    key = _item(db, "held", holder="AG-OPUS")

    patched = client.patch(f"/api/items/{key}", json={"effort": 2}, headers=auth)
    assert patched.status_code == 200, patched.text
    assert patched.json()["holder"] == {"agent": "AG-OPUS", "vendor": "anthropic", "model": "opus"}
