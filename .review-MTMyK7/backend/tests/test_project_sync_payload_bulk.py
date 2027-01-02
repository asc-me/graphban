"""GRPH-2797: a project-sync payload build reads in bulk, and a flush pass commits per batch.

``pg_stat_activity`` showed one flush transaction open for 40 minutes, running
``SELECT events.* ... WHERE target_id IN ($1)`` once per item. Three things are pinned here:

- every build goes through ``_Bulk``, so the statement count for 100 items is the count
  for 2. Sabotage: pass ``None`` for ``bulk`` in ``payload._record`` and the count tests
  grow by hundreds of statements.
- the flusher builds a batch with ``payload.entities``, not one ``entity`` per row. Sabotage:
  build ``records`` in ``flush._build`` from a per-key ``payload.entity`` and
  ``test_a_flush_pass_reads_the_same_for_100_due_items_as_for_2`` fails.
- a pass commits after every build and every send. Sabotage: delete the two
  ``db.commit()`` calls in ``flush._send_project``'s loop and the transaction tests fail.
- no request to the console goes out with the pass's transaction open. Sabotage: delete the
  ``db.commit()`` in ``project_sync_client._call`` and
  ``test_a_flush_pass_commits_once_per_batch`` fails.
"""
from __future__ import annotations

import gc
from datetime import timedelta

import httpx
import pytest
from sqlalchemy import event, select

from app.db import SessionLocal, engine
from app.models import Event, Link, RequestComment, SyncManifest, SyncOutbox, User
from app.services import items as items_svc
from app.services import lines as lines_svc
from app.services import prds as prds_svc
from app.services import project_sync_flush as flush
from app.services import project_sync_outbox as outbox
from app.services import project_sync_payload as payload
from app.services import projects as projects_svc
from app.services import requests as requests_svc
from tests.project_sync_fake import FakeConsole
from tests.test_project_sync_flush import DUE, T0, _Box, _pushes

USER_ID = "u_grph2797_bulk"


@pytest.fixture()
def db(client):
    session = SessionLocal()
    try:
        yield session
    finally:
        session.close()


@pytest.fixture(autouse=True)
def _flush_runtime():
    flush.reset_runtime()
    yield
    flush.reset_runtime()


def _statements(fn) -> list[str]:
    seen: list[str] = []

    def hook(conn, cursor, statement, parameters, context, executemany):
        seen.append(statement)

    event.listen(engine, "before_cursor_execute", hook)
    try:
        fn()
    finally:
        event.remove(engine, "before_cursor_execute", hook)
    return seen


def _reads(statements: list[str]) -> list[str]:
    return [s for s in statements if s.lstrip().upper().startswith("SELECT")]


def _project(db, tag: str = "BULK"):
    if db.get(User, USER_ID) is None:
        db.add(User(id=USER_ID, name="Bulk User", handle="bulkuser",
                    email="bulk-2797@example.test", password_hash="x"))
        db.commit()
    project = projects_svc.create_project(db, name=f"Bulk {tag}", owner_user_id=USER_ID, tag=tag)
    prd = prds_svc.create_prd(db, title="Bulk spec", project_id=project.id,
                              body="## What syncs\nItems.\n", created_by=USER_ID)
    line = lines_svc.create_line(db, project.id)
    return project, prd, line


def _grow(db, project, prd, line, count: int) -> list:
    """``count`` items that each take every per-item read the body has: a PRD or a line
    to render, a link, a status event with a known actor, and for some a ``blocked``
    status and ``kind=fix`` (what ``item_dict`` spends a statement each on)."""
    made = []
    first = None
    for n in range(count):
        item = items_svc.create_item(
            db, title=f"Grown {n}", project_id=project.id, status="next", tags=["grow"],
            description="Work.\n\n## Acceptance\n- it is sent\n",
        )
        first = first or item
        if n % 2:
            item.prd_id = prd.id
        else:
            item.line_id = line.id
            item.kind = "fix"
        if n % 3 == 0:
            item.status = "blocked"
        db.add(Link(project_id=project.id, a=item.id, b=first.id, type="dependency",
                    reason="r"))
        db.add(Link(project_id=project.id, a=item.id, b=first.id, type="found_during",
                    reason="found during"))
        db.add(Event(
            actor_type="user", actor_id=USER_ID, actor_label="x", surface="rest",
            action="update_item", target_type="item", target_id=item.id,
            project_id=project.id, meta={"status": "next"},
        ))
        made.append(item)
    db.commit()
    return made


def _refs(items) -> list[tuple[str, str]]:
    return [("item", item.key) for item in items]


# ---- the build is bulk ----------------------------------------------------------------------

def _seeded(db, count: int, tag: str = "BULK") -> tuple[str, list[tuple[str, str]]]:
    """A project of ``count`` grown items, as ``(project id, item refs)`` and nothing else.

    The session keeps rows weakly. A test that still held the PRD or the line would keep
    them in the identity map for the build, and the build's own hold on them (what makes
    ``prd_key`` and ``line_key`` free) would go untested."""
    project, prd, line = _project(db, tag)
    refs = _refs(_grow(db, project, prd, line, count))
    return project.id, refs


def _more(db, project_id: str, count: int) -> list[tuple[str, str]]:
    from app.models import Prd, Project

    project = db.get(Project, project_id)
    prd = db.scalars(select(Prd).where(Prd.project_id == project_id)).one()
    return _refs(_grow(db, project, prd, lines_svc.get_line(db, project_id), count))


def _fresh(db) -> None:
    db.expire_all()
    gc.collect()


def test_a_batch_of_100_items_costs_the_statements_of_2(db):
    project_id, small_refs = _seeded(db, 2)
    _fresh(db)
    small = _statements(lambda: payload.entities(db, project_id, small_refs))
    large_refs = small_refs + _more(db, project_id, 98)
    assert len(large_refs) == 100
    _fresh(db)
    large = _statements(lambda: payload.entities(db, project_id, large_refs))
    # The same reads, each over more rows. A per-item read adds ~100 here; the two spare
    # are for a chunk boundary, not for a query per entity.
    assert len(large) <= len(small) + 2, (len(small), len(large))
    _fresh(db)
    records = payload.entities(db, project_id, large_refs)
    assert list(records) == large_refs
    assert all(record["body"]["status_history"] and record["body"]["links"]
               for record in records.values())
    assert {record["body"]["prd_id"] is None for record in records.values()} == {True, False}
    assert {record["body"]["line_id"] is None for record in records.values()} == {True, False}


@pytest.mark.parametrize("build", ["backfill", "entity_hashes"])
def test_a_whole_project_build_does_not_grow_with_its_items(db, build):
    project_id, _refs_ = _seeded(db, 2)
    _fresh(db)
    small = _statements(lambda: getattr(payload, build)(db, project_id))
    _more(db, project_id, 98)
    _fresh(db)
    large = _statements(lambda: getattr(payload, build)(db, project_id))
    assert len(large) <= len(small) + 2, (build, len(small), len(large))


def _far_ends(db, project, other, count: int) -> list:
    """``count`` items of ``project`` that each link to an item of ``other`` (the link row
    filed under ``other``), to a request of their own, and to an id no row has."""
    made = []
    for n in range(count):
        item = items_svc.create_item(db, title=f"Near {n}", project_id=project.id,
                                     status="next")
        far = items_svc.create_item(db, title=f"Far {n}", project_id=other.id, status="next")
        ask = requests_svc.create_request(db, type_="bug", title=f"Ask {n}",
                                          project_id=project.id)
        db.add(Link(project_id=other.id, a=far.id, b=item.id, type="dependency", reason="r"))
        db.add(Link(project_id=project.id, a=item.id, b=ask.id, type="semantic", reason="r"))
        db.add(Link(project_id=project.id, a=item.id, b=f"gone_{item.id}", type="code",
                    reason="r"))
        made.append((item, far, ask))
    db.commit()
    return made


def test_a_whole_build_reads_its_links_once_whatever_the_chunk(db, monkeypatch):
    """GRPH-3442: a whole-project build names the project's items by a subquery. With ids
    cut into lists the count grew by one read per list (41 against 44 for 20 and 2,000
    items). A list of 3 puts that boundary inside a small project. Sabotage: drop
    ``whole and`` from the link read's test in ``_Bulk`` and this fails."""
    monkeypatch.setattr(payload, "_CHUNK", 3)
    project, prd, line = _project(db)
    other, _other_prd, _other_line = _project(db, tag="ELSE")
    _far_ends(db, project, other, 1)
    project_id = project.id
    del project, prd, line, other
    counts = {}
    for build in ("backfill", "entity_hashes"):
        _fresh(db)
        counts[build] = len(_reads(_statements(lambda: getattr(payload, build)(db, project_id))))
    from app.models import Project

    _far_ends(db, db.get(Project, project_id),
              db.scalars(select(Project).where(Project.tag == "ELSE")).one(), 10)
    for build, small in counts.items():
        _fresh(db)
        large = len(_reads(_statements(lambda: getattr(payload, build)(db, project_id))))
        assert large == small, (build, small, large)


def test_a_whole_build_still_names_the_far_end_of_every_link(db):
    """The subquery finds a link by its end, so a link row filed under another project is
    read, and its far end is named as the single read names it: another project's item by
    its key, a request by its key, an id no row has by itself.

    A stored id is the key the row was filed under, so both projects are re-tagged here:
    without that an end left as its stored id reads the same as one that was named."""
    project, prd, line = _project(db)
    other, _other_prd, _other_line = _project(db, tag="ELSE")
    made = _far_ends(db, project, other, 4)
    project.tag, other.tag = "NEAR", "AWAY"
    db.commit()
    whole = {(r["type"], r["id"]): r for r in payload.backfill(db, project.id)}
    for item, far, ask in made:
        assert item.key.startswith("NEAR-") and item.key != item.id
        assert far.key.startswith("AWAY-") and far.key != far.id
        assert ask.key.startswith("NEAR-R") and ask.key != ask.id
        record = whole[("item", item.key)]
        assert record["body"]["links"] == [
            {"type": "dependency", "a": far.key, "b": item.key, "reason": "r"},
            {"type": "semantic", "a": item.key, "b": ask.key, "reason": "r"},
            {"type": "code", "a": item.key, "b": f"gone_{item.id}", "reason": "r"},
        ]
        assert record == payload.entity(db, "item", item.key)
        assert record["body"] == payload._body(db, "item", item, None)
    assert payload.entity_hashes(db, project.id) == [
        (r["type"], r["id"], r["hash"]) for r in whole.values()]
    # The other project's build holds the same link from its own end.
    theirs = {(r["type"], r["id"]): r for r in payload.backfill(db, other.id)}
    item, far, _ask = made[0]
    assert theirs[("item", far.key)]["body"]["links"] == [
        {"type": "dependency", "a": far.key, "b": item.key, "reason": "r"}]
    # ``whole`` with a part of the project holds no link of an item it was not given.
    bulk = payload._Bulk(db, project.id, [item], [], [])
    assert set(bulk.links) == {item.id, far.id, _ask.id, f"gone_{item.id}"}


def test_a_batch_reads_its_own_items_events_not_the_projects_ledger(db):
    """One flush batch is a part of the project. Reading every item event of the project
    for it would load the whole audit ledger once per batch."""
    project_id, refs = _seeded(db, 20)
    _fresh(db)
    loaded: list[int] = []
    listen = lambda target, _context: loaded.append(target.id)  # noqa: E731
    event.listen(Event, "load", listen)
    try:
        records = payload.entities(db, project_id, refs[:1])
    finally:
        event.remove(Event, "load", listen)
    assert len(records[refs[0]]["body"]["status_history"]) == 1
    assert len(loaded) == 1, f"{len(loaded)} events loaded for a one-item batch"


def test_one_entity_is_built_through_the_bulk_path_too(db, monkeypatch):
    """``entity`` is the proposals read and what a caller with one id uses. It is the same
    build, so nothing is left on the per-item path."""
    project, prd, line = _project(db)
    item = _grow(db, project, prd, line, 1)[0]
    seen = []
    real = payload._body

    def spy(session, type, row, bulk=None):
        seen.append((type, bulk))
        return real(session, type, row, bulk)

    monkeypatch.setattr(payload, "_body", spy)
    assert payload.entity(db, "item", item.key) is not None
    assert payload.backfill(db, project.id)
    assert seen and all(isinstance(bulk, payload._Bulk) for _type, bulk in seen)


def test_bulk_records_are_the_records_the_single_reads_build(db):
    """The bulk reads change how the rows are fetched and nothing about the record. The
    reference is the body's own per-item path (``bulk=None``), which still issues one
    query per lookup, and ``item_dict`` for the fields the body takes from the item read."""
    project, prd, line = _project(db)
    items = _grow(db, project, prd, line, 5)
    request = requests_svc.create_request(db, type_="bug", title="Ask", project_id=project.id)
    comment = RequestComment(id="rcom_grph2797", request_id=request.id, body="hello",
                             author_user_id=USER_ID)
    db.add(comment)
    db.commit()
    refs = _refs(items) + [("prd", prd.key), ("comment", comment.id)]
    wait = items_svc.create_item(
        db, title="Need a decision", project_id=project.id, status="blocked",
        tags=["wait:decision"], question="Ship it?", options=["yes", "no"],
    )
    refs += [("item", wait.key), ("wait", wait.key)]
    # A confirmed entity keeps its confirmed version; a pending capture moves the version.
    first = payload.entity(db, "item", items[0].key)
    db.add(SyncManifest(project_id=project.id, entity_type="item", entity_id=items[0].key,
                        version=41, hash=first["hash"], confirmed_at=T0))
    db.add(SyncManifest(project_id=project.id, entity_type="item", entity_id=items[1].key,
                        version=7, hash="sha256:stale", confirmed_at=T0))
    db.add(SyncOutbox(project_id=project.id, entity_type="item", entity_id=items[1].key,
                      version=3, hash="h", dirty_at=T0, first_dirty_at=T0))
    db.commit()

    records = payload.entities(db, project.id, refs)
    assert list(records) == refs
    assert records[("item", items[0].key)]["version"] == 41
    assert records[("item", items[1].key)]["version"] == outbox.wire_version(7, 3)
    assert records[("item", items[2].key)]["version"] == outbox.wire_version(0, 1)
    for (type, id), record in records.items():
        assert record == payload.entity(db, type, id), (type, id)
        row = payload._load(db, type, id)
        assert record["body"] == payload._body(db, type, row, None), (type, id)
        assert record["hash"] == payload.content_hash(record["body"])
    for item in items:
        body = records[("item", item.key)]["body"]
        rendered = items_svc.item_dict(item)
        for field in ("title", "evidence", "tags", "touchpoints", "status", "kind",
                      "prd_id", "line_id"):
            assert body[field] == rendered[field], field
    assert records[("item", items[1].key)]["body"]["prd_id"] == prd.key
    assert records[("item", items[0].key)]["body"]["line_id"] == line.key

    whole = payload.backfill(db, project.id)
    assert [(r["type"], r["id"]) for r in whole] == [
        (r["type"], r["id"]) for r in (payload.entity(db, w["type"], w["id"]) for w in whole)]
    assert all(r == payload.entity(db, r["type"], r["id"]) for r in whole)
    assert payload.entity_hashes(db, project.id) == [
        (r["type"], r["id"], r["hash"]) for r in whole]


def test_a_ref_that_names_nothing_here_has_no_record(db):
    project, prd, line = _project(db)
    other, other_prd, other_line = _project(db, tag="ELSE")
    mine = _grow(db, project, prd, line, 1)[0]
    theirs = _grow(db, other, other_prd, other_line, 1)[0]
    refs = [("item", mine.key), ("item", theirs.key), ("item", "BULK-99999"),
            ("wait", mine.key), ("comment", "rc_missing"), ("prd", "BULK-P999")]
    assert list(payload.entities(db, project.id, refs)) == [("item", mine.key)]
    assert payload.entities(db, "p_missing_2797", refs) == {}
    with pytest.raises(ValueError):
        payload.entities(db, project.id, [("secret", "x")])


# ---- the flush pass ---------------------------------------------------------------------------

def _dirty_items(db, count: int, start: int = 0) -> list:
    made = []
    for n in range(start, start + count):
        item = items_svc.create_item(db, project_id="core", title=f"Flush {n}", status="next")
        db.add(Event(
            actor_type="system", actor_id="", actor_label="seed", surface="rest",
            action="update_item", target_type="item", target_id=item.id,
            project_id="core", meta={"status": "next"},
        ))
        outbox.capture(db, project_id="core", entity_type="item", entity_id=item.key,
                       change_class=outbox.CHANGE_STATUS, now=T0)
        made.append(item)
    db.commit()
    return made


def _outbox_ids(db) -> set[str]:
    db.expire_all()
    return set(db.scalars(select(SyncOutbox.entity_id).where(
        SyncOutbox.project_id == "core")).all())


def test_a_flush_pass_reads_the_same_for_100_due_items_as_for_2(db, monkeypatch):
    """THE CALL. ``entities`` being bulk proves nothing if the flusher still asks for one
    record at a time. Writes are per row by nature (a manifest and an outbox delete each),
    so the reads are what is compared."""
    monkeypatch.setattr(flush.settings, "sync_flush_bytes_per_min", 64 * 1024 * 1024)
    box = _Box(db, FakeConsole())
    _dirty_items(db, 2)
    small = _reads(_statements(lambda: box.at(DUE)))
    assert _outbox_ids(db) == set()
    _dirty_items(db, 100, start=2)
    later = DUE + timedelta(minutes=5)
    large = _reads(_statements(lambda: box.at(later)))
    assert _outbox_ids(db) == set()
    assert len(_pushes(box.wire.events)) == 2  # one request each: 100 fit one batch
    assert len(large) <= len(small) + 2, (len(small), len(large))


def test_a_flush_pass_commits_once_per_batch(db, monkeypatch):
    """Five due items, two to a batch: three builds, and no two of them in one transaction.

    No request goes out inside a transaction either (the contract read, the level report
    and the pushes), so the pass is never ``idle in transaction`` for the length of a
    console call, and never holds a snapshot from the first read of a backlog to the last
    confirmation."""
    monkeypatch.setattr(flush, "BATCH_ENTITIES", 2)
    box = _Box(db, FakeConsole())
    items = _dirty_items(db, 5)
    builds: list = []  # the transactions themselves: an id can be reused once one is freed
    requests: list[tuple[str, bool]] = []
    committed: list[int] = []
    real = flush.payload_entities

    def build(session, project_id, refs):
        builds.append(session.get_transaction())
        assert len(refs) <= 2
        return real(session, project_id, refs)

    def on_request(request: httpx.Request) -> None:
        requests.append((request.url.path, db.in_transaction()))
        if request.url.path == "/api/sync/project-entities":
            # What the earlier batches confirmed is already durable: another session sees it.
            with SessionLocal() as other:
                committed.append(len(other.scalars(select(SyncManifest.entity_id).where(
                    SyncManifest.project_id == "core")).all()))

    inner = box.wire.handle_request

    def handle(request):
        on_request(request)
        return inner(request)

    monkeypatch.setattr(flush, "payload_entities", build)
    monkeypatch.setattr(box.wire, "handle_request", handle)
    assert box.at(DUE) == 3
    assert len(builds) == 3 and all(txn is not None for txn in builds)
    assert len({id(txn) for txn in builds}) == 3, "a batch shared a transaction"
    paths = [path for path, _open in requests]
    assert paths.count("/api/sync/project-entities") == 3
    assert "/api/sync/contract" in paths
    assert [path for path, open_ in requests if open_] == [], requests
    assert committed == [0, 2, 4]
    assert _outbox_ids(db) == set()
    assert flush.RELEASE_BEFORE_REQUEST not in db.info  # the pass's setting ends with it
    stored = {key for key in (item.key for item in items)}
    assert set(db.scalars(select(SyncManifest.entity_id).where(
        SyncManifest.project_id == "core")).all()) == stored


def test_a_backlog_of_no_ops_is_committed_a_batch_at_a_time(db, monkeypatch):
    """Rows the console already holds are dropped without a send. A long run of them is
    still a batch per transaction, not one transaction for the whole backlog."""
    monkeypatch.setattr(flush, "BATCH_ENTITIES", 2)
    box = _Box(db, FakeConsole())
    items = _dirty_items(db, 5)
    assert box.at(DUE) == 3
    for item in items:  # dirty again, body unchanged
        outbox.capture(db, project_id="core", entity_type="item", entity_id=item.key,
                       change_class=outbox.CHANGE_EDIT, now=DUE)
    db.commit()
    builds: list = []
    real = flush.payload_entities

    def build(session, project_id, refs):
        builds.append(session.get_transaction())
        return real(session, project_id, refs)

    monkeypatch.setattr(flush, "payload_entities", build)
    pushes = len(_pushes(box.wire.events))
    assert box.at(DUE + timedelta(minutes=5)) == 0
    assert len(_pushes(box.wire.events)) == pushes
    assert len(builds) == 3 and len({id(txn) for txn in builds}) == 3
    assert _outbox_ids(db) == set()


def test_a_contract_refusal_on_a_push_parks_the_rows_not_yet_read(db, monkeypatch):
    """The whole project parks on a contract refusal, including the batches the pass had
    not built yet. Parking only what was read would send the rest on the next pass."""
    monkeypatch.setattr(flush, "BATCH_ENTITIES", 2)
    box = _Box(db, FakeConsole())
    items = _dirty_items(db, 5)
    box.wire.on_push = lambda request, inner: httpx.Response(
        422, json={"detail": "contract", "field": "version", "version": "9"})
    assert box.at(DUE) == 0
    db.expire_all()
    rows = db.scalars(select(SyncOutbox).where(SyncOutbox.project_id == "core")).all()
    assert {row.entity_id for row in rows} == {item.key for item in items}
    assert {row.parked_reason for row in rows} == {"contract"}
    assert {row.parked_contract for row in rows} == {"9"}


def test_host_and_recommendations_read_in_bulk_with_the_details_gate_open(db, monkeypatch):
    """GRPH-3445: a whole build reads the rulings and the host agents in one statement each,
    however many questions it carries. Sabotage: read them per item and this grows by dozens."""
    from app.models import Agent, Ruling
    from app.services import links as links_svc
    from app.services import rulings as rulings_svc

    for name in ("holders_allowed", "triage_facts_allowed", "detail_fields_allowed"):
        monkeypatch.setattr(payload, name, lambda db, pid: True)
    project_id, _refs_ = _seeded(db, 2)

    def questions(start, count):
        for n in range(start, start + count):
            agent = Agent(id=f"CORE-B{n}", project_id=project_id, number=5000 + n,
                          label="a", capabilities={"host": f"h{n}"})
            db.add(agent)
            ticket = items_svc.create_item(db, project_id=project_id, title=f"t{n}",
                                           status="in_progress")
            wait = items_svc.create_item(db, project_id=project_id, title=f"w{n}",
                                         status="blocked", question="Which?", options=["a"])
            links_svc.create_link(db, a=ticket.id, b=wait.id, type_="dependency",
                                  project_id=project_id)
            ticket.claimed_by = agent.id
            db.add(Ruling(project_id=project_id, item_id=wait.id, kind="recommend",
                          question_version=rulings_svc.question_version(wait), option="a",
                          reason="r", nothing_recorded="n"))
        db.commit()

    questions(0, 2)
    _fresh(db)
    small = _statements(lambda: payload.backfill(db, project_id))
    questions(2, 40)
    _fresh(db)
    large = _statements(lambda: payload.backfill(db, project_id))
    assert len(large) <= len(small) + 2, (len(small), len(large))
    got = {r["body"].get("host") for r in payload.backfill(db, project_id)}
    assert {"h0", "h1"} <= got
    assert sum(1 for s in large if "FROM rulings" in s) == 1
