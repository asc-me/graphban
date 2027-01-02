"""Collision-aware clustering (PRD-10 v2 core, AL-192).

Partition a set of work items into NON-colliding clusters so concurrently-assigned items
don't touch the same code. Two items *collide* when their code touch-areas overlap; a
cluster is a connected component of the collision graph — items within one component should
go to a single agent (or be serialized), while distinct components are safe to run in
parallel (one Grok Build worktree each, AL-201).

Touch-areas come from `touch_areas`: an item's own touchpoints when set (human/actual —
highest confidence), else PREDICTED — code-map semantic inference (`search_code`) plus the
touchpoints of items linked to it (learned patterns). Measured paths **union** with
declared ones (`update_item` / P30 D10); they do not replace, and an empty write is not
a write — wiping the list would read as "no collision". Overlap uses the same
glob/dir-aware match as code-locality clustering (`clustering.shared_touchpoints`).
"""
# area: core
from __future__ import annotations

import bisect
import hashlib
import logging
import threading

from sqlalchemy import delete, select, text as sql_text
from sqlalchemy.orm import Session

from app.config import settings
from app.models import Item, TouchPrediction
from app.providers.base import clamp_embed_input
from app.services import clustering
from app.services import code_graph
from app.services import items as items_svc

logger = logging.getLogger("graphban.collision")

_PREDICT_TOP_K = 5
_PREDICT_MIN_SIM = 0.15  # ignore weak semantic matches when inferring touch-areas


def _inference_text(item: Item) -> str:
    return f"{item.title} {item.description or ''}".strip()


def _infer_paths(db: Session, item: Item, project_id: str | None,
                 top_k: int = _PREDICT_TOP_K) -> list[str] | None:
    """The code paths nearest to the item's text, or None when the provider could not be asked.

    None is not an empty answer: "nothing is near" may be remembered, a failure may not."""
    text = _inference_text(item)
    if not text or not project_id:  # no project, no code graph to search
        return []
    # A provider failure here degrades to the learned signal; it does not raise.
    # `propose_allocation` and `collision_clusters` predict for every ready item without
    # touchpoints, so one item the embedder refused took the whole planner down: every
    # fleet tick a 500, no spawn possible, for as long as that item stayed open
    # (2026-09-23). Inference is one of two signals and its absence is stated in the log,
    # not hidden — but a planner that cannot cluster is worse than a cluster missing one
    # predicted path.
    try:
        hits = code_graph.search_code(db, text, project_id, top_k=top_k)
    except Exception as exc:  # noqa: BLE001 — any provider failure; the planner must answer
        logger.warning("touch-area inference unavailable for %s (%s: %s); predicting from "
                       "linked items only", item.id, type(exc).__name__, exc)
        return None
    return sorted({node.path for node, sim in hits if sim >= _PREDICT_MIN_SIM and node.path})


def _inferred(db: Session, items: list[Item], project_id: str | None) -> dict[str, list[str]]:
    """`_infer_paths` for each item, asking the embedder only for what changed (GRPH-3219).

    An answer is remembered in `touch_predictions`, so every API worker reuses it, under a digest
    of the item's text, how much of it the embedder reads, and `code_graph.search_basis`. The basis is read BEFORE the searches: a
    graph published while they run leaves rows the next call does not accept. A failed inference
    is empty for this call and is not remembered."""
    if not items:
        return {}
    if not project_id:
        return {it.id: [] for it in items}
    try:
        basis = code_graph.search_basis(db, project_id)
    except Exception as exc:  # noqa: BLE001 — an embedder that cannot be built; see _infer_paths
        logger.warning("touch-area inference unavailable (%s: %s); predicting from linked "
                       "items only", type(exc).__name__, exc)
        return {it.id: [] for it in items}
    known = {row.item_id: row for row in db.execute(
        select(TouchPrediction.item_id, TouchPrediction.basis, TouchPrediction.paths)
        .where(TouchPrediction.project_id == project_id))}
    out: dict[str, list[str]] = {}
    learned: list[dict] = []
    for it in items:
        text = _inference_text(it)
        # How much of the text the embedder reads is part of what it read: a changed
        # `embed_max_chars` asks again for a text longer than either bound, and only for one.
        key = hashlib.sha256(repr((basis, _PREDICT_TOP_K, _PREDICT_MIN_SIM, text,
                                   len(clamp_embed_input(text)))).encode()).hexdigest()
        row = known.get(it.id)
        if row is not None and row.basis == key:
            out[it.id] = list(row.paths)
            continue
        paths = _infer_paths(db, it, project_id)
        out[it.id] = paths or []
        if paths is not None:
            learned.append({"item_id": it.id, "project_id": project_id, "basis": key,
                            "paths": paths})
    if learned:
        _remember(project_id, learned)
    return out


_side_engine = None

#: The most prediction stores one worker holds a side connection for at once (GRPH-3231). Each
#: is a connection outside the pool, on top of the pooled one its caller holds, so unbounded a
#: busy worker could double its connections and push Postgres past `max_connections`.
MAX_STORES_AT_ONCE = 2
_stores = threading.BoundedSemaphore(MAX_STORES_AT_ONCE)


def _side_session() -> Session:
    """A session on a connection of its own, outside the app's pool (GRPH-3221).

    The caller still holds a pooled connection while it stores, so a pooled second one would
    wait the pool timeout (30 s) whenever busy planner requests had taken the pool. Unpooled,
    the store opens a connection or fails at once; it never queues behind the requests."""
    global _side_engine
    if _side_engine is None:
        from sqlalchemy import create_engine
        from sqlalchemy.pool import NullPool

        from app.db import engine
        _side_engine = create_engine(
            engine.url, poolclass=NullPool,
            connect_args=({"check_same_thread": False} if settings.is_sqlite
                          else {"connect_timeout": 2}))
    return Session(bind=_side_engine)


def _remember(project_id: str, rows: list[dict]) -> None:
    """Store predictions on a session of their own, and drop those of finished items.

    Its own session because clustering is a read: committing the caller's would publish whatever
    it has half done and expire every item it loaded. Never raises and never waits long, for a
    lock or for a connection (`_side_session`): a prediction that was not stored is only
    computed again. At most `MAX_STORES_AT_ONCE` run at once in one worker; one over that
    bound is skipped at once."""
    if not _stores.acquire(blocking=False):
        # Skipped, not queued: the request does not wait on a cache write, and the
        # prediction is only computed again on the next call.
        logger.info("touch-area predictions not stored for %s: %d stores already open",
                    project_id, MAX_STORES_AT_ONCE)
        return
    try:
        _store(project_id, rows)
    finally:
        _stores.release()


def _store(project_id: str, rows: list[dict]) -> None:
    if settings.is_sqlite:
        from sqlalchemy.dialects.sqlite import insert
    else:
        from sqlalchemy.dialects.postgresql import insert
    try:
        own = _side_session()
        try:
            # The same bound as `llm_meter`: on SQLite the caller may itself hold the write lock.
            own.execute(sql_text("PRAGMA busy_timeout=250" if settings.is_sqlite
                                 else "SET LOCAL lock_timeout = '250ms'"))
            # Sorted, so two workers storing the same items take the row locks in one order.
            stmt = insert(TouchPrediction).values(sorted(rows, key=lambda r: r["item_id"]))
            own.execute(stmt.on_conflict_do_update(
                index_elements=[TouchPrediction.item_id],
                set_={c: stmt.excluded[c] for c in ("project_id", "basis", "paths")}))
            own.execute(delete(TouchPrediction).where(
                TouchPrediction.project_id == project_id,
                TouchPrediction.item_id.in_(select(Item.id).where(
                    Item.project_id == project_id, Item.status == "done"))
            ).execution_options(synchronize_session=False))
            own.commit()
        finally:
            own.close()  # unpooled: the connection, and its timeout setting, end here
    except Exception as exc:  # noqa: BLE001 — a cache write never breaks the planner
        logger.warning("touch-area predictions not stored for %s (%s: %s)", project_id,
                       type(exc).__name__, exc)


def predict_touch_areas(db: Session, item: Item, project_id: str | None,
                        top_k: int = _PREDICT_TOP_K,
                        pool: list[Item] | None = None,
                        inferred: list[str] | None = None) -> list[str]:
    """Predict likely-touched paths for an item that has no touchpoints yet, from two
    signals: code-map semantic inference (nearest code nodes to the item's text) and
    learned patterns (touchpoints of items linked to this one). Deduped, sorted.

    `inferred` is the first signal when the caller already has it (`_inferred`). The second is
    always read, so a new link shows on the next call."""
    if inferred is None:
        inferred = _infer_paths(db, item, project_id, top_k) or []
    areas: set[str] = set(inferred)

    # learned: touchpoints of items already linked to this one (dependency/code/semantic)
    for rel in clustering.related_items(db, item, project_id, pool):
        areas.update(rel["item"].touchpoints or [])

    return sorted(areas)


def _symbol_index(db: Session, project_id: str | None, items: list[Item]) -> dict | None:
    """The symbol index, only when an item already names a `file::name`.

    Loading it on every cluster read added two selects to GET /api/fleet for a
    board whose touchpoints are files, and that route's statement ceiling is
    the count with no symbol work in it (GRPH-2609). `touch_areas` still loads
    the index when a predicted area is a symbol; the session cache keeps that
    to one read.
    """
    if not project_id:
        return None
    if not any("::" in (a or "") for it in items for a in (it.touchpoints or [])):
        return None
    return code_graph.symbol_index(db, project_id)


def touch_areas(db: Session, item: Item, project_id: str | None,
                pool: list[Item] | None = None,
                index: dict | None = None,
                inferred: list[str] | None = None) -> tuple[list[str], str]:
    """(areas, source): the item's own touchpoints when set (`actual`), else `predicted`.

    A `path::name` the code map cannot place is rewritten to `path` here, once, so every
    caller of the partition shares one reading (GRPH-2609). An unknown symbol must reserve
    the whole file; leaving the string as a symbol would let it miss the file and every
    other symbol in it. `index` is `code_graph.symbol_index` for the project — pass one
    when clustering many items so the graph is read once.
    """
    if item.touchpoints:
        areas, source = list(item.touchpoints), "actual"
    else:
        areas, source = predict_touch_areas(db, item, project_id, pool=pool,
                                            inferred=inferred), "predicted"
    if any("::" in (a or "") for a in areas):
        if index is None and project_id:
            index = code_graph.symbol_index(db, project_id)
        areas = code_graph.resolve_symbol_areas(areas, index)
    return areas, source


def _reasons(a: list[str], b: list[str]) -> list[dict]:
    """The touchpoint pairs that relate two items, and which rule related each (GRPH-810).

    Every matching pair rather than the first, because "they share a directory" and "they
    name the same file" are different situations and a cluster may rest on both. Capped: a
    reason nobody reads is not a reason, and two items with fifty overlapping paths make the
    point in three.
    """
    out: list[dict] = []
    for x in a or []:
        for y in b or []:
            rule = clustering.why_match(x, y)
            if rule and rule not in clustering.NON_COLLIDING:
                out.append({"a": x, "b": y, "rule": rule})
                if len(out) >= 3:
                    return out
    return out


def collision_clusters(db: Session, items: list[Item], project_id: str | None) -> list[dict]:
    """Group `items` into non-colliding clusters by touch-area overlap.

    Returns clusters (largest first), each:
      {items: [id...], areas: [path...], collides: bool, predicted: bool}
    where `collides` marks a multi-item cluster (assign together / serialize) and
    `predicted` marks a cluster whose grouping leaned on inferred (not actual) areas —
    lower confidence, a candidate for human tag-correction.
    """
    from app.services import fleet as fleet_svc
    areas, predicted = _areas_for(db, items, project_id)
    return _partition([it.id for it in items], areas, predicted,
                      fleet_svc.project_hard_areas(db, project_id),
                      _shared_patterns(db, project_id))


def serialisation_preview(db: Session, project_id: str | None, prefixes: list[str]) -> dict:
    """The open items a candidate `plan.exclusive_areas` value would serialise (GRPH-1597).

    Open = not done. The clusters come from `collision_clusters` unchanged; within each
    colliding cluster, an item is serialised when it hard-collides (`fleet.hard_collide`, with
    the candidate prefixes as the hard areas) with another member. Nothing is written."""
    from app.services import fleet as fleet_svc

    hards = fleet_svc._hard_paths(prefixes)
    pool = items_svc.list_items(db, project_id=project_id, open_only=True)
    by_id = {it.id: it for it in pool}
    areas, _ = _areas_for(db, pool, project_id)
    hit: dict[str, set[str]] = {}
    # GRPH-1742: pairwise over the pool, not only inside colliding clusters — two different
    # files under one candidate prefix never share a cluster by `areas_collide` alone.
    ids = [it.id for it in pool]
    for a in ids:
        for b in ids:
            if a == b:
                continue
            shared = fleet_svc.hard_collide(areas[a], areas[b], hards)
            if shared:
                hit.setdefault(a, set()).update(shared)
    items = [{"id": by_id[i].key, "title": by_id[i].title, "status": by_id[i].status,
              "areas": sorted(hit[i])} for i in sorted(hit)]
    return {"prefixes": list(hards), "open_items": len(pool), "serialised": items}


def _areas_for(db: Session, items: list[Item],
               project_id: str | None) -> tuple[dict[str, list[str]], dict[str, bool]]:
    """(areas, predicted) per item id — the partition's input, computed once.

    What the items needing a prediction are linked to is loaded once and passed down, so
    `related_items` does not list the project per item."""
    areas: dict[str, list[str]] = {}
    predicted: dict[str, bool] = {}
    bare_items = [it for it in items if not it.touchpoints]
    bare = [it.id for it in bare_items]
    # A prediction reads the item's description (GRPH-3206): fill the bodies of the items that
    # need one in one statement per chunk, not one lazy select per row.
    items_svc.load_whole(db, bare_items)
    pool = clustering.load_pool(db, project_id, linked_to=bare) if bare else None
    index = _symbol_index(db, project_id, items)
    inferred = _inferred(db, bare_items, project_id)
    for it in items:
        a, src = touch_areas(db, it, project_id, pool, index=index, inferred=inferred.get(it.id))
        areas[it.id] = a
        predicted[it.id] = src == "predicted"
    return areas, predicted


def _candidate_partners(ids: list[str], keys: dict[str, tuple[str, ...]],
                        hards: tuple[str, ...] | list[str] | None):
    """`i -> ascending j > i` that MAY relate to item `i`; every other pair provably does not
    (GRPH-2212).

    The partition asked the pair test of every item pair: 1.4M pairs at 1,700 open items, ~5 s
    of the Triage read even with the per-area-set memo, because a project with varied
    touchpoints has as many distinct area sets as items. Most pairs cannot match, and which
    can is decidable from an index over the touchpoints, by `clustering.why_match`'s own rules:

    - two glob-free touchpoints relate only when equal (after `strip`), or when they share a
      parent directory and are not both named files — no other branch of `why_match` can fire
      without a `*` or `?`. A symbol `file::name` is also indexed under `file` (GRPH-2609):
      the whole file covers its symbols, and two symbols of one file have to be *compared*
      so `why_match` can say they do not relate. Indexing the file under `plain` would make
      them directory-neighbours; the exact map is the only place the file key is added;
    - an area set holding any glob is compared with every other set, as before;
    - with `hards`, two sets that each have an area under one exclusive prefix
      (`fleet.shared_exclusive_prefixes`) are candidates.

    The caller still asks the pair test of each candidate, in the same order as the full
    double loop, so the clusters and the merges that explain them are unchanged — only pairs
    whose answer was always "no" are skipped."""
    from app.services import fleet as fleet_svc

    # The exclusive-prefix rule runs only when the caller passed `hards` (see `pair_reasons`).
    hard = fleet_svc._hard_paths(hards) if hards is not None else ()
    by_key: dict[tuple[str, ...], list[int]] = {}
    for n, i in enumerate(ids):
        by_key.setdefault(keys[i], []).append(n)
    exact: dict[str, set] = {}
    files_in: dict[str, set] = {}
    others_in: dict[str, set] = {}
    under: dict[str, set] = {}
    wild: set = set()
    sig: dict[tuple[str, ...], tuple[list[str], list[tuple[str, bool]], list[str]]] = {}
    for k in by_key:
        plain: list[str] = []
        dirs: list[tuple[str, bool]] = []
        for raw in k:
            x = (raw or "").strip()
            if not x:
                continue
            if clustering._has_glob(x):
                wild.add(k)
                continue
            plain.append(x)
            if "/" in x:
                dirs.append((x.rsplit("/", 1)[0], clustering.is_file(x)))
        prefixes = [h for h in hard if any(fleet_svc._under_prefix(x, h) for x in k)]
        sig[k] = (plain, dirs, prefixes)
        for x in plain:
            exact.setdefault(x, set()).add(k)
            folded = x.casefold()
            if folded != x:
                exact.setdefault(folded, set()).add(k)
            # The file key, not a second plain entry: a whole-file holder and a symbol
            # holder must be candidates of each other, and two symbols of one file must
            # be candidates so the pair test can refuse them (GRPH-2609).
            ref = clustering._symbol_parts(x)
            if ref:
                exact.setdefault(ref[0].casefold(), set()).add(k)
        for d, is_file in dirs:
            (files_in if is_file else others_in).setdefault(d, set()).add(k)
        for h in prefixes:
            under.setdefault(h, set()).add(k)

    partners: dict[tuple[str, ...], list[int] | None] = {}

    def of_key(k: tuple[str, ...]) -> list[int] | None:
        """Positions of every item whose set may relate to `k`; None for "all of them"."""
        if k in partners:
            return partners[k]
        if k in wild:
            partners[k] = None
            return None
        plain, dirs, prefixes = sig[k]
        near: set = set(wild)
        for x in plain:
            near |= exact.get(x, set())
            near |= exact.get(x.casefold(), set())
            ref = clustering._symbol_parts(x)
            if ref:
                near |= exact.get(ref[0].casefold(), set())
        for d, is_file in dirs:
            near |= others_in.get(d, set())
            if not is_file:
                near |= files_in.get(d, set())
        for h in prefixes:
            near |= under.get(h, set())
        partners[k] = sorted(n for kk in near for n in by_key[kk])
        return partners[k]

    def candidates(i: int):
        near = of_key(keys[ids[i]])
        if near is None:
            return range(i + 1, len(ids))
        return near[bisect.bisect_right(near, i):]

    return candidates


def _comparable(areas: list[str], shared: tuple[str, ...] | list[str]) -> list[str]:
    """Areas the partition may chain on. Shared files stay on the item; they do not relate
    two items (GRPH-2610). An empty shared list leaves the areas unchanged."""
    if not shared:
        return list(areas or [])
    from app.services.rules import matches_shared
    return [a for a in (areas or []) if not matches_shared(a, shared)]


def _shared_patterns(db: Session, project_id: str | None) -> tuple[str, ...]:
    from app.services import rule_toggles
    return rule_toggles.shared_file_patterns(db, project_id)


def _partition(ids: list[str], areas: dict[str, list[str]],
               predicted: dict[str, bool],
               hards: tuple[str, ...] | list[str] | None = None,
               shared: tuple[str, ...] | list[str] = ()) -> list[dict]:
    """The union-find behind `collision_clusters`, over areas already computed.

    Separate so a cluster split by a review hold (GRPH-951) is re-partitioned by the same rule
    that built it, not by a second definition of "collides".
    """
    parent = {i: i for i in ids}

    def find(x: str) -> str:
        root = x
        while parent[root] != root:
            root = parent[root]
        while parent[x] != root:  # path compression
            parent[x], x = root, parent[x]
        return root

    # WHY each cluster is a cluster (GRPH-810). Recorded here because the union-find merges
    # ARE the minimal explanation: a cluster of n members is built from at most n-1 of them,
    # while the pairwise comparisons below are quadratic. Storing the comparisons would be a
    # wall of text; storing the merges is the reason, and nothing else.
    #
    # It matters because the answer is often "these two are files in the same directory",
    # which is a defensible clustering heuristic and a costly reservation rule — and until
    # now there was no way to tell which of the two you were looking at.
    merges: list[dict] = []
    # The pair test reads nothing but the two area lists, so it is asked once per distinct
    # (areas, areas) pair and not once per item pair (GRPH-2152). A project's open items share
    # a few hundred touchpoint sets between them; at 1,200 open items the per-pair form was
    # ~640k `why_match` calls and most of the Fleet and Triage reads' time.
    from app.services import fleet as fleet_svc
    # GRPH-2610: compare without shared files. The cluster's `areas` below stays the full
    # declared list, so a doc still gates the PR and still shows on the cluster.
    compare = {i: _comparable(areas[i], shared) for i in ids}
    keys = {i: tuple(compare[i] or ()) for i in ids}
    memo: dict[tuple[tuple[str, ...], tuple[str, ...]], list[dict]] = {}

    def pair_reasons(a: str, b: str) -> list[dict]:
        k = (keys[a], keys[b])
        hit = memo.get(k)
        if hit is None:
            hit = _reasons(compare[a], compare[b])
            if not hit and hards is not None:
                # GRPH-1742: distinct files under one exclusive prefix still collide.
                hit = [{"a": p, "b": p, "rule": "exclusive-area"}
                       for p in fleet_svc.shared_exclusive_prefixes(
                           compare[a], compare[b], hards)]
            memo[k] = hit
        return [dict(r) for r in hit]

    candidates = _candidate_partners(ids, keys, hards)
    for i in range(len(ids)):
        for j in candidates(i):
            a, b = ids[i], ids[j]
            if find(a) == find(b):
                # Already together, by transitivity. NOT recorded: the merge that put them
                # there is already in the list, and adding this pair would suggest a second
                # independent reason where there is one.
                continue
            reasons = pair_reasons(a, b)
            if not reasons:
                continue
            merges.append({"items": sorted((a, b)), "on": reasons})
            parent[find(a)] = find(b)

    groups: dict[str, list[str]] = {}
    for i in ids:
        groups.setdefault(find(i), []).append(i)
    # A merge joined two items into one root, so it belongs to exactly that root's cluster; in
    # merge order, as the per-cluster scan of every merge this replaces listed them.
    because: dict[str, list[dict]] = {}
    for m in merges:
        because.setdefault(find(m["items"][0]), []).append(m)

    clusters = [
        {
            "items": members,
            "areas": sorted({a for m in members for a in areas[m]}),
            "collides": len(members) > 1,
            "predicted": any(predicted.get(m, False) for m in members),
            # Empty for a single-item cluster, which merged with nothing.
            "because": because.get(root, []),
        }
        for root, members in groups.items()
    ]
    clusters.sort(key=lambda c: (-len(c["items"]), c["items"][0]))
    return clusters


def clusters_for_project(db: Session, project_id: str | None, status: str | None = None,
                         lease_seconds: int = items_svc.DEFAULT_LEASE_SECONDS,
                         prd_id: str | None = None,
                         line_id: str | None = None,
                         repo: str | None = None,
                         *, scopes: tuple[list[str], list[str]] | None = None) -> list[dict]:
    """Builder clusters for callers that do not need the planner's framing ids."""
    clusters, _ = project_divvy(db, project_id, status, lease_seconds, prd_id, line_id, repo,
                                scopes=scopes)
    return clusters


def _scoped_clusters(clusters: list[dict], in_scope: list[Item]) -> list[dict]:
    """`clusters` restricted to the in-scope items, keeping holds from other scopes.

    A review cluster outside the scopes can strip an in-scope sibling from its cluster by a
    hard hold. That sibling is named on the review row's `held` list; keep it in the returned
    cluster so the drain still sees the ticket and who holds it (GRPH-3798).
    """
    ids = {it.id for it in in_scope}
    keys = {it.key for it in in_scope}
    key_to_id = {it.key: it.id for it in in_scope}
    out: list[dict] = []
    for cluster in clusters:
        items = [i for i in cluster.get("items") or [] if isinstance(i, str)]
        kept = [i for i in items if i in ids]
        if "review" in (cluster.get("held_by") or []):
            held_keys = {str(k) for h in cluster.get("held_because") or []
                         if isinstance(h, dict) for k in (h.get("held") or [])}
            for key in sorted(held_keys & keys):
                stored = key_to_id.get(key)
                if stored and stored not in kept:
                    kept.append(stored)
        if kept:
            out.append({**cluster, "items": kept})
    return out


def project_divvy(db: Session, project_id: str | None, status: str | None = None,
                  lease_seconds: int = items_svc.DEFAULT_LEASE_SECONDS,
                  prd_id: str | None = None, line_id: str | None = None,
                  repo: str | None = None, *,
                  scopes: tuple[list[str], list[str]] | None = None
                  ) -> tuple[list[dict], set[str]]:
    """Return builder clusters and the planner's framing ids from one open-item read.

    The default pool includes everything an agent could actually take right now.

    It used to be `status in ("backlog", "next")`, and that quietly excluded ABANDONED work.
    An item whose holder died stays `in_progress`, because the lease expires lazily and nothing
    rewrites the row; `claim_next` reclaims it happily, and the divvy could not see it at all.
    Once `claim_cluster` became the path every posture is taught, that meant a crashed agent's
    item was never offered to anybody again (GRPH-397).

    Sharing `items_svc.claimable` is the point: two definitions of "claimable" is what produced
    the gap, and a triage board should show the same work the claim path will hand out.

    GRPH-885: dependency readiness is NOW a filter here too, not only in `claim_next`. An item
    whose `blocked_by` dependencies are unmet is withheld from the partition — a cluster is a
    promise that its members can be delegated, and a blocked member cannot. Without this, a
    bounce pin on the seed made the rest of the file-neighborhood the seed, and `claim_cluster`
    handed out items whose dependencies were still unfinished.
    """
    from app.services import prioritization as prio

    # GRPH-2970: the default pool excludes done items in the query.
    # GRPH-3206: the open items are loaded ONCE, without their bodies, and the same list is
    # the readiness context's below. It was loaded twice, bodies and all: 20% of a box's
    # API time.
    open_items = items_svc.list_items(db, project_id=project_id, open_only=True, light=True)
    ctx = prio.context(db, project_id, open_only=True, items=open_items)
    scope_sets = ((set(scopes[0]), set(scopes[1])) if scopes is not None else None)

    def matches_scope(it: Item) -> bool:
        if scope_sets is None:
            return True
        prds, lines = scope_sets
        return bool((it.prd_id and it.prd_id in prds)
                    or (it.line_id and it.line_id in lines))

    # Scope both answers before partitioning. Status selects the builder pool only:
    # the planner needs all unclaimed framing tickets on this PRD, line or repository.
    def in_scope(items: list[Item]) -> list[Item]:
        if scope_sets is not None:
            items = [it for it in items if matches_scope(it)]
        else:
            if prd_id:
                items = [it for it in items if it.prd_id == prd_id]
            if line_id:
                items = [it for it in items if it.line_id == line_id]
        if repo:
            repos = items_svc.project_repos(db, items)
            items = [it for it in items if items_svc.builds_in(db, it, repo, repos)]
        return items

    scoped = in_scope(open_items)
    framing = items_svc.framing_ready_ids(db, scoped, ctx)
    if status is None:
        pool = scoped
    elif status and status != "done":
        pool = [it for it in scoped if it.status == status]
    else:
        # A blank status lists all items, including done ones absent from open_items.
        pool = in_scope(items_svc.list_items(db, project_id=project_id, status=status, light=True))
    pool = [it for it in pool if it.id not in framing]
    if scope_sets is not None and status is None and any(scope_sets):
        # GRPH-3798. A ready ticket outside the drain's scopes must not chain the drain's
        # own tickets into one cluster. Review holds stay in the partition even outside the
        # scopes: an item in review still holds its files back as it does today.
        base = open_items
        if repo:
            repos = items_svc.project_repos(db, base)
            base = [it for it in base if items_svc.builds_in(db, it, repo, repos)]
        have = {it.id for it in pool}
        pool = pool + [it for it in base if it.status == "review"
                       and it.id not in have and it.id not in framing
                       and not matches_scope(it) and not items_svc.is_outside(it)]
    # Batch both readers together. Separate fills cost an extra SELECT whenever an
    # item needing a prediction wasn't already loaded for a claim or a line.
    items_svc.load_whole(db, [it for it in pool
                              if not it.touchpoints or items_svc.claimable_bodies(it)])
    if status is None:
        # GRPH-886: include items in `review`. Reservations are released on the way to review,
        # so what an item there still holds is `_occupy_review_globs`' answer: the paths git
        # cannot merge. Every other shared file is said as an overlap (GRPH-2841).
        # GRPH-3050: an outside item in review holds nothing. It was built somewhere else
        # and no drain merges it, so its files never hold one of this project's builders.
        pool = [it for it in pool if items_svc.claimable(it, lease_seconds=lease_seconds)
                or (it.status == "review" and not items_svc.is_outside(it))]
    # GRPH-885: filter out items with unmet dependencies. A cluster that includes a blocked
    # item is a promise the divvy cannot keep — the seed may be pinned or refused, and the
    # rest of the glob becomes the seed, skip-ahead the DAG. Withholding blocked items from
    # the pool means the partition only contains work that can actually be delegated.
    pool = [it for it in pool if it.status in ("in_progress", "review") or prio.ready(ctx, it)]
    areas, predicted = _areas_for(db, pool, project_id)
    from app.services import fleet as fleet_svc
    hards = fleet_svc.project_hard_areas(db, project_id)
    shared = _shared_patterns(db, project_id)
    clusters = _partition([it.id for it in pool], areas, predicted, hards, shared)
    # Review holds BEFORE reservations: splitting a cluster changes its areas, and a
    # reservation check run on the unsplit cluster would hold the freed siblings anyway.
    from app.services import rule_toggles
    clusters = _occupy_review_globs(clusters, pool, areas, predicted, hards, shared,
                                    rule_toggles.review_hold_patterns(db, project_id),
                                    holders=fleet_svc.review_holder_agents(
                                        db, [it for it in pool if it.status == "review"]))
    clusters = _hold_for_update_tickets(
        clusters, pool, areas, predicted, hards, shared,
        update_ticket_holds(db, project_id), db=db,
    )
    clusters = _with_reservations(db, clusters, project_id, lease_seconds=lease_seconds)
    if scope_sets is not None:
        clusters = _scoped_clusters(
            clusters, [it for it in pool if matches_scope(it)])
    by_id = {it.id: it for it in pool}
    clusters = _with_drain_order(clusters, by_id, ctx)
    if prd_id or line_id:
        clusters = _scoped_order(clusters, by_id, ctx, (prd_id or "", line_id or ""))
    return clusters, framing


def _blocking_line_fix(item: Item, ctx) -> bool:
    """A `kind=fix` on a maintenance line that unfinished work depends on (GRPH-2396).

    This is the shape a red-CI repair takes: the fix is filed on the line with `blocks=` the
    item CI holds, so it carries an open dependent. A drain ranks a cluster holding one ahead
    of every scope's priority — the dependent cannot move until the fix lands."""
    if item.kind != "fix" or not item.line_id:
        return False
    return any((d := ctx.item(i)) is not None and d.status != "done"
               for i in ctx.dependents.get(item.id, []))


def _with_drain_order(clusters: list[dict], by_id: dict[str, Item], ctx) -> list[dict]:
    """The two facts a multi-scope drain orders clusters by and cannot read off the keys
    (GRPH-2396, P122 "Parallel scheduler"): whether a member is a blocking line fix, and when
    the oldest READY member was created. A review member is not ready work, so it does not
    make a cluster old; a cluster with no ready member says `oldest_ready: null`, never a
    made-up age. Annotation only — the order of the list is not changed here."""
    for cluster in clusters:
        members = [by_id[i] for i in cluster.get("items") or [] if i in by_id]
        ready = [m for m in members if m.status != "review"]
        ages = [m.created_at for m in ready if m.created_at is not None]
        cluster["oldest_ready"] = _aware(min(ages)).isoformat() if ages else None
        cluster["blocking_line_fix"] = any(_blocking_line_fix(m, ctx) for m in ready)
    return clusters


def _is_security(item: Item) -> bool:
    """`severity=security` (GRPH-1683) — the field, not a tag that happens to read alike."""
    return (getattr(item, "severity", "") or "") == "security"


def _blocking_fix(item: Item, ctx, scope: tuple[str, str]) -> bool:
    """A fix that holds other work: a `kind=fix` with a PRD and no section that an item
    carrying that same PRD depends on, or a fix that any item in this scope depends on.

    Scope membership is read off the dependent, not the claim pool: a dependent waiting on
    this fix has an unmet dependency, so it was withheld from the pool by construction."""
    if item.kind != "fix":
        return False
    dependents = [ctx.item(d) for d in ctx.dependents.get(item.id, [])]
    dependents = [d for d in dependents if d is not None and d.status != "done"]
    if item.prd_id and not item.prd_section:
        if any(d.prd_id == item.prd_id for d in dependents):
            return True
    prd_id, line_id = scope
    return any((prd_id and d.prd_id == prd_id) or (line_id and d.line_id == line_id)
               for d in dependents)


def _scoped_order(clusters: list[dict], by_id: dict[str, Item], ctx,
                  scope: tuple[str, str]) -> list[dict]:
    """Claim order for a scoped seat (GRPH-1685): a cluster holding a blocking fix, then one
    holding a security item, then the older `created_at`. Size is not a key. Stable, so the
    unscoped order is the tiebreak below the three."""
    far = float("inf")

    def key(c: dict):
        members = [by_id[i] for i in c.get("items") or [] if i in by_id]
        blocking = any(_blocking_fix(m, ctx, scope) for m in members)
        security = any(_is_security(m) for m in members)
        ages = [m.created_at.timestamp() for m in members if m.created_at is not None]
        return (not blocking, not security, min(ages) if ages else far)

    return sorted(clusters, key=key)


def _held_in_review(area: str, hards: tuple[str, ...] | list[str] | None,
                    patterns: tuple[str, ...] | list[str]) -> bool:
    """An area an item in review keeps, reviewer or not (GRPH-2818, GRPH-2841): one on the
    project's `plan.review_holds` list (migrations and generated files by default), or one of
    its exclusive areas."""
    from app.services import fleet as fleet_svc
    from app.services.rules import matches_shared
    return ((bool(patterns) and matches_shared(area, patterns))
            or (bool(hards) and fleet_svc.is_hard_area(area, hards)))


def _overlap_candidates(reserved: list[str]):
    """`areas -> ascending positions in reserved` that `fleet.areas_collide` MAY relate to one
    of `areas`; every other position provably does not (GRPH-3506).

    The review overlap asked `areas_collide` of every free item against every path in review:
    about 100,000 calls at 500 open items. Which can match is decidable from the text:

    - a `*` or `?` on either side is always a candidate;
    - `areas_collide`'s prefix rule: the same path, or one an ancestor of the other;
    - `clustering.why_match` without a glob: the same path, a symbol and its file, or the same
      parent directory when the two are not both named files.

    The caller still asks `areas_collide` of each candidate, in order."""
    from app.services import fleet as fleet_svc

    def parts(area: str):
        """(glob, the path's own keys, its ancestors, its parent directory, names a file)."""
        x = (area or "").strip()
        norm = fleet_svc._normalise_area(area).casefold()
        own = {norm, x.casefold()}
        ref = clustering._symbol_parts(x)
        if ref:
            own.add(ref[0].casefold())
        ancestors = [norm[:n] for n, c in enumerate(norm) if c == "/"]
        parent = x.rsplit("/", 1)[0] if "/" in x else None
        return clustering._has_glob(x), own, ancestors, parent, clustering.is_file(x)

    wild: set[int] = set()
    at: dict[str, set[int]] = {}
    below: dict[str, set[int]] = {}
    files_in: dict[str, set[int]] = {}
    others_in: dict[str, set[int]] = {}
    for n, area in enumerate(reserved):
        glob, own, ancestors, parent, is_file = parts(area)
        if glob:
            wild.add(n)
            continue
        for k in own:
            at.setdefault(k, set()).add(n)
        for k in ancestors:
            below.setdefault(k, set()).add(n)
        if parent is not None:
            (files_in if is_file else others_in).setdefault(parent, set()).add(n)

    memo: dict[str, set[int] | range] = {}

    def of_area(area: str) -> set[int] | range:
        if area not in memo:
            glob, own, ancestors, parent, is_file = parts(area)
            if glob:
                memo[area] = range(len(reserved))
            else:
                near = set(wild)
                for k in own:
                    near |= at.get(k, set())
                    near |= below.get(k, set())
                for k in ancestors:
                    near |= at.get(k, set())
                if parent is not None:
                    near |= others_in.get(parent, set())
                    if not is_file:
                        near |= files_in.get(parent, set())
                memo[area] = near
        return memo[area]

    def candidates(areas: list[str]) -> list[int]:
        near: set[int] = set()
        for area in areas:
            near.update(of_area(area))
        return sorted(near)

    return candidates


def _occupy_review_globs(clusters: list[dict], pool: list[Item],
                         areas: dict[str, list[str]] | None = None,
                         predicted: dict[str, bool] | None = None,
                         hards: tuple[str, ...] | list[str] | None = None,
                         shared: tuple[str, ...] | list[str] = (),
                         patterns: tuple[str, ...] | list[str] = (),
                         holders: dict | None = None) -> list[dict]:
    """Take review members out of the work, and hold from their siblings only what git cannot
    merge (GRPH-886, GRPH-951, GRPH-2818, GRPH-2841).

    The review members of a cluster become a cluster of their own, marked held, so `until` does
    not seed the review id itself. Every sibling goes back into the pool, re-partitioned by the
    same rule as everything else — with or without a live reviewer. A file it shares with the
    review member is an overlap like a soft lease: the sibling builds, and rebases when the
    reviewed item merges. The overlap is named on its cluster's `soft_overlap`, with the
    reviewer (`live_holder`) when there is one.

    The exception is a HARD hold: an area on the project's `plan.review_holds` list
    (`patterns`) or an exclusive area (`hards`). A sibling sharing one is stripped (not
    claimable) until the item leaves review, and named in the review cluster's `held`. That is
    asked of the WHOLE pool, not only of the review member's cluster: a generated file is a
    shared pattern, so two items that share nothing else are never in one cluster.
    """
    from app.services import fleet as fleet_svc

    by_id = {it.id: it for it in pool}
    areas = areas if areas is not None else {it.id: list(it.touchpoints or []) for it in pool}
    predicted = predicted if predicted is not None else {}

    reviews = [it.id for it in pool if it.status == "review"]
    if not reviews:
        return clusters
    # `holders` (GRPH-3206): the reviewers' agent rows, read once by the caller.
    reads = {r: fleet_svc.review_hold_read(by_id[r], holders=holders) for r in reviews}
    kept = {r: [a for a in areas.get(r, []) if _held_in_review(a, hards, patterns)]
            for r in reviews}
    kept_by: dict[str, set[str]] = {}
    for r, mine in kept.items():
        for a in mine:
            kept_by.setdefault(a, set()).add(r)

    # Asked once per distinct area: a pool names far fewer paths than it has item pairs.
    memo: dict[str, set[str]] = {}

    def _holders(area: str) -> set[str]:
        if area not in memo:
            # Raw areas, not `_comparable`: a generated file is a shared pattern, and the hold
            # exists precisely for the paths the partition stops comparing.
            memo[area] = {r for k, rs in kept_by.items()
                          if fleet_svc.areas_collide([area], [k]) for r in rs}
        return memo[area]

    def _stuck_on(sib: str, together: list[str]) -> set[str]:
        """The review items holding `sib`; `together` are those in its own cluster."""
        theirs = areas.get(sib, [])
        out = set().union(*(_holders(a) for a in theirs)) if theirs else set()
        for r in together:
            # No areas at all is "nobody looked", not "disjoint": held by a hard hold.
            # Two different files under one exclusive prefix share no area (GRPH-1742).
            if kept[r] and (not theirs or (hards is not None
                                           and fleet_svc.shared_exclusive_prefixes(
                                               theirs, kept[r], hards))):
                out.add(r)
        return out

    # What the overlap below compares, once per item and not once per pair (GRPH-3506).
    compared = {i: _comparable(areas.get(i, []), shared) for i in by_id}

    split: list[tuple[dict, list[str], list[str]]] = []
    held: dict[str, list[str]] = {r: [] for r in reviews}
    for cluster in clusters:
        ids = [i for i in (cluster.get("items") or []) if isinstance(i, str)]
        review_ids = [i for i in ids if i in kept]
        siblings = [i for i in ids if i not in kept]
        free = []
        for i in siblings:
            on = _stuck_on(i, review_ids)
            for r in on:
                held[r].append(by_id[i].key)
            if not on:
                free.append(i)
        split.append((cluster, review_ids, free))

    out: list[dict] = []
    for cluster, review_ids, free in split:
        if not review_ids:
            if len(free) == len(cluster.get("items") or []):
                out.append(cluster)
            elif free:
                out.extend(_partition(free, areas, predicted, hards, shared))
            continue

        # The overlap a freed sibling has with a review member, said rather than held.
        theirs_by_review = [(r, y) for r in review_ids for y in compared[r]]
        near = _overlap_candidates([y for _, y in theirs_by_review])
        overlaps: dict[str, list[dict]] = {}
        for i in free:
            theirs = compared[i]
            for n in near(theirs):
                r, y = theirs_by_review[n]
                hit = fleet_svc.areas_collide(theirs, [y])
                if hit:
                    overlaps.setdefault(i, []).append({
                        "area": hit[0], "reserved": y, "by": by_id[r].key,
                        "review": True, "live_holder": reads[r]["holder"],
                    })

        occupied = dict(cluster)
        occupied["items"] = review_ids
        occupied["areas"] = sorted({a for r in review_ids for a in kept[r]}
                                   or {a for r in review_ids for a in areas.get(r, [])})
        occupied["because"] = [m for m in (cluster.get("because") or [])
                               if set(m.get("items") or []) <= set(review_ids)]
        occupied["held_by"] = sorted(set(occupied.get("held_by") or []) | {"review"})
        held_because = list(occupied.get("held_because") or [])
        for r in review_ids:
            key = by_id[r].key
            # Who is actually reviewing, and when that claim lapses (GRPH-1290). `held_by`
            # is the word "review" and this occupation has no reservation clock, so a drain
            # logged "no expiry reported" for a hold that had already ended. The read is
            # `review_hold_read`, the same one `item_dict` uses.
            hold = reads[r]
            who = (f"live reviewer {hold['holder']}" if hold["holder"] else "no live reviewer")
            if kept[r]:
                rule = (f"{key} is in review with {who} and holds only "
                        f"{', '.join(kept[r])}, which git cannot merge")
            else:
                rule = f"{key} is in review with {who}, so it holds none of its files"
            row = {
                "area": "",
                "reserved": "review",
                "by": key,
                # The files, named (GRPH-951). "A member is in review" left the reader to
                # work out which files that meant; this is the sentence they needed.
                "holds": kept[r],
                "held": sorted(held[r]),
                "rule": rule,
                "live_holder": hold["holder"],
                "lapse": hold["lapse"],
                "lapses_in": hold["lapses_in"],
            }
            if kept[r]:
                # Lasts until the item leaves review, whoever is or is not reviewing it. A
                # drain must not lift it for a review it cannot staff (GRPH-2426).
                row["hard"] = True
            held_because.append(row)
        occupied["held_because"] = held_because
        out.append(occupied)
        if free:
            for part in _partition(free, areas, predicted, hards, shared):
                said = [o for i in part["items"] for o in overlaps.get(i, [])]
                if said:
                    part["soft_overlap"] = said[:3]
                out.append(part)
    out.sort(key=lambda c: (-len(c["items"]), c["items"][0]))
    return out


def update_ticket_holds(db: Session, project_id: str | None) -> list[dict]:
    """Open contribution-update maintenance tickets and the files each one holds.

    A maintenance ticket filed for an update that needs work (GRPH-3563) is an ordinary
    open line fix carrying `contribution-update`. Its touchpoints are the conflicting
    files (and failing test files). It holds back every other ticket that would edit those
    files until it is done.

    Reads only the light columns the hold needs: this runs inside the divvy and the claim
    ways, which are bounded to one light item load and must never read a body.
    """
    from app.models import Project
    from app.services.contributions import UPDATE_PROBLEM_TAG

    statuses = ("backlog", "next", "in_progress", "blocked", "review")
    query = select(
        Item.id, Item.project_id, Item.number, Item.tags, Item.touchpoints, Item.repo,
    ).where(Item.status.in_(statuses))
    if project_id:
        query = query.where(Item.project_id == project_id)
    rows = db.execute(query).all()
    tickets = [
        row for row in rows
        if UPDATE_PROBLEM_TAG in {str(tag).strip().lower() for tag in (row.tags or [])}
    ]
    if not tickets:
        return []
    keys = items_svc.rendered_keys(db, [row.id for row in tickets])
    project_ids = {row.project_id for row in tickets}
    repos = dict(db.execute(
        select(Project.id, Project.repo_url).where(Project.id.in_(project_ids))
    ).all())
    out: list[dict] = []
    for row in tickets:
        files = [p for p in (row.touchpoints or []) if isinstance(p, str) and p]
        if not files:
            continue
        out.append({
            "id": row.id, "key": keys.get(row.id, row.id),
            "project_id": row.project_id, "repo": row.repo or repos.get(row.project_id),
            "files": files,
        })
    return out


def _update_hold_hit(item: Item, holds: list[dict],
                     repo: str | None = None,
                     areas: list[str] | None = None) -> tuple[dict, list[str]] | None:
    """The open maintenance ticket holding `item` back, with the overlapping files.

    A hold only covers its own repository: a README.md conflict in one repository does not
    hold a README.md ticket of another repository of the same project. An item with no
    repository of its own resolves to its project's first repository; when that is unknown
    too it is held conservatively, because it could be the repository the ticket names.
    """
    from app.services import fleet as fleet_svc
    from app.services.contributions import matches_literal_path

    if any(item.id == hold["id"] for hold in holds):
        return None
    item_repo = repo if repo is not None else getattr(item, "repo", None)
    if areas is None:
        areas = list(item.touchpoints or [])
    for hold in holds:
        if hold["project_id"] != item.project_id:
            continue
        hold_repo = hold.get("repo")
        if hold_repo and item_repo and hold_repo != item_repo:
            continue
        # The general area matcher trims both sides. Keep padded Git paths
        # distinct, including a single space, and still honor declared globs.
        files = hold["files"]
        literal = [path for path in files if path != path.strip()]
        overlap = [area for area in areas if any(
            matches_literal_path(area, path) for path in literal
        )]
        if not overlap:
            regular = [path for path in files if path == path.strip()] if literal else files
            overlap = fleet_svc.areas_collide(areas, regular)
        if overlap:
            return hold, [str(p) for p in overlap]
    return None


def item_held_by_update_ticket(item: Item, holds: list[dict],
                               repo: str | None = None) -> str:
    """The key of the open maintenance ticket holding `item` back, or ''."""
    hit = _update_hold_hit(item, holds, repo=repo)
    return hit[0]["key"] if hit else ""


def _hold_for_update_tickets(
    clusters: list[dict],
    pool: list[Item],
    areas: dict[str, list[str]],
    predicted: dict[str, bool],
    hards: tuple[str, ...] | list[str] | None,
    shared: tuple[str, ...] | list[str],
    holds: list[dict],
    *,
    db: Session,
) -> list[dict]:
    """Strip tickets that would edit an open maintenance ticket's files from the divvy.

    The maintenance ticket itself stays claimable: it is the work that unblocks the rest.
    Every other pool item whose touchpoints collide with one of its files is removed from
    the clusters (so neither the divvy nor `claim_cluster` hands it out) and named on the
    maintenance ticket's cluster with the files it holds.
    """
    if not holds:
        return clusters
    # Recompute overlap from the declared areas where present; a cluster can carry an item
    # whose areas came from prediction, so read `areas` first and fall back to touchpoints.
    repos = items_svc.project_repos(db, pool)
    held: dict[str, tuple[dict, list[str]]] = {}
    by_id = {it.id: it for it in pool}
    for item in pool:
        item_repo = items_svc.item_repo(db, item, repos)
        item_areas = areas.get(item.id) or list(item.touchpoints or [])
        hit = _update_hold_hit(item, holds, repo=item_repo, areas=item_areas)
        if hit:
            held[item.id] = hit
    if not held:
        return clusters

    held_by_ticket: dict[str, list[str]] = {}
    for item_id, (hold, _overlap) in held.items():
        held_by_ticket.setdefault(hold["id"], []).append(by_id[item_id].key)

    out: list[dict] = []
    for cluster in clusters:
        ids = [i for i in (cluster.get("items") or []) if isinstance(i, str)]
        if not any(i in held for i in ids):
            out.append(cluster)
            continue
        free = [i for i in ids if i not in held]
        if not free:
            continue
        if len(free) == len(ids):
            out.append(cluster)
        else:
            out.extend(_partition(free, areas, predicted, hards, shared))

    for cluster in out:
        for hold in holds:
            if hold["id"] not in (cluster.get("items") or []):
                continue
            held_keys = sorted(set(held_by_ticket.get(hold["id"]) or []))
            if not held_keys:
                continue
            cluster["held_because"] = list(cluster.get("held_because") or []) + [{
                "area": "",
                "reserved": "maintenance",
                "by": hold["key"],
                "holds": list(hold["files"]),
                "held": held_keys,
                "rule": (f"{hold['key']} is an open maintenance ticket for this update "
                         f"and holds {', '.join(hold['files'])}"),
            }]
    return out


def _with_reservations(db: Session, clusters: list[dict], project_id: str | None,
                       *, lease_seconds: int) -> list[dict]:
    """Mark each cluster whose AREAS are reserved, and say when the earliest frees (GRPH-803).

    An item's lease and its areas are different holds, and the pool only knew about the first.
    `claimable` excludes an item somebody has claimed; it says nothing about an item nobody
    holds whose files are reserved by an agent working something else. So every cluster read
    as free, a wave spawned a child for each, and each was refused by `claim_cluster` on
    arrival — one real run burned all ten children and minted nothing.

    `_delegate_next` has always skipped clusters with `held_by`. Nothing ever set it, so that
    guard has never once fired: a check that reads as protection and is not.

    The free-at time is here because "wait" and "give up" are different instructions, and the
    supervisor cannot tell them apart without it.
    """
    from datetime import timezone

    from app.services import fleet as fleet_svc

    now = items_svc.utcnow()
    taken = fleet_svc.active_reservations(db, project_id, now=now)
    if not taken:
        return clusters
    hards = fleet_svc.project_hard_areas(db, project_id)
    shared = _shared_patterns(db, project_id)
    for cluster in clusters:
        areas = list(cluster.get("areas") or [])
        holders, soonest = set(), None
        blocking: list[dict] = []
        sharing: list[dict] = []
        for row in taken:
            overlap = fleet_svc.hard_collide(areas, [row.area], hards)
            if not overlap:
                # A SOFT overlap (GRPH-1389): claimable, but said, so a drain can report that
                # it spawned alongside another lease instead of looking like it never saw it.
                soft = fleet_svc.areas_collide(
                    _comparable(areas, shared), _comparable([row.area], shared))
                if soft and len(sharing) < 3:
                    sharing.append({"area": soft[0], "reserved": row.area, "by": row.agent_id})
                continue
            holders.add(row.agent_id)
            if len(blocking) < 3:
                # WHICH of this cluster's areas the hold covers, and by which rule (GRPH-833).
                # `because` above explains why the cluster's own members merged; this explains
                # why the whole cluster is unavailable, which is the question an operator
                # staring at an idle fleet is actually asking. Capped for the reason `because`
                # is: a reason nobody reads is not a reason.
                mine = overlap[0]
                blocking.append({
                    "area": mine, "reserved": row.area, "by": row.agent_id,
                    "rule": clustering.why_match(mine, row.area) or "prefix",
                })
            expires = row.expires_at
            if expires is not None:
                expires = expires if expires.tzinfo else expires.replace(tzinfo=timezone.utc)
                soonest = expires if soonest is None else min(soonest, expires)
        if holders:
            # Merged, not replaced: a review hold (`_occupy_review_globs`) may already be here.
            cluster["held_by"] = sorted(holders | set(cluster.get("held_by") or []))
            cluster["free_in"] = (max(0, int((soonest - now).total_seconds()))
                                  if soonest is not None else None)
            cluster["held_because"] = list(cluster.get("held_because") or []) + blocking
        elif sharing:
            # Merged: a review member's overlap (GRPH-2818) may already be here.
            cluster["soft_overlap"] = (list(cluster.get("soft_overlap") or []) + sharing)[:3]
    return clusters


def _unexpired(db: Session, project_id: str | None, *, now):
    """Reservations whose clock has not run out, offline holders included.

    Deliberately NOT `active_reservations`, which is the one the divvy asks and which drops a
    dead holder's rows so they stop blocking. This is the diagnostic view: a row that exists
    and is being ignored is exactly what an operator staring at an idle fleet needs to see,
    and the two functions disagreeing is the answer rather than a bug.
    """
    from datetime import timezone

    from app.models import AreaReservation
    from sqlalchemy import select as _select

    rows = db.scalars(_select(AreaReservation)).all()
    out = []
    for r in rows:
        expires = r.expires_at
        if expires is not None and expires.tzinfo is None:
            expires = expires.replace(tzinfo=timezone.utc)
        if expires is None or expires > now:
            out.append(r)
    if project_id:
        from app.models import Item as _Item

        # The ids only (GRPH-3206): this listed every item of the project whole, done ones
        # and their evidence included, to keep the ids.
        item_ids = set(db.scalars(_select(_Item.id).where(_Item.project_id == project_id)))
        out = [r for r in out if r.item_id in item_ids]
    return out


def _holder_state(fleet_svc, agent, now) -> str:
    """`working`/`idle`/`reviewing`, `offline`, or `retired` — one definition, two readers.

    `retired` is a seat that can never register again, so its hold will never be released by
    the holder coming back; `offline` will lapse on its lease, and waiting is reasonable. The
    two look identical from a cluster and call for different moves.

    `unknown` is defensive and, today, UNREACHABLE: `AreaReservation.agent_id` is a
    non-nullable foreign key, so every reservation has an agent row. It is left in so that
    making that column nullable later cannot make a holderless reservation read as live —
    which is the direction that matters. Said here rather than tested, because a test for a
    state the schema forbids would assert against a fixture rather than against the system.
    """
    if agent is None:
        return "unknown"
    if fleet_svc.retired(agent, now=now):
        return "retired"
    return fleet_svc.presence_state(agent, now=now)


def holds(db: Session, project_id: str | None) -> list[dict]:
    """Every live area reservation: what is held, by whom, and until when (GRPH-833).

    **The missing surface, and the cost of not having it was a wrong conclusion rather than a
    slow one.** Mid-wave, with full repository access, the item touchpoints in hand and time to
    think, the operator decided an item was being wrongly held and inferred directory-level
    clustering from the symptom. A later spawn into a genuinely disjoint cluster disproved it.
    `--max-workers 3` yielding one running child is a symptom anybody can see; why, was not
    readable anywhere.

    Clusters already carry `held_by` and `free_in` (GRPH-803) and that was not enough, because
    a cluster is only in the pool while its items are CLAIMABLE. The moment an item is claimed
    its cluster leaves the partition, and its reservation — which is still blocking everybody
    else — is visible on no read at all. This one is keyed on the reservation, so a hold is
    listed whether or not the work it belongs to is still on offer.

    `holder_state` is the field that answers the actual question. "Held by SA-A39" invites the
    reader to go and find SA-A39; "held by SA-A39, which is offline, frees in 412s" IS the
    diagnosis, and it is the sentence the operator spent a wave not having.
    """
    from datetime import timezone

    from sqlalchemy import select

    from app.models import Agent
    from app.services import fleet as fleet_svc

    now = items_svc.utcnow()
    # EVERY unexpired reservation, not `active_reservations` — and that difference is the
    # point rather than an oversight. `active_reservations` already drops a holder the roster
    # calls offline (GRPH-808), so a row this function fetched through it could only ever
    # report a live holder, and `holder_state` would have had a branch that can never fire:
    # a field that reads as protection and is not, which is the shape this repository keeps
    # finding. Listing the ignored rows AND saying they are ignored is what turns "there is a
    # reservation on this path" from a puzzle into a sentence.
    rows = _unexpired(db, project_id, now=now)
    _blocking_rows = fleet_svc.active_reservations(db, project_id, now=now)
    # GRPH-3206: the holders and the item keys in one read each, not one per reservation
    # (and the item read was the whole row, description and evidence included).
    agent_ids = {r.agent_id for r in rows if r.agent_id}
    agents = ({a.id: a for a in db.scalars(select(Agent).where(Agent.id.in_(agent_ids)))}
              if agent_ids else {})
    keys = items_svc.rendered_keys(db, [r.item_id for r in rows if r.item_id])
    out: list[dict] = []
    for row in sorted(rows, key=lambda r: (r.agent_id or "", r.area or "")):
        agent = agents.get(row.agent_id) if row.agent_id else None
        expires = row.expires_at
        if expires is not None and expires.tzinfo is None:
            expires = expires.replace(tzinfo=timezone.utc)
        out.append({
            "area": row.area,
            "agent_id": row.agent_id,
            # Three states, not two. `retired` is a seat that can never register again, so its
            # hold will never be released by the holder returning — which is a different
            # instruction from `offline`, where waiting is the right move (GRPH-814).
            "holder_state": _holder_state(fleet_svc, agent, now),
            # Whether this row is actually keeping anybody out. A reservation held by an
            # offline agent still EXISTS — it is simply ignored — and an operator who can see
            # the row but not that fact goes looking for a collision that is not happening.
            "blocking": any(r.id == row.id for r in _blocking_rows),
            "item": keys.get(row.item_id, row.item_id),
            # Declared or inferred. A predicted area is a guess about files nobody listed, and
            # an operator deciding whether a hold is legitimate needs to know which it is.
            "predicted": bool(row.predicted),
            "free_in": (max(0, int((expires - now).total_seconds()))
                        if expires is not None else None),
        })
    return out


# --- Decisions (PRD-60 D8 / GRPH-1138) ---------------------------------------------------
#
# Clustering above is computed on every read and never decided. A decision is a persisted
# answer keyed by the cluster's member set; it lives only while that exact set is a cluster.

DECISIONS = ("serialize", "parallel", "hold", "override", "snooze")
# Who may override. A worker credential is refused: overlapping claims are the one decision
# that removes the protection every other path relies on, so it stays with the people who
# planned the work or own the project.
OVERRIDE_AUTHORITY = ("planner", "owner")


class DecisionError(ValueError):
    """A decision that cannot be made as asked (unknown cluster, bad order, bad kind)."""


class OverrideRefused(PermissionError):
    """Override attempted without planner or project-owner authority."""


def member_key(ids: list[str]) -> str:
    return ",".join(sorted(ids))


def _aware(dt):
    from datetime import timezone

    if dt is None:
        return None
    return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)


def open_clusters(db: Session, project_id: str | None) -> list[dict]:
    """Collision clusters over every NOT-DONE item, claimed ones included.

    A decision has to survive its own first claim: after `serialize`, the leader is taken and
    leaves the claimable pool, and a cluster computed over the claimable pool alone would then
    be a different member set and expire the decision it just made. Decisions are therefore
    judged against this wider partition, and only an item joining, leaving or finishing changes
    the set."""
    pool = items_svc.list_items(db, project_id=project_id, open_only=True)
    from app.services import fleet as fleet_svc
    areas, predicted = _areas_for(db, pool, project_id)
    return _partition([it.id for it in pool], areas, predicted,
                      fleet_svc.project_hard_areas(db, project_id),
                      _shared_patterns(db, project_id))


# Statuses of work that could run at the same time now (GRPH-3400). Blocked and backlog work
# cannot, so it neither makes nor joins a row Triage asks a person about.
ACTIVE_STATUSES = ("next", "in_progress", "review")


def active_clusters(db: Session, project_id: str | None) -> list[dict]:
    """Collision clusters over only the items that could run together now.

    Partitioned afresh rather than filtered from `open_clusters`: a blocked ticket must not
    join two others through a chain. Decisions are still judged against `open_clusters` too
    (see `_live`), so a decision survives its first claim."""
    pool = [it for it in items_svc.list_items(db, project_id=project_id, open_only=True)
            if it.status in ACTIVE_STATUSES]
    from app.services import fleet as fleet_svc
    areas, predicted = _areas_for(db, pool, project_id)
    return _partition([it.id for it in pool], areas, predicted,
                      fleet_svc.project_hard_areas(db, project_id),
                      _shared_patterns(db, project_id))


def _live(db: Session, project_id: str | None, *, clusters: list[dict] | None = None):
    """Decisions not undone and whose member set is still a cluster; expires the rest."""
    from sqlalchemy import select

    from app.models import CollisionDecision

    rows = db.scalars(select(CollisionDecision).where(
        CollisionDecision.project_id == project_id,
        CollisionDecision.undone_at.is_(None), CollisionDecision.expired_at.is_(None))).all()
    if not rows:
        return []
    keys = {member_key(c["items"]) for c in (clusters if clusters is not None
                                              else open_clusters(db, project_id))}
    # A decision made on a Triage row names the active cluster, which is narrower than the
    # open one; it stays live while either set is still a cluster.
    keys |= {member_key(c["items"]) for c in active_clusters(db, project_id)}
    now = items_svc.utcnow()
    live = []
    for r in rows:
        if r.member_key in keys:
            live.append(r)
        else:
            r.expired_at = now
    db.commit()
    return live


def _record(db: Session, project_id: str, action: str, row, actor: str, meta: dict) -> None:
    from app.services import events as events_svc

    events_svc.record(db, actor_type="system" if not actor else "user", actor_id=actor,
                      actor_label=actor, surface="rest", action=action,
                      target_type="collision_decision", target_id=str(row.id),
                      project_id=project_id,
                      meta={"decision": row.decision, "members": row.members, **meta})


def decide(db: Session, project_id: str, members: list[str], decision: str, *,
           authority: str, actor: str = "", order: list[str] | None = None,
           snooze_until=None):
    """Record a decision for the cluster whose members are exactly `members`.

    `authority` is `planner`, `owner` or anything else (`writer`, `worker`). Only the first
    two may `override`. `serialize` and `hold` add dependency links, recorded on the row so
    `undo` removes exactly those."""
    from app.models import CollisionDecision
    from app.services import keys as keys_svc
    from app.services import links as links_svc

    if decision not in DECISIONS:
        raise DecisionError(f"unknown decision {decision!r}; one of {', '.join(DECISIONS)}")
    if decision == "override" and authority not in OVERRIDE_AUTHORITY:
        raise OverrideRefused("override needs a planner or the project owner; a worker "
                              "credential may not allow overlapping claims")
    ids = [keys_svc.resolve_item(db, m) or m for m in members]
    clusters = open_clusters(db, project_id) + active_clusters(db, project_id)
    if not any(c["collides"] and member_key(c["items"]) == member_key(ids) for c in clusters):
        raise DecisionError("those items are not a current collision cluster; it may have "
                            "changed — reload triage")
    if decision == "snooze" and snooze_until is None:
        raise DecisionError("snooze needs snooze_until")

    by_id = {it.id: it for it in items_svc.list_items(db, project_id=project_id)}
    seq = ([keys_svc.resolve_item(db, m) or m for m in order] if order else
           sorted(ids, key=lambda i: (by_id[i].sort_order, by_id[i].number or 0)))
    if sorted(seq) != sorted(ids):
        raise DecisionError("order must list each cluster member exactly once")

    # Replace an earlier answer to the same cluster rather than stacking two.
    for old in _live(db, project_id, clusters=clusters):
        if old.member_key == member_key(ids):
            undo(db, old.id, actor=actor)

    added: list[list[str]] = []
    if decision in ("serialize", "hold"):
        existing = {(lk.a, lk.b) for lk in links_svc.list_links(db, project_id)
                    if lk.type == "dependency"}
        pairs = ([(seq[i + 1], seq[i]) for i in range(len(seq) - 1)] if decision == "serialize"
                 else [(f, seq[0]) for f in seq[1:]])
        for follower, leader in pairs:
            if (follower, leader) in existing or (leader, follower) in existing:
                continue
            links_svc.create_link(db, a=follower, b=leader, type_="dependency",
                                  reason=f"collision {decision}", project_id=project_id)
            added.append([follower, leader])

    row = CollisionDecision(
        project_id=project_id, member_key=member_key(ids), members=sorted(ids),
        decision=decision, order=seq, links_added=added,
        snooze_until=snooze_until if decision == "snooze" else None, decided_by=actor)
    db.add(row)
    db.commit()
    db.refresh(row)
    _record(db, project_id, "collision_decide", row, actor, {"links_added": added})
    return row


def undo(db: Session, decision_id: int, *, actor: str = ""):
    """Undo a decision: remove the links it added (and only those) and stamp `undone_at`."""
    from sqlalchemy import and_, delete, or_

    from app.models import CollisionDecision, Link

    row = db.get(CollisionDecision, decision_id)
    if row is None:
        raise DecisionError("no such decision")
    if row.undone_at is not None:
        return row
    pairs = [tuple(p) for p in (row.links_added or [])]
    if pairs:
        db.execute(delete(Link).where(
            Link.type == "dependency", Link.project_id == row.project_id,
            or_(*[and_(Link.a == a, Link.b == b) for a, b in pairs])))
    row.undone_at = items_svc.utcnow()
    db.commit()
    _record(db, row.project_id, "collision_undo", row, actor, {"links_removed": pairs})
    return row


def decisions(db: Session, project_id: str) -> list:
    """Live decisions (undone and expired ones dropped; a lapsed snooze is not live)."""
    now = items_svc.utcnow()
    return [r for r in _live(db, project_id)
            if not (r.decision == "snooze" and _aware(r.snooze_until) <= now)]


def triage(db: Session, project_id: str) -> list[dict]:
    """Colliding clusters nobody has answered: the triage feed. A cluster reappears here when
    its decision is undone or expires, or its snooze runs out."""
    clusters = active_clusters(db, project_id)
    answered = {r.member_key for r in decisions(db, project_id)}
    return [c for c in clusters if c["collides"] and member_key(c["items"]) not in answered]


def override_item_sets(db: Session, project_id: str | None) -> list[set[str]]:
    """Member sets of live overrides. A claimable cluster whose members sit inside one may
    be claimed over the reservations of the others in it — that cluster only."""
    if not project_id:
        return []
    return [set(r.members) for r in decisions(db, project_id) if r.decision == "override"]
