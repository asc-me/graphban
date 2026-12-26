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

