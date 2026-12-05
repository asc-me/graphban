"""GRPH-2212 — the six reads the 2026-12-04 re-walk timed at 7–16 s each.

Time-to-first-byte on the box (about 2,090 items): `/api/links` 15.8 s, `/api/memory/queues`
14.1 s, `/api/memory/stale` 12.5 s, `/api/memory/candidates/scored` 9.9 s,
`/api/memory/lessons` 8.6 s, `/api/projects/{id}/triage` 6.8 s.

Two assertions per route, on a fixture the size the box was measured at (2,000 items, 2,000
shards, 1,000 links):

- **Under 2 s of the server's own time, counted as work.** The acceptance bar, and a ceiling
  the pre-change code is many times above. Measured as the function calls the threads that
  serve the request make (`_serving_calls`: a per-thread `sys.setprofile` on the TestClient's
  event-loop thread for the length of the ASGI call, and on each worker thread for each sync
  endpoint/dependency call it runs for this request), against `CALL_BUDGET`, 2 s at the
  slowest call rate these routes run at. Not a clock of any kind:
  - wall clock read 3–25 s on the shared CI hosts (up to six jobs at once, each with four
    xdist workers and its own Postgres) while it was 0.1–0.6 s here;
  - `time.process_time` (GRPH-2222) counts every thread in the pytest process — leftover
    threads, BLAS pools, background loops from earlier tests — so it read 0.3 s or 65 s
    depending on which files shared the shard;
  - `time.thread_time` on the serving threads (GRPH-2230) still read 3.42 s (queues) and
    7.0 s (triage) on CI for routes that take about 0.3 s of it here. Measured on Linux
    (python:3.12, this lock) the same reading moves 1.2–1.5x under 16 busy processes on
    8 cores, 1.5x under memory-bandwidth load, and not at all beside threads contending
    for the GIL; garbage collection inside the call is at most 0.16 s and the event-loop
    thread's share at most 0.1 s. What is left is the runner's own accounting: on an
    oversubscribed VM a thread's CPU clock keeps running while its vCPU is preempted by the
    hypervisor, so it is the host's load again, one layer down.
  A call count is the same number on every host (AGENTS.md: a load-sensitive red is a test
  defect; the fix asserts a cost, never a bigger budget or a retry). It is blind to work done
  inside one C call; the C work these routes do is SQL, which the next bullet counts, and
  numpy, which `test_similarity_products_stay_out_of_blas` keeps off multi-threaded BLAS.
- **Statement count flat in the data.** The same call on a fixture a quarter the size runs the
  same number of statements (within a small constant for rows whose presence changes which
  branch runs). A per-row lookup is what made these slow, and a count is the load-insensitive
  way to say it cannot come back (AGENTS.md: a wall-clock budget alone is a test defect).
"""
from __future__ import annotations

import ast
import contextvars
import random
import sys
import threading
import time
from collections import Counter
from contextlib import contextmanager
from datetime import timedelta
from pathlib import Path

import pytest
from sqlalchemy import event

N_ITEMS, N_SHARDS, N_LINKS, N_REQUESTS, N_NODES = 2000, 2000, 1000, 100, 1500
#: The acceptance bar: 2 s of the server's own time.
BUDGET_S = 2.0
#: The bar as work rather than time (GRPH-2230). The threads serving these routes made 1.8–11
#: million function calls per CPU second on a quiet machine (lessons and scored the slowest,
#: triage the fastest); at the slow end, 2 s is 4 million. The routes themselves make 0.25–2.4
#: million on the big fixture (triage the most), and the busy loop in the sabotage test below
#: made 12 million when it spun for 2.2 s.
CALLS_PER_S = 2_000_000
CALL_BUDGET = int(BUDGET_S * CALLS_PER_S)

_WORDS = ("cache migration router fixture lease review token schema index vector shard "
          "triage collision blocker sweep pool session payload embed judge stale wave seat "
          "credential branch commit render badge queue lesson outcome cluster").split()


class _Count:
    """Statements the engine runs — the counter `tests/test_query_counts.py` uses."""

    def __init__(self, engine):
        self.engine, self.n, self.sql = engine, 0, []

    def _hit(self, conn, cursor, statement, *a, **k):
        self.n += 1
        self.sql.append(" ".join(statement.split())[:110])

    def __enter__(self):
        event.listen(self.engine, "before_cursor_execute", self._hit)
        return self

    def __exit__(self, *exc):
        event.remove(self.engine, "before_cursor_execute", self._hit)


def _text(rng: random.Random, n: int = 14) -> str:
    return " ".join(rng.choice(_WORDS) for _ in range(n))


def seed(project: str, *, items: int, shards: int, links: int, requests: int, nodes: int,
         seed_: int = 7) -> None:
    """Rows in the shapes the slow routes read, inserted in bulk (the services would take
    minutes at this size, and the cost under test is the READ)."""
    from app.db import SessionLocal
    from app.models import CodeNode, Item, Link, MemoryShard, Request
    from app.providers import get_embedder
    from app.services.items import STATUSES
    from app.models import utcnow

    rng = random.Random(seed_)
    now = utcnow()
    texts = [_text(rng) for _ in range(shards)]
    vecs = get_embedder().embed_many(texts)  # before the session: the span write commits
    paths = [f"backend/app/{rng.choice(_WORDS)}/{rng.choice(_WORDS)}.py" for _ in range(nodes)]
    db = SessionLocal()
    try:
        for i, path in enumerate(dict.fromkeys(paths)):
            db.add(CodeNode(id=f"cn_{project}_{i}", project_id=project, path=path,
                            content_hash=f"sha256:{i}"))
        item_ids = []
        statuses = [s for s in STATUSES]
        for i in range(items):
            iid = f"{project}-I{i}"
            item_ids.append(iid)
            st = statuses[i % len(statuses)]
            db.add(Item(
                id=iid, project_id=project, number=10_000 + i, title=_text(rng, 6),
                description=_text(rng, 30), status=st, tags=[rng.choice(_WORDS)],
                # Most at a node the graph has, some at one it does not (`gone`).
                touchpoints=[rng.choice(paths) if i % 5 else
                             f"backend/app/{rng.choice(_WORDS)}/{rng.choice(_WORDS)}.py"],
                blocker="waiting on a person" if st == "blocked" and i % 2 else "",
            ))
        db.flush()
        for i in range(links):
            a, b = rng.sample(item_ids, 2)
            db.add(Link(project_id=project, a=a, b=b,
                        type=("dependency", "code", "semantic")[i % 3], reason=_text(rng, 5)))
        for i, (t, v) in enumerate(zip(texts, vecs)):
            status = "candidate" if i % 3 == 0 else "published"
            db.add(MemoryShard(
                id=f"{project}-S{i}", project_id=project, text=t, embedding=v,
                status=status, origin=f"agent:{project}-A{i % 40}",
                item_id=item_ids[i % len(item_ids)] if items and i % 2 else None,
                scope="item" if i % 2 else "global", source="add_memory",
                created_at=now - timedelta(days=(i % 200)),
                # Half carry a publish-time baseline, so `changed` is computed, not skipped.
                cited_code_hashes={paths[i % len(paths)]: "sha256:old"} if i % 4 == 1 else None,
            ))
        for i in range(requests):
            db.add(Request(id=f"{project}-R{i}", project_id=project, number=10_000 + i,
                           type="bug", title=_text(rng, 6), detail=_text(rng, 20),
                           status="new"))
        db.commit()
    finally:
        db.close()


ROUTES = {
    "links": "/api/links?project_id={p}",
    "memory_queues": "/api/memory/queues?project_id={p}",
    "memory_stale": "/api/memory/stale?project_id={p}",
    "memory_scored": "/api/memory/candidates/scored?project_id={p}",
    "memory_lessons": "/api/memory/lessons?project_id={p}",
    "triage": "/api/projects/{p}/triage",
}


def _project(client, auth, name: str) -> str:
    return client.post("/api/projects", json={"name": name}, headers=auth).json()["id"]


#: Set for the length of one request's ASGI call; worker threads inherit it through the
#: context anyio copies into `to_thread.run_sync`, so only this request's calls are counted.
_serving: contextvars.ContextVar[list[int] | None] = contextvars.ContextVar(
    "route_latency_serving", default=None)


@contextmanager
def _counting(acc: list[int]):
    """Count, into `acc`, every Python and C function call the CURRENT thread makes inside
    the block. `sys.setprofile` is per-thread, so no other thread's work can reach it."""
    n = [0]

    def profile(frame, event, arg):
        if event == "call" or event == "c_call":
            n[0] += 1

    prev = sys.getprofile()
    sys.setprofile(profile)
    try:
        yield
    finally:
        sys.setprofile(prev)
        acc[0] += n[0]


@contextmanager
def _serving_calls(client):
    """Function calls made by the threads serving requests made inside the block — the
    event-loop thread the TestClient runs the app on, and the anyio worker threads FastAPI
    runs sync endpoints and dependencies on — and by no other thread in the process
    (GRPH-2222, GRPH-2230). Yields a one-element list holding the total."""
    import anyio.to_thread

    spent = [0]
    transport = client._transport
    asgi, real_run_sync = transport.app, anyio.to_thread.run_sync

    async def app(scope, receive, send):
        token = _serving.set(spent)
        try:
            with _counting(spent):
                await asgi(scope, receive, send)
        finally:
            _serving.reset(token)

    async def run_sync(func, *args, **kwargs):
        def counted(*a):
            acc = _serving.get()  # read in the worker, under the copied context
            if acc is None:
                return func(*a)
            with _counting(acc):
                return func(*a)

        return await real_run_sync(counted, *args, **kwargs)

    transport.app, anyio.to_thread.run_sync = app, run_sync
    try:
        yield spent
    finally:
        transport.app, anyio.to_thread.run_sync = asgi, real_run_sync


def _call(client, auth, url: str):
    from app.db import engine

    with _Count(engine) as count, _serving_calls(client) as spent:
        r = client.get(url, headers=auth)
    assert r.status_code == 200, r.text
    return r.json(), count, spent[0]


def _burn(calls: int) -> int:
    """Make `calls` function calls — a fixed amount of work, whatever the host's speed."""
    for _ in range(calls):
        abs(0)
    return calls


def test_the_budget_counts_the_request_not_its_neighbours(client, auth, monkeypatch):
    """A thread working beside the request — what an earlier test in the same xdist worker
    leaves behind — is not the route's cost. The neighbour makes twice the budget's calls
    while the request is in flight (the route waits on it, idle), and the meter must not
    count them."""
    from app.services import memory

    real = memory.list_lessons
    made = []

    def beside_a_busy_thread(*a, **k):
        t = threading.Thread(target=lambda: made.append(_burn(2 * CALL_BUDGET)), daemon=True)
        t.start()
        t.join()  # the serving thread sleeps; only the neighbour burns
        return real(*a, **k)

    monkeypatch.setattr(memory, "list_lessons", beside_a_busy_thread)
    p = _project(client, auth, "Latency neighbour")
    _, _, calls = _call(client, auth, ROUTES["memory_lessons"].format(p=p))
    assert made == [2 * CALL_BUDGET]  # the neighbour ran, inside the window
    assert calls < CALL_BUDGET / 4, calls


def test_the_budget_still_counts_a_route_that_burns_cpu(client, auth, monkeypatch):
    """The meter is not blind: a busy loop inside the route (the GRPH-2212 sabotage, in
    `list_lessons`) runs on the worker thread serving the request and is counted in full."""
    from app.services import memory

    real = memory.list_lessons

    def burning(*a, **k):
        _burn(CALL_BUDGET)
        return real(*a, **k)

    monkeypatch.setattr(memory, "list_lessons", burning)
    p = _project(client, auth, "Latency burner")
    _, _, calls = _call(client, auth, ROUTES["memory_lessons"].format(p=p))
    assert calls >= CALL_BUDGET, calls


def _population(route: str, body) -> int:
    """How many rows the read returned — so a flat count is flat over a full page, not an
    empty one (an empty page is flat for free)."""
    if route == "memory_queues":
        return sum(q["count"] or 0 for q in body.values())
    if route == "memory_lessons":
        return body["total"]
    if route == "triage":
        return len(body["rows"])
    return len(body)


@pytest.mark.parametrize("route", sorted(ROUTES))
def test_the_read_is_bounded_and_answers_inside_the_budget(client, auth, route):
    small = _project(client, auth, "Latency small")
    big = _project(client, auth, "Latency big")
    q = 4
    seed(small, items=N_ITEMS // q, shards=N_SHARDS // q, links=N_LINKS // q,
         requests=N_REQUESTS // q, nodes=N_NODES // q)
    seed(big, items=N_ITEMS, shards=N_SHARDS, links=N_LINKS, requests=N_REQUESTS,
         nodes=N_NODES, seed_=11)

    little, few, _ = _call(client, auth, ROUTES[route].format(p=small))
    body, many, calls = _call(client, auth, ROUTES[route].format(p=big))

    assert _population(route, body) > _population(route, little) > 0, route
    # Flat in the data: four times the rows cost no more statements. Before GRPH-2212 these
    # were 5,004 (links), 2,365 (queues), 3,285 (stale), 173 (scored) and 1,347 (lessons) on
    # the big project — a statement or more per row.
    assert many.n <= few.n + 2, (route, few.n, many.n, Counter(many.sql) - Counter(few.sql))
    assert calls < CALL_BUDGET, (route, calls)


def test_triage_asks_the_pair_test_only_of_pairs_that_can_relate(client, auth, monkeypatch):
    """Triage was CPU, not statements: 28 of them, and the collision partition asking the pair
    test of every pair of open items. Counted rather than timed, so a loaded runner cannot
    pass or fail it — measured on this fixture, 378,324 pair tests before GRPH-2212 and 443
    after, so the bound below (one per item) sits far from both."""
    from app.services import collision

    asked = {"n": 0}
    real = collision._reasons

    def counted(a, b):
        asked["n"] += 1
        return real(a, b)

    monkeypatch.setattr(collision, "_reasons", counted)
    big = _project(client, auth, "Latency triage")
    seed(big, items=N_ITEMS, shards=0, links=N_LINKS, requests=N_REQUESTS, nodes=N_NODES)
    body, _, _ = _call(client, auth, ROUTES["triage"].format(p=big))
    collisions = [r for r in body["rows"] if r.get("kind") == "collision"]
    assert collisions, "no collision rows: the partition found nothing to cluster"
    assert 0 < asked["n"] < N_ITEMS, asked["n"]


_AREAS = [
    "backend/app/services/fleet.py", "backend/app/services/items.py", "backend/app/services",
    "backend/app/services/", "backend/app/services/*", "backend/app/services/*.py",
    "backend/app/services/fl*.py", "backend/app/routers/memory.py", "backend/app/routers",
    "backend/tests/*", "backend/tests/test_items.py", "backend/tests/conftest.py",
    "backend/tests/test_prd*.py", "backend/tests/test_prd_links.py", "backend/tests/**",
    "backend/alembic/versions/0249_x.py", "backend/alembic/versions/0250_y.py",
    "backend/alembic/versions", "web/src/views/Home.tsx", "web/src/views/Links.tsx",
    "web/src/views", "web/src/views/?ome.tsx", "Makefile", "docs", " backend/app/services ",
    "backend/app/services/fleet.py::claim", "", "web/src/lib/api.ts", "infra/deploy/",
]


def _brute_partition(ids, areas, predicted, hards):
    """`_partition` asking the pair test of EVERY pair — the loop GRPH-2212 replaced."""
    from app.services import collision

    real = collision._candidate_partners
    collision._candidate_partners = lambda ids_, keys, h: (lambda i: range(i + 1, len(ids_)))
    try:
        return collision._partition(ids, areas, predicted, hards)
    finally:
        collision._candidate_partners = real


@pytest.mark.parametrize("hards", [None, ("backend/alembic/versions",), ("web/src", "docs/**")])
@pytest.mark.parametrize("trial", range(25))
def test_the_indexed_partition_is_the_pairwise_one(trial, hards):
    """Skipping pairs is only a speed-up if every skipped pair was a "no": same clusters, same
    merges in the same order, same `because` per cluster, over touchpoints that exercise each
    branch of `why_match` and the exclusive-prefix rule."""
    from app.services import collision

    rng = random.Random(trial)
    ids = [f"I{n}" for n in range(rng.randint(2, 60))]
    areas = {i: rng.sample(_AREAS, rng.randint(0, 3)) for i in ids}
    predicted = {i: rng.random() < 0.2 for i in ids}

    got = collision._partition(ids, areas, predicted, hards)
    want = _brute_partition(ids, areas, predicted, hards)
    assert got == want
    # `because` is each merge whose items sit in the cluster, as the per-cluster scan had it.
    merges = [m for c in want for m in c["because"]]
    for c in got:
        assert c["because"] == [m for m in merges if set(m["items"]) <= set(c["items"])]


def test_similarity_products_stay_out_of_blas():
    """The per-row cosine products in memory scoring and in duplicate detection are not
    `@`. On Linux numpy's OpenBLAS runs each matrix-vector product across every core: CI
    read 18–102 s of CPU for lessons/queues/scored with the route's own work at 0.1–0.3 s,
    because ~2,000 small products per call each woke and spun a thread per core beside the
    other jobs on the host. A test that calls BLAS cannot see that on macOS (Accelerate), so
    this asserts the products go through `unit_sims` and that it is the same answer."""
    import numpy as np

    from app.services import duplicates, memory

    rng = np.random.default_rng(3)
    mat, q = rng.standard_normal((50, 384)), rng.standard_normal(384)
    assert np.allclose(memory.unit_sims(mat, q), mat @ q, rtol=0, atol=1e-12)
    for mod in (memory, duplicates):
        tree = ast.parse(Path(mod.__file__).read_text())
        matmuls = [n.lineno for n in ast.walk(tree)
                   if isinstance(n, (ast.BinOp, ast.AugAssign)) and isinstance(n.op, ast.MatMult)]
        assert not matmuls, (mod.__name__, matmuls)


def _plain_duplicates(db, requests, *, project_id, threshold):
    """`find_duplicates_many` with the sieve passing every candidate through."""
    from app.services import duplicates

    real = duplicates._Sieve.near
    duplicates._Sieve.near = lambda self, qv, na, t: self.normed
    try:
        return duplicates.find_duplicates_many(db, requests, project_id=project_id,
                                               threshold=threshold)
    finally:
        duplicates._Sieve.near = real


@pytest.mark.parametrize("threshold", [0.0, 0.3, 0.55, 0.7])
def test_the_sieved_duplicates_are_the_plain_ones(client, auth, threshold):
    """Same hits, same floats, same order with the numpy sieve as without it — and the
    sieve hands the exact score only a fraction of the corpus at the default threshold."""
    from app.db import SessionLocal
    from app.models import Request
    from app.services import duplicates
    from sqlalchemy import select

    p = _project(client, auth, f"Dup sieve {threshold}")
    seed(p, items=400, shards=0, links=0, requests=40, nodes=50)
    db = SessionLocal()
    try:
        reqs = db.scalars(select(Request).where(Request.project_id == p)).all()
        passed = {"n": 0}
        real = duplicates._Sieve.near

        def counted(self, qv, na, t):
            got = real(self, qv, na, t)
            passed["n"] += len(got)
            return got

        duplicates._Sieve.near = counted
        try:
            got = duplicates.find_duplicates_many(db, reqs, project_id=p, threshold=threshold)
        finally:
            duplicates._Sieve.near = real
        want = _plain_duplicates(db, reqs, project_id=p, threshold=threshold)
    finally:
        db.close()
    assert got == want
    assert any(want.values()), "no hits: the equivalence is vacuous"
    if threshold == duplicates.DEFAULT_THRESHOLD:
        assert passed["n"] < len(reqs) * 440 // 4, passed["n"]


def test_lessons_scans_clusters_only_for_the_rows_it_returns(client, auth, monkeypatch):
    """The lessons read's remaining cost was a cosine scan of the sibling pool per lesson
    (1,333 per call on this fixture, 2.3 s of CPU on a CI runner) to fill eligibility and
    transferability on rows the page then dropped. Counted, not timed: a page scans its own
    rows, and only the eligibility filter, which reads every row's cluster, scans them all."""
    from app.services import memory

    scans = {"n": 0}
    real = memory.published_cluster

    def counted(*a, **k):
        scans["n"] += 1
        return real(*a, **k)

    monkeypatch.setattr(memory, "published_cluster", counted)
    big = _project(client, auth, "Latency lessons")
    seed(big, items=400, shards=400, links=0, requests=0, nodes=100)
    url = ROUTES["memory_lessons"].format(p=big)

    body, _, _ = _call(client, auth, url + "&limit=20&offset=5")
    assert body["total"] > 25 and len(body["results"]) == 20
    assert scans["n"] == 20, scans["n"]

    whole, _, _ = _call(client, auth, url + "&limit=0")
    assert [r["id"] for r in whole["results"][5:25]] == [r["id"] for r in body["results"]]
    assert whole["results"][5:25] == body["results"]

    scans["n"] = 0
    state = whole["results"][0]["eligibility"]["state"]
    filtered, _, _ = _call(client, auth, url + f"&eligibility={state}&limit=0")
    assert scans["n"] == whole["total"], scans["n"]
    assert filtered["results"] == [r for r in whole["results"]
                                   if r["eligibility"]["state"] == state]
