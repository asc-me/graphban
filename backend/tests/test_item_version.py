"""GRPH-2795. `version` on an item row moves whenever `get_item_details` would answer differently.

Every case writes through the service or tool a real caller uses and compares the version a
SUPERVISOR would hold (from `get_item_details`) with the one on the next `search_items` row.

Sabotage: add `"evidence"` to `items._UNVERSIONED_COLUMNS` and the `evidence`
and `attestation` cases fail. Drop the `far_state(...)` element and the two
far-end cases fail.
"""
from datetime import timedelta

import pytest
from sqlalchemy import event

from app.db import SessionLocal, engine
from app.models import (AttemptTelemetry, Delegation, Item, MemoryShard, PrdVersion, Project,
                        Request, utcnow)
from app.services import documents as documents_svc
from app.services import items as items_svc
from app.services import links as links_svc
from tests.test_cycle_item_reads import _key, _ok, _project

HEAD = "a" * 40


@pytest.fixture
def board(client, auth):
    """`(read, row, item id, other id, project)`: the two reads a supervisor compares."""
    proj = _project(client, auth, "Versions")
    key = _key(client, auth, proj, fleet=True)
    with SessionLocal() as db:
        item = items_svc.create_item(db, title="watched", project_id=proj, status="next",
                                     description="Do it.\n\n## Acceptance\n- ok\n")
        other = items_svc.create_item(db, title="other", project_id=proj, status="next")
        item_id, other_id = item.id, other.id

    def key_of(stored):
        with SessionLocal() as db:
            return db.get(Item, stored).key

    def read(stored=item_id):
        return _ok(client, key, "get_item_details", {"id": key_of(stored)})["version"]

    def row(stored=item_id, **args):
        page = _ok(client, key, "search_items", {"limit": 100, **args})
        return {r["id"]: r for r in page["results"]}[key_of(stored)]["version"]

    return read, row, item_id, other_id, proj


def _set(**fields):
    def write(db, item, other):
        for name, value in fields.items():
            setattr(item, name, value)
    return write


def _update(**fields):
    return lambda db, item, other: items_svc.update_item(db, item.id, **fields)


def _evidence(entry):
    def write(db, item, other):
        items_svc.update_item(db, item.id, evidence=[entry])
        assert db.get(Item, item.id).evidence, "nothing was appended"
    return write


def _attest(db, item, other):
    item.evidence = [*(item.evidence or []), {
        "kind": "attestation", "commit": HEAD,
        "predicates": [{"name": "suite_green", "passed": True}]}]


def _link(db, item, other):
    links_svc.create_link(db, a=item.id, b=other.id, type_="dependency")


def _delegation(db, item, other):
    from app.models import Agent
    agent = Agent(id="V-1", number=1, project_id=item.project_id)
    db.add(agent)
    db.flush()
    db.add(Delegation(id="d-1", project_id=item.project_id, item_id=item.id,
                      delegated_by=agent.id, lane="backend", requested_tier="cheap",
                      outcome="bounced"))


WRITES = {
    "status": _update(status="backlog"),
    "title": _update(title="renamed"),
    "description": _update(description="Changed.\n\n## Acceptance\n- ok\n"),
    "touchpoints": _update(touchpoints=["a.py"]),
    "blocker": _update(blocker="waiting on a person"),
    "branch": _update(branch="gb/x"),
    "evidence": _evidence({"kind": "note", "detail": "one more"}),
    "attestation": _attest,
    "claim": lambda db, item, other: items_svc.claim_item(db, item.id, "agent-1"),
    "review claim": _set(status="review", review_claimed_by="agent-2",
                         review_claimed_at=utcnow()),
    "bounce": _set(bounce_reason="not yet"),
    "pr": _set(pr={"url": "https://github.com/o/r/pull/1"}),
    "link": _link,
    "memory": lambda db, item, other: db.add(MemoryShard(
        id="m-1", project_id=item.project_id, item_id=item.id, text="a lesson")),
    "request": lambda db, item, other: db.add(Request(
        id="r-1", number=1, project_id=item.project_id, title="ask", type="bug",
        linked_to=item.id)),
    "document": lambda db, item, other: documents_svc.put_document(
        db, project_id=item.project_id, kind="reference", body="notes", title="Notes",
        prd_id=None, item_id=item.id, created_by="agent-1"),
}

#: Writes only the brief reports. The read without its brief says the same after them.
BRIEF_ONLY = {
    "delegation": _delegation,
    "attempt": lambda db, item, other: db.add(AttemptTelemetry(
        id="t-1", project_id=item.project_id, item_id=item.id, tokens_in=5,
        derived_at=utcnow())),
}


@pytest.mark.parametrize("kind", list(WRITES))
def test_every_kind_of_write_moves_the_version(board, kind):
    read, row, item_id, other_id, _ = board
    held = read()
    assert row() == held, "a list row and the read it stands in for must agree"
    with SessionLocal() as db:
        WRITES[kind](db, db.get(Item, item_id), db.get(Item, other_id))
        db.commit()
    assert row() != held
    assert row(fields="full") == row() == read()


@pytest.mark.parametrize("kind", list(BRIEF_ONLY))
def test_what_only_the_brief_reports_moves_nothing(client, auth, board, kind):
    """The version vouches for the read without its brief, and for exactly that: a version
    that moved here would send a supervisor back for an answer that has not changed."""
    read, row, item_id, other_id, proj = board
    key = _key(client, auth, proj, fleet=True)
    with SessionLocal() as db:
        item_key = db.get(Item, item_id).key

    def details(**args):
        out = _ok(client, key, "get_item_details", {"id": item_key, **args})
        out.pop("brief_ms")
        return out

    held, light, brief = read(), details(include_brief=False), details()["brief"]
    with SessionLocal() as db:
        BRIEF_ONLY[kind](db, db.get(Item, item_id), db.get(Item, other_id))
        db.commit()
    assert details()["brief"] != brief, "the write changed nothing a reader could see"
    assert details(include_brief=False) == light
    assert row() == read() == held


def test_a_read_moves_nothing(board):
    read, row, *_ = board
    assert len({read(), row(), row(fields="full"), row(hold=True), read(), row()}) == 1


def test_a_write_to_another_item_moves_only_that_one(board):
    read, row, item_id, other_id, _ = board
    mine, theirs = row(), row(other_id)
    with SessionLocal() as db:
        items_svc.update_item(db, other_id, title="renamed")
    assert row() == mine and row(other_id) != theirs


def test_a_reorder_moves_nothing(board):
    read, row, item_id, other_id, _ = board
    held = row()
    with SessionLocal() as db:
        items_svc.reorder_items(db, [other_id, item_id])
    assert row() == held


@pytest.mark.parametrize("fields", [{"status": "backlog"}, {"title": "renamed"}])
def test_a_linked_items_change_moves_it(board, fields):
    """`links` and `brief.blocked_by` report the far end, and no write touches this row."""
    read, row, item_id, other_id, _ = board
    with SessionLocal() as db:
        links_svc.create_link(db, a=item_id, b=other_id, type_="dependency")
    held = read()
    with SessionLocal() as db:
        items_svc.update_item(db, other_id, **fields)
    assert row() != held


def test_removing_a_link_moves_it(board):
    read, row, item_id, other_id, _ = board
    with SessionLocal() as db:
        links_svc.create_link(db, a=item_id, b=other_id, type_="semantic")
    held = read()
    with SessionLocal() as db:
        assert links_svc.delete_link(db, a=item_id, b=other_id)
    assert row() != held


def test_a_review_hold_that_lapses_moves_it(board):
    """The read stops naming the holder on the clock alone: nothing is written."""
    read, row, item_id, _, _ = board
    with SessionLocal() as db:
        item = db.get(Item, item_id)
        item.status, item.review_claimed_by = "review", "a-person"
        item.review_claimed_at = utcnow()
        db.commit()
        live = items_svc.item_versions(db, [item])[item_id]
        real = item.review_claimed_at
        from app.services import fleet
        later = utcnow() + timedelta(days=1)

        class Later(fleet.datetime):
            @classmethod
            def now(cls, tz=None):
                return later

        with pytest.MonkeyPatch.context() as mp:
            mp.setattr(fleet, "datetime", Later)
            assert items_svc.item_versions(db, [item])[item_id] != live
        assert item.review_claimed_at == real


def test_a_rebaselined_prd_moves_it(board):
    read, row, item_id, _, proj = board
    with SessionLocal() as db:
        from app.models import Prd
        db.add(Prd(id="PV-1", number=901, project_id=proj, title="p", body="## A\nx"))
        db.flush()
        db.add(PrdVersion(prd_id="PV-1", project_id=proj, version="1.0", body="## A\nx",
                          is_baseline=True))
        item = db.get(Item, item_id)
        item.prd_id, item.baseline_at_claim = "PV-1", "1.0"
        db.commit()
    held = read()
    with SessionLocal() as db:
        db.add(PrdVersion(prd_id="PV-1", project_id=proj, version="1.1", body="## A\ny",
                          is_baseline=True, created_at=utcnow() + timedelta(seconds=5)))
        db.commit()
    assert row() != held


def test_a_retagged_project_moves_it(board):
    read, row, item_id, _, proj = board
    held = read()
    with SessionLocal() as db:
        db.get(Project, proj).tag = "ZZQ"
        db.commit()
    assert row() != held


def test_the_page_names_version_and_only_the_page_is_versioned(client, auth, monkeypatch):
    proj = _project(client, auth, "Paged versions")
    key = _key(client, auth, proj)
    with SessionLocal() as db:
        for n in range(5):
            items_svc.create_item(db, title=f"i{n}", project_id=proj, status="next")
    asked = []
    real = items_svc.item_versions
    monkeypatch.setattr(items_svc, "item_versions",
                        lambda db, items, readable=None: asked.append(len(items))
                        or real(db, items, readable))
    page = _ok(client, key, "search_items", {"limit": 2, "offset": 2})
    assert asked == [2]
    assert "version" in page["fields"]
    assert len({r["version"] for r in page["results"]}) == 2


def test_the_statement_count_does_not_grow_with_the_page(client, auth):
    proj = _project(client, auth, "Version cost")
    with SessionLocal() as db:
        made = [items_svc.create_item(db, title=f"i{n}", project_id=proj, status="next").id
                for n in range(12)]
        for a, b in zip(made, made[1:]):
            links_svc.create_link(db, a=a, b=b, type_="dependency")

    def cost(n):
        seen = []
        with SessionLocal() as db:
            rows = [db.get(Item, i) for i in made[:n]]
            hook = lambda *a: seen.append(a[2])  # noqa: E731
            event.listen(engine, "before_cursor_execute", hook)
            try:
                items_svc.item_versions(db, rows)
            finally:
                event.remove(engine, "before_cursor_execute", hook)
        return len(seen)

    assert cost(12) <= cost(2)
