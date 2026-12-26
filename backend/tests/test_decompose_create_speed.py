"""decompose_prd(create=true) files a PRD's tasks in one pass, not one project read per task.

GRPH-3139. On the server, filing 5 tasks took 288 s and 12 took 345 s, nearly all in
`create`. Each filed task linked itself to every open item sharing a touchpoint through
`create_link`, which committed per link; every commit expired the session, so the next
row of the project list reloaded. Tasks were also committed one at a time, so a drain
could claim one before its dependency links were written (GRPH-3122).
"""
from app.db import SessionLocal
from app.providers.stub import StubEmbedder
from app.services import clustering
from app.services import items as items_svc
from app.services import prds as prd_svc
from tests.prd_approve import approve_id

_HUB = "backend/app/services/hub.py"


def _body(n: int) -> str:
    secs = "".join(f"## Part {i}\nPart {i} builds its own module.\n\n" for i in range(n))
    acc = "".join(f"### Part {i}\n- part {i} works\n" for i in range(n))
    return f"# Many\n\n{secs}## Acceptance\n{acc}"


def _touchpoints(n: int) -> dict[str, list[str]]:
    return {f"Part {i}": [_HUB, f"backend/app/services/part{i}.py"] for i in range(n)}


def _approved_prd(client, auth, n: int, open_items: int = 6) -> dict:
    prd = client.post("/api/prds", json={"title": f"Many {n}", "body": _body(n)},
                      headers=auth).json()
    db = SessionLocal()
    try:
        for i in range(open_items):
            items_svc.create_item(db, title=f"open {n}-{i}", touchpoints=[_HUB],
                                  project_id=prd["project_id"])
    finally:
        db.close()
    approve_id(prd["id"])
    return prd


def _create(prd: dict, n: int) -> dict:
    db = SessionLocal()
    try:
        return prd_svc.decompose(db, prd_svc.get_prd(db, prd["id"]), create=True,
                                 touchpoints=_touchpoints(n))
    finally:
        db.close()


def _no_search(monkeypatch):
    monkeypatch.setattr("app.services.code_graph.search_code", lambda *a, **k: [])
    monkeypatch.setattr(prd_svc, "_RESOLUTION_BY_PRD", {})


def test_the_timing_log_names_each_part_of_create(client, auth, monkeypatch):
    _no_search(monkeypatch)
    prd = _approved_prd(client, auth, 3)
    out = _create(prd, 3)
    assert len(out["created"]) == 3
    phases = out["timings"]["phases"]
    for part in ("insert", "duplicate_check", "citations", "related_links", "activity",
                 "dependency_links", "commit"):
        assert f"create.{part}" in phases, (part, sorted(phases))
    assert phases["create.insert"] > 0
    assert phases["create.related_links"] > 0


def test_the_project_is_read_for_code_links_once_per_call(client, auth, monkeypatch):
    """Sabotage: link each item as `create_item` files it (drop `defer_code_links`) and
    the reads grow with the tasks."""
    _no_search(monkeypatch)
    reads: list[int] = []
    real = clustering.sync_code_links_many

    def counting(db, items, *a, **k):
        reads.append(len(items))
        return real(db, items, *a, **k)

    monkeypatch.setattr(clustering, "sync_code_links_many", counting)
    counts = {}
    for n in (5, 10):
        prd = _approved_prd(client, auth, n)
        reads.clear()
        out = _create(prd, n)
        assert len(out["created"]) == n
        counts[n] = len(reads)
        assert reads == [n], reads
    assert counts[5] == counts[10] == 1
    # Every task still links to the open items on the hub, and to the other tasks.
    db = SessionLocal()
    try:
        item = db.get(prd_svc.Item, out["created"][0])
        links = clustering._links_for(db, item.id)
        peers = {it.id for it in items_svc.list_items(db, project_id=item.project_id)
                 if _HUB in (it.touchpoints or []) and it.status != "done"} - {item.id}
        # The other tasks of the call share the hub too; the call orders those by a
        # dependency link, which stands in for the code link.
        assert peers <= set(links)
        assert all("code" in links[p] for p in peers - set(out["created"]))
    finally:
        db.close()


def test_filing_makes_no_provider_call_per_task(client, auth, monkeypatch):
    """A counting fake embedder: filing twelve tasks calls it no more than filing five."""
    _no_search(monkeypatch)
    calls = {"n": 0}
    real_embed, real_many = StubEmbedder.embed, StubEmbedder.embed_many

    def embed(self, text):
        calls["n"] += 1
        return real_embed(self, text)

    def embed_many(self, texts):
        calls["n"] += 1
        return real_many(self, texts)

    monkeypatch.setattr(StubEmbedder, "embed", embed)
    monkeypatch.setattr(StubEmbedder, "embed_many", embed_many)
    seen = {}
    for n in (5, 12):
        prd = _approved_prd(client, auth, n)
        calls["n"] = 0
        out = _create(prd, n)
        assert len(out["created"]) == n
        seen[n] = calls["n"]
    assert seen[12] == seen[5], seen


def test_no_task_is_claimable_until_the_call_has_written_its_links(client, auth, monkeypatch):
    """Sabotage: drop `hold_commits` from `_filing` and the tasks filed first are claimable
    while the rest are still being filed."""
    _no_search(monkeypatch)
    n = 5
    prd = _approved_prd(client, auth, n, open_items=0)
    real = items_svc.create_item
    seen: list[list[str]] = []

    def create_item(db, **kw):
        item = real(db, **kw)
        if kw.get("prd_id"):
            other = SessionLocal()
            try:
                ready = items_svc._ready_candidates(
                    other, prd["project_id"], items_svc.DEFAULT_LEASE_SECONDS)
                seen.append([it.id for it in ready if it.prd_id])
            finally:
                other.close()
        return item

    monkeypatch.setattr(items_svc, "create_item", create_item)
    out = _create(prd, n)
    assert len(out["created"]) == n
    assert len(seen) == n
    assert seen == [[]] * n, seen
    db = SessionLocal()
    try:
        ready = items_svc._ready_candidates(db, prd["project_id"],
                                            items_svc.DEFAULT_LEASE_SECONDS)
        assert {it.id for it in ready} & set(out["created"])
    finally:
        db.close()



def test_a_rollback_inside_create_fails_the_call_and_files_nothing(client, auth, monkeypatch):
    """A service that rolls the session back while create holds its commits would drop the
    tasks filed so far, and the call would go on and report them. It raises instead.

    Sabotage: leave `db.rollback` alone in `hold_commits` and the call returns five
    created ids of which the first rows do not exist.
    """
    import pytest
    from sqlalchemy import select

    from app.services import links as links_svc

    _no_search(monkeypatch)
    prd = _approved_prd(client, auth, 5, open_items=0)
    real = links_svc.create_link
    calls = {"n": 0}

    def create_link(db, **kw):
        calls["n"] += 1
        if calls["n"] == 1:
            db.rollback()
        return real(db, **kw)

    monkeypatch.setattr(links_svc, "create_link", create_link)
    db = SessionLocal()
    try:
        with pytest.raises(items_svc.HeldCommitRollback):
            prd_svc.decompose(db, prd_svc.get_prd(db, prd["id"]), create=True,
                              touchpoints=_touchpoints(5))
        assert calls["n"] == 1
        # The hold is over: the session commits and rolls back for real again.
        db.rollback()
        assert db.commit.__func__ is type(db).commit
        assert db.rollback.__func__ is type(db).rollback
    finally:
        db.close()
    other = SessionLocal()
    try:
        assert list(other.scalars(select(prd_svc.Item).where(
            prd_svc.Item.prd_id == prd["id"]))) == []
    finally:
        other.close()
    monkeypatch.setattr(links_svc, "create_link", real)
    out = _create(prd, 5)
    assert len(out["created"]) == 5


def test_a_savepoint_still_undoes_one_write_while_commits_are_held(client, auth):
    """What `hold_commits` tells a service to use instead of `db.rollback()`."""
    import pytest

    prd = client.post("/api/prds", json={"title": "Hold", "body": _body(1)},
                      headers=auth).json()
    pid = prd["project_id"]
    db = SessionLocal()
    try:
        with items_svc.hold_commits(db):
            kept = items_svc.create_item(db, title="kept", project_id=pid)
            with pytest.raises(ValueError):
                with db.begin_nested():
                    items_svc.create_item(db, title="undone", project_id=pid, commit=False)
                    raise ValueError("undo this one")
            with pytest.raises(items_svc.HeldCommitRollback):
                db.rollback()
            kept_id = kept.id
        db.commit()
    finally:
        db.close()
    other = SessionLocal()
    try:
        titles = {it.title for it in items_svc.list_items(other, project_id=pid)}
        assert "kept" in titles and "undone" not in titles
        assert other.get(prd_svc.Item, kept_id) is not None
    finally:
        other.close()


def test_create_item_without_commit_leaves_the_transaction_to_its_caller(client, auth):
    """`commit=False` used to be committed anyway by the item's `code` links.

    Sabotage: call `sync_code_links(db, item)` without `commit=commit` in `create_item`
    and the item is visible to the second session before its caller commits.
    """
    from sqlalchemy import select

    from app.models import Link

    prd = client.post("/api/prds", json={"title": "Caller", "body": _body(1)},
                      headers=auth).json()
    pid = prd["project_id"]
    db = SessionLocal()
    other = SessionLocal()
    try:
        peer = items_svc.create_item(db, title="peer", touchpoints=[_HUB], project_id=pid)
        peer_id = peer.id
        item = items_svc.create_item(db, title="uncommitted", touchpoints=[_HUB],
                                     project_id=pid, commit=False)
        item_id = item.id
        # The link is written, in the caller's transaction.
        assert "code" in clustering._links_for(db, item_id)[peer_id]
        assert other.get(prd_svc.Item, item_id) is None
        assert other.scalars(select(Link).where(Link.a == item_id)).first() is None
        other.rollback()
        db.rollback()
        assert db.get(prd_svc.Item, item_id) is None
        assert db.scalars(select(Link).where(Link.a == item_id)).first() is None
        # And the caller's commit lands the item and its link together.
        item = items_svc.create_item(db, title="committed", touchpoints=[_HUB],
                                     project_id=pid, commit=False)
        item_id = item.id
        db.commit()
        assert other.get(prd_svc.Item, item_id) is not None
        assert other.scalars(select(Link).where(
            Link.a == item_id, Link.b == peer_id, Link.type == "code")).first() is not None
    finally:
        other.close()
        db.close()


def _postgres() -> bool:
    from app.db import engine

    return engine.dialect.name == "postgresql"


def test_the_mint_lock_does_not_hold_up_a_row_that_only_references_the_project(client, auth):
    """A create holds the project's mint lock from its first task to its commit. Another
    session inserting a row that references the project must not wait for that, and a
    second minter still must. Postgres only: SQLite has no row lock, and serializes
    every writer at the database.

    `lock_timeout` turns a wait into an error, so a regression fails here instead of
    hanging the shard. Sabotage: `with_for_update()` without `key_share=True` in
    `keys._lock_project` and the insert times out.
    """
    import pytest
    from sqlalchemy import text
    from sqlalchemy.exc import OperationalError

    from app.models import Link
    from app.services import keys

    if not _postgres():
        pytest.skip("row locks are Postgres only")
    prd = client.post("/api/prds", json={"title": "Lock", "body": _body(1)},
                      headers=auth).json()
    pid = prd["project_id"]
    holder = SessionLocal()
    other = SessionLocal()
    try:
        a = items_svc.create_item(holder, title="a", project_id=pid).id
        b = items_svc.create_item(holder, title="b", project_id=pid).id
        keys.mint(holder, pid, "item")  # the lock a create holds until it commits
        other.execute(text("SET LOCAL lock_timeout = '3s'"))
        other.add(Link(project_id=pid, a=a, b=b, type="semantic", reason="while locked",
                       confidence=1.0))
        other.commit()
        other.execute(text("SET LOCAL lock_timeout = '500ms'"))
        with pytest.raises(OperationalError):
            keys.mint(other, pid, "item")
        other.rollback()
    finally:
        holder.rollback()
        other.close()
        holder.close()
