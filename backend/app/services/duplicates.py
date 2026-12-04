"""Auto-duplicate detection (AL-21): embed a submission and surface similar
existing items/requests above a threshold before it enters triage.

Embeds candidates on the fly via the configured Embedder — provider-agnostic and
fine for the current corpus size. (For large corpora with a real provider, persist
item/request embeddings; the interface here stays the same.)
"""
from __future__ import annotations

import math

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.providers import cosine_similarity, get_embedder
from app.models import Item, Request

DEFAULT_THRESHOLD = 0.55


def find_duplicates(
    db: Session,
    text: str,
    *,
    project_id: str = "core",
    threshold: float = DEFAULT_THRESHOLD,
    top_k: int = 5,
    exclude_request_id: str | None = None,
) -> list[dict]:
    embedder = get_embedder()
    qv = embedder.embed(text)

    scored: list[dict] = []
    for req in db.scalars(select(Request).where(Request.project_id == project_id)).all():
        if req.id == exclude_request_id:
            continue
        score = cosine_similarity(qv, embedder.embed(req.title))
        scored.append({"kind": "request", "id": req.id, "title": req.title, "type": req.type, "score": score})
    for item in db.scalars(select(Item).where(Item.project_id == project_id)).all():
        score = cosine_similarity(qv, embedder.embed(f"{item.title} {item.description}"))
        scored.append({"kind": "item", "id": item.id, "title": item.title, "status": item.status, "score": score})

    hits = [s for s in scored if s["score"] >= threshold]
    hits.sort(key=lambda s: s["score"], reverse=True)
    for h in hits:
        h["score"] = round(h["score"], 4)
    return hits[:top_k]


def _embed_all(embedder, texts: list[str]) -> list[list[float]]:
    """Each text embedded once: one batch call where the provider has `embed_many`."""
    if not texts:
        return []
    batch = getattr(embedder, "embed_many", None)
    if callable(batch):
        return list(batch(texts))
    return [embedder.embed(t) for t in texts]


def find_duplicates_many(
    db: Session,
    requests: list[Request],
    *,
    project_id: str = "core",
    threshold: float = DEFAULT_THRESHOLD,
    top_k: int = 5,
) -> dict[str, list[dict]]:
    """`find_duplicates(req.title, exclude_request_id=req.id)` for every request in
    `requests`, keyed by request id, from ONE read of the corpus (GRPH-2152).

    The per-request form re-read and re-embedded every request and item in the project for
    each request it was asked about: a 109-row triage queue against 2,000 items was ~230k
    embedder calls and 218 full-table reads. Here each corpus text is embedded once and the
    comparisons run in memory. The hits, their order and their ties are what the per-request
    form returns: candidates are scored in the same order (requests, then items, each in the
    order the same SELECT returns them) and sorted with the same stable sort.
    """
    if not requests:
        return {}
    embedder = get_embedder()
    reqs = db.scalars(select(Request).where(Request.project_id == project_id)).all()
    items = db.scalars(select(Item).where(Item.project_id == project_id)).all()
    vecs = _embed_all(embedder, [r.title for r in reqs]
                      + [f"{i.title} {i.description}" for i in items])
    candidates = ([({"kind": "request", "id": r.id, "title": r.title, "type": r.type}, v)
                   for r, v in zip(reqs, vecs)]
                  + [({"kind": "item", "id": i.id, "title": i.title, "status": i.status}, v)
                     for i, v in zip(items, vecs[len(reqs):])])
    by_id = {r.id: v for r, v in zip(reqs, vecs)}
    # `cosine_similarity`'s own arithmetic, with each vector's norm taken once instead of once
    # per comparison: the same operations in the same order, so the same float.
    normed = [(meta, v, math.sqrt(math.sumprod(v, v))) for meta, v in candidates]
    out: dict[str, list[dict]] = {}
    for req in requests:
        qv = by_id.get(req.id)
        if qv is None:
            qv = embedder.embed(req.title)
        na = math.sqrt(math.sumprod(qv, qv))
        hits = []
        for meta, v, nb in normed:
            if meta["id"] == req.id:
                continue
            score = 0.0 if na == 0 or nb == 0 else math.sumprod(qv, v) / (na * nb)
            if score >= threshold:
                hits.append({**meta, "score": score})
        hits.sort(key=lambda s: s["score"], reverse=True)
        for h in hits:
            h["score"] = round(h["score"], 4)
        out[req.id] = hits[:top_k]
    return out
