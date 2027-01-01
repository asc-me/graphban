"""Memory shard service — semantic search over pgvector with a SQLite fallback."""
# area: knowledge
from __future__ import annotations

import fnmatch
import hashlib
import json
import logging
import re
import time
import uuid
from datetime import datetime, timezone

import numpy as np

from sqlalchemy import and_, bindparam, func, or_, select, text
from sqlalchemy.orm import Session

from app.config import settings
from app.embeddings import cosine_similarity, get_embedder, safe_embed
from app.errors import Validation
from app.models import CodeNode, Event, Item, LessonOutcome, MemoryShard, Project
from app.services import events as events_svc

logger = logging.getLogger("graphban.memory")


def _includes_global(db: Session, project_id: str) -> bool:
    """Whether project-less ("global", project_id IS NULL) shards should surface in
    THIS project's memory. Honors the project's `share_global_memory` opt-out
    (AL-71) — previously ignored, so global shards bled into every project. In
    hosted mode global shards can't be created at all, so this stays False and no
    tenant's memory ever crosses into another's."""
    if settings.hosted_mode:
        return False
    project = db.get(Project, project_id)
    return bool(project and project.share_global_memory)


REACHES = ("project", "org")
LESSON_CLASSES = ("correction", "drift", "preference", "observation")  # "" is unclassified
SHARD_CLASSES = ("pitfall", "convention", "principle")  # "" is unclassified
UNCLASSIFIED_FILTER = "unclassified"
CAUGHT_STATES = ("caught", "missed", "unknown", "mixed")
ELIGIBILITIES = ("ineligible", "eligible", "unverifiable", "promoted")
TRENDS = ("dropping", "stable", "rising", "unmeasured")
OUTCOME_KINDS = ("caught", "missed", "applied", "contradicted")
OUTCOME_SOURCES = ("human", "recurrence", "evidence")
ORIGIN_PATH_STATES = ("ok", "gone", "unknown", "unindexed", "changed")
TRANSFERABILITY_STATES = ("unverified", "evidenced", "unverifiable", "overridden")
CLUSTER_SCAN_STATES = ("scanned", "cluster_scope_unmeasured")

ORG_INDEPENDENCE_NEED = 3
_MISS_KINDS = ("missed", "contradicted")


def sibling_project_ids(db: Session, project_id: str | None) -> set[str]:
    """Projects whose org-reach shards may surface for `project_id`.

    Hosted isolation is `org_id`, not "every NULL org_id": empty org_id matching
    other empty org_ids would leak across tenants. Self-host has no tenants, so
    every project on the instance is a sibling.
    """
    if not project_id:
        return set()
    project = db.get(Project, project_id)
    if project is None:
        return {project_id}
    if settings.hosted_mode:
        if project.org_id is None:
            return {project_id}
        return set(db.scalars(select(Project.id).where(Project.org_id == project.org_id)).all())
    return set(db.scalars(select(Project.id)).all())


def _project_match_where(project_id: str, sibling_ids: set[str], include_global: bool):
    """SQLAlchemy predicate for list_shards / list_lessons."""
    clauses = [MemoryShard.project_id == project_id]
    if sibling_ids:
        clauses.append(
            (MemoryShard.reach == "org") & MemoryShard.project_id.in_(sibling_ids)
        )
    if include_global:
        clauses.append(MemoryShard.project_id.is_(None))
    return or_(*clauses)


def _project_match_sql(include_global: bool) -> str:
    """Raw AND … clause for Postgres search_memory (`<=>` path).

    Bind :pid and :sibling_ids the same way today's :pid is bound.
    """
    extra = " OR project_id IS NULL" if include_global else ""
    return (
        "AND (project_id = :pid"
        " OR (reach = 'org' AND project_id IN :sibling_ids)"
        f"{extra})"
    )


def candidate_expiry_map(db: Session, shards) -> dict[str | None, int]:
    """`project_id -> memory_candidate_expiry_days` for the projects these shards belong to.
    A project-less (global) shard, or an unknown project, keeps `CANDIDATE_EXPIRY_DAYS`."""
    pids = {s.project_id for s in shards if s.project_id is not None}
    out: dict[str | None, int] = {None: CANDIDATE_EXPIRY_DAYS}
    if pids:
        for pid, days in db.execute(
            select(Project.id, Project.memory_candidate_expiry_days).where(Project.id.in_(pids))
        ).all():
            out[pid] = int(days or CANDIDATE_EXPIRY_DAYS)
    return out


def age_state(
    shard: MemoryShard, *, now: datetime | None = None, expiry_days: int | None = None,
) -> str:
    """`fresh` | `expired` | `stale` — the decay clock (GRPH-306 / PRD-16).

    Computed from `created_at` rather than stored, so it cannot drift out of step with the
    row and there is no sweep to forget to run.

    Two different fates, because they mean different things:

    - a CANDIDATE nothing has repeated in `expiry_days` (the project's
      `memory_candidate_expiry_days`; `CANDIDATE_EXPIRY_DAYS` when not given) has gone cold — it was
      never corroborated and is dropped from retrieval;
    - a PUBLISHED shard with no fresh support in `PUBLISHED_STALE_DAYS` is `stale`-FLAGGED,
      never hidden. Something a human stood behind does not stop being true because nobody
      restated it lately, and silently retiring it would delete the corpus's oldest and
      most-settled knowledge first.
    """
    created = shard.created_at
    if created is None:
        return "fresh"
    now = now or datetime.now(timezone.utc)
    if created.tzinfo is None:
        created = created.replace(tzinfo=timezone.utc)
    # A person's Keep restarts the clock for a published shard (GRPH-1180).
    kept = _aware(shard.kept_at) if shard.kept_at is not None else None
    if kept is not None and kept > created:
        created = kept
    days = (now - created).days
    if shard.status == "candidate" and days >= (CANDIDATE_EXPIRY_DAYS if expiry_days is None else expiry_days):
        return "expired"
    if shard.status == "published" and days >= PUBLISHED_STALE_DAYS:
        return "stale"
    return "fresh"


def list_shards(
    db: Session, project_id: str | None = None, status: str | None = None,
    include_expired: bool = False, limit: int | None = None,
) -> list[MemoryShard]:
    """`include_expired` exists for the review UI and for tests, so an expired candidate is
    still REACHABLE — PRD-16 asks that it stop appearing in retrieval "without being
    hard-deleted", and a row nothing can fetch is deleted in every way that matters."""
    stmt = select(MemoryShard)
    if project_id:
        stmt = stmt.where(_project_match_where(
            project_id,
            sibling_project_ids(db, project_id),
            _includes_global(db, project_id),
        ))
    if status is not None:
        stmt = stmt.where(MemoryShard.status == status)
    stmt = stmt.order_by(MemoryShard.created_at.desc())
    rows = list(db.scalars(stmt).all())
    if not include_expired:
        expiry = candidate_expiry_map(db, rows)
        rows = [r for r in rows
                if age_state(r, expiry_days=expiry.get(r.project_id)) != "expired"]
    # Applied AFTER the expiry filter, deliberately. `LIMIT` in SQL would cap the rows read and
    # then drop expired ones from that page, so a caller asking for 50 could receive 30 and read
    # it as "that is all there is" — the shape where an absence looks like a clean result. This
    # way `limit` means "this many live shards", which is what the caller asked for.
    return rows[:limit] if limit else rows


def add_memory(
    db: Session,
    *,
    text_body: str,
    scope: str = "global",
    source: str = "",
    item_id: str | None = None,
    project_id: str | None = "core",
    fresh: bool = True,
    status: str = "published",
    origin: str = "",
    auto_triage: bool = True,
    embed_text: str | None = None,
    actor_user_id: str | None = None,
    attributed_project_id: str | None = None,
) -> MemoryShard:
    """`embed_text` lets a producer store a READABLE shard while the ladder compares only
    its content (GRPH-350).

    Everything else embeds exactly what it stores, which is right until a producer writes
    structure. Episodes do: every one carries `Tool:` / `Attempted:` / `Failed:` and, until
    this existed, a ~70-character sentence naming its state. `bge-m3` embeds all of it, so
    two episodes about unrelated tools scored as near-duplicates on their preamble — and
    cluster size is what the ladder promotes on, so the FORMAT was manufacturing the
    corroboration. The first promotion pass over the episode corpus returned 18 accepts
    split exactly 6/6/6 across the three states, which is what that looks like.

    Optional and defaulting to the stored text, so no existing producer changes behaviour.
    """
    # Redact BEFORE the row exists (GRPH-305). Scrubbing at publish time is too late: a
    # candidate is already persisted and already searchable, so the leak has happened.
    # Here, every producer inherits it — ingest, extract_lessons, the grill, agent writes.
    from app.services.scrub import scrub

    text_body, _redacted = scrub(text_body)
    # Scrubbed too: it never reaches a row, but a producer should not have to know that in
    # order to reason about where a secret can end up.
    vector_source = scrub(embed_text)[0] if embed_text else text_body
    shard = MemoryShard(
        id="m_" + uuid.uuid4().hex[:10],
        text=text_body,
        # Records that the redactor RAN, not that it found something. A False here means
        # "written before this existed", which is a different claim from "clean".
        scrubbed=True,
        scope=scope,
        source=source or ("global" if scope == "global" else (f"from {item_id}" if item_id else "")),
        item_id=item_id,
        project_id=project_id,
        # Never lose the write to a down embedder — backfill fills a NULL vector later.
        embedding=safe_embed(vector_source),
        fresh=fresh,
        status=status,
        origin=origin,
        actor_user_id=actor_user_id,
        attributed_project_id=attributed_project_id,
    )
    if status == "published":
        snapshot_cited_code(db, shard)
    db.add(shard)
    db.commit()
    db.refresh(shard)
    # Agent candidates are triaged on write (AL-227): the scorer may auto-reject or
    # auto-publish per the project's toggles, giving the agent instant feedback in
    # the same call. Human/published writes skip it (only candidates are triaged).
    if auto_triage and shard.status == "candidate":
        shard = triage_candidate(db, shard)
    return shard


def cluster_candidates(
    db: Session, *, project_id: str | None = None, threshold: float = 0.88, min_size: int = 2
) -> list[list[MemoryShard]]:
    """Group candidate shards by embedding similarity — recurring agent lessons
    worth promoting together (AL-50). When the same correction shows up N times,
    it points at an underlying principle that deserves a durable owner (the
    feedback thesis). Greedy single-pass; returns clusters of size >= min_size,
    largest first. Small by construction — it runs over the review queue only."""
    cands = [
        s for s in list_shards(db, project_id=project_id, status="candidate")
        if s.embedding is not None
    ]
    vecs = {s.id: list(s.embedding) for s in cands}  # coerce pgvector arrays → lists
    used: set[str] = set()
    clusters: list[list[MemoryShard]] = []
    for i, a in enumerate(cands):
        if a.id in used:
            continue
        group = [a]
        used.add(a.id)
        for b in cands[i + 1:]:
            if b.id in used:
                continue
            if cosine_similarity(vecs[a.id], vecs[b.id]) >= threshold:
                group.append(b)
                used.add(b.id)
        if len(group) >= min_size:
            clusters.append(group)
    clusters.sort(key=len, reverse=True)
    return clusters


# --- Candidate scoring (AL-151) -------------------------------------------------
# Similarity + heuristics over embeddings we already store — no LLM, works offline.
_SIM_STRONG = 0.88     # corroborated by / clusters with trusted memory (matches cluster threshold)
_SIM_DUP = 0.95        # near-identical → duplicate of an existing published shard
_SIM_REJECTED = 0.85   # resembles something a human already rejected
# Auto-triage (AL-227): auto-publish is reserved for the strongest corroboration —
# a higher bar than the advisory "accept" so novel recurrence alone won't publish.
_AUTO_ACCEPT_MIN = 0.9


# Published shards that NO human ever assessed. `trusted` (AL-280) publishes on write
# with nothing looked at; `agent` (AL-282) passed a judge but no person. Both are real
# memory and both surface in search — they are simply not evidence that a NEW claim is
# sound, which is what the corroboration signal is supposed to mean.
#
# This is what stops a long unattended run from hollowing out the review boundary: without
# it, months of unreviewed shards become the pool that later candidates are measured
# against, so new junk auto-accepts for corroborating with old junk and the gate reads as
# enabled while meaning nothing.
_UNVETTED_SOURCES = ("trusted", "agent")


class VecPool(list):
    """A `[(shard, vector)]` pool that normalises its vectors ONCE (GRPH-1227).

    `score_candidates` compares every candidate against the same published and rejected
    pools. Rebuilding each pool member's norm per candidate was 80 × 1,300 × 1024-dim
    passes on the deployed instance; the matrix here is built on first use and reused.
    It is a list so every existing caller that iterates or appends still works — and an
    append drops the cached matrix rather than leaving it a member short."""

    _mat: np.ndarray | None = None

    def append(self, item):  # noqa: D401 — list API
        self._mat = None
        super().append(item)

    def matrix(self) -> np.ndarray:
        if self._mat is None or len(self._mat) != len(self):
            self._mat = _unit_rows([v for _, v in self])
        return self._mat


def _unit_rows(vectors: list[list[float]]) -> np.ndarray:
    """Rows scaled to unit length; a zero row stays zero, so it can never be the best match."""
    if not vectors:
        return np.zeros((0, 0))
    mat = np.asarray(vectors, dtype=np.float64)
    norms = np.linalg.norm(mat, axis=1, keepdims=True)
    norms[norms == 0] = 1.0
    return mat / norms


def unit_sims(mat: np.ndarray, unit: np.ndarray) -> np.ndarray:
    """Each row of `mat` dotted with `unit`: the cosine scores against a unit-normalised pool.

    `np.einsum` rather than `mat @ unit` on purpose (GRPH-2212). `@` hands the product to
    BLAS, and the OpenBLAS numpy ships on Linux runs every matrix-vector product on one
    thread per core. These products are small (a pool of ~1,300 x 384) and the callers make
    one per row — 2,000 per lessons call — so the threads spend the call waking, spinning
    and contending: measured on numpy 2.5.4 in Linux, 1,333 of them took 0.04 s on an idle
    8-core host and 40 s of CPU each with eight processes doing it at once, against 0.25 s
    for this loop under the same load. A uvicorn worker beside other requests is the
    second case. einsum without `optimize` stays in numpy's own single-threaded kernel."""
    return np.einsum("ij,j->i", mat, unit)


def _corroboration_pool(db: Session, project_id: str | None) -> VecPool:
    return VecPool(
        (s, list(s.embedding))
        for s in list_shards(db, project_id=project_id, status="published")
        if s.embedding is not None and s.scoring_source not in _UNVETTED_SOURCES
    )


def _best_match(vec: list[float], pool: list[tuple[MemoryShard, list[float]]]) -> tuple[MemoryShard | None, float]:
    """The most-similar shard in `pool` and its cosine score (0.0 if the pool is empty).

    One matrix product against the unit-normalised pool, not a Python loop per member.
    Same answer as the loop it replaced: the first member with the highest score wins, and
    nothing at or below 0.0 is a match."""
    if not pool:
        return None, 0.0
    q = np.asarray(vec, dtype=np.float64)
    nq = float(np.linalg.norm(q))
    if nq == 0:
        return None, 0.0
    mat = pool.matrix() if isinstance(pool, VecPool) else _unit_rows([v for _, v in pool])
    sims = unit_sims(mat, q / nq)
    i = int(np.argmax(sims))
    score = float(sims[i])
    if score <= 0.0:
        return None, 0.0
    return pool[i][0], score


# The promotion ladder (GRPH-306 / PRD-16). Named constants, deliberately, and NOT project
# settings (candidate expiry has since become one, GRPH-1212): we do not know the right values yet, and a slider is how you avoid finding out.
# Pick one number; if it is wrong somebody hits it and we learn something real.
MIN_DISTINCT_SOURCES = 3        # independent sessions before recurrence counts as evidence
MIN_DISTINCT_SOURCES_CORRECTION = 2  # corrections earn trust faster — they are self-punishing
CANDIDATE_EXPIRY_DAYS = 45      # a candidate nothing has repeated has gone cold
PUBLISHED_STALE_DAYS = 120      # a published shard nothing corroborates any more


# Sources that identify a genuine ORIGIN rather than a category. `source` doubles as both:
# an ingested event carries `transcript:<harness>:<session>`, while an ordinary write
# carries `global` or `from <item>` — a bucket every producer shares.
_ORIGIN_PREFIXES = ("transcript:",)


def _origin_of(shard: MemoryShard) -> str | None:
    """The session this shard came from, or None when nothing records one.

    None matters more than it looks. Counting `global` as an origin would collapse every
    agent write in a project into one apparent session, and the ladder would then refuse to
    promote anything an agent learned — a shared PLACEHOLDER is not evidence of a shared
    source, and reading it as one is the same mistake as reading an absence as a clean
    result.
    """
    src = shard.source or ""
    return src if any(src.startswith(p) for p in _ORIGIN_PREFIXES) else None


def _distinct_origins(group) -> int | None:
    """Distinct sessions across a cluster, or None when the signal is not available.

    All-or-nothing on purpose: if any member's origin is unknown, the count is a lower
    bound rather than a fact, and vetoing on a lower bound holds back lessons that may well
    be independent."""
    origins = [_origin_of(g) for g in group]
    if not origins or any(o is None for o in origins):
        return None
    return len(set(origins))


def _cluster_representative(group: list[MemoryShard]) -> MemoryShard:
    """The one member that speaks for a cluster (GRPH-346).

    A cluster IS one recurring lesson — that is exactly what makes its size count as
    evidence — so promoting it must publish one shard, not one per occurrence.

    The medoid, not the first or the longest: the member with the highest total similarity
    to the rest is the one whose wording the others agree on. `Failed to get project`,
    `Failed to list projects` and `Failed to create project` are three spellings of "re-auth
    to Railway", and the medoid picks the phrasing nearest all three rather than whichever
    happened to be written first. Ties fall to the longer text (more of the lesson survives)
    and then to the id, so the choice is stable across runs.
    """
    pairs = [(s, list(s.embedding)) for s in group if s.embedding is not None]
    if not pairs:
        return group[0]
    centrality = {
        s.id: sum(cosine_similarity(v, other) for t, other in pairs if t.id != s.id)
        for s, v in pairs
    }
    return sorted(
        pairs, key=lambda it: (-centrality[it[0].id], -len(it[0].text or ""), str(it[0].id))
    )[0][0]


# Ingested episodes that record no CHANGE, and so cannot be a lesson however often they
# recur. Named for the state rather than listed as "not resolved", so a fourth state added
# later has to be classified deliberately instead of defaulting to promotable (GRPH-350).
_UNPROMOTABLE_STATES = ("unresolved", "transient")


def _unpromotable_state(shard: MemoryShard) -> str | None:
    """`unresolved` | `transient` | None — why this shard must not promote, if it must not.

    Reads `origin`, which is where the ingest runner records the episode's state, and where
    `artifacts._is_unresolved` already reads it for the classification side.
    """
    state = (shard.origin or "").rsplit(":", 1)[-1]
    return state if state in _UNPROMOTABLE_STATES else None


def _is_correction(shard: MemoryShard) -> bool:
    """Correction-class lessons earn trust faster (PRD-16).

    A lesson learned from something GOING WRONG carries its own evidence: the failure
    happened, and nobody writes down a correction they did not need. That is a different
    epistemic footing from a general observation, which is why the gate relaxes rather
    than being uniformly lowered."""
    text = f"{shard.source} {shard.origin} {shard.text}".lower()
    return any(w in text for w in ("fix", "bug", "broke", "regression", "failed",
                                   "corrected", "mistake", "wrong"))


def _score_shard(
    cv: list[float],
    published: list[tuple[MemoryShard, list[float]]],
    rejected: list[tuple[MemoryShard, list[float]]],
    support: int,
    human_derived: bool,
    corroborating: list[tuple[MemoryShard, list[float]]] | None = None,
    distinct_sources: int | None = None,
    correction: bool = False,
) -> tuple[str, float, list[str], str | None]:
    """Score one candidate embedding into (suggestion, confidence, reasons, duplicate_of).

    The single source of truth for the accept/reject/review heuristic — shared by the
    advisory review queue (`score_candidates`) and synchronous auto-triage
    (`triage_candidate`) so both judge a shard identically. Vetoes (rejection
    resemblance, duplication) win over accept signals.

    Two pools, deliberately (AL-282). `published` is every published shard and drives
    DEDUP — a trusted project must still detect duplicates of its own trusted shards, or
    it fills with restatements of one fact. `corroborating` is the vetted subset and
    drives the ACCEPT signal, because "something already published looks like this" is
    only evidence when a human or a judge stood behind that something. Defaults to
    `published` so a caller that doesn't care gets the old single-pool behaviour."""
    if corroborating is None:
        corroborating = published
    best_dup, dup = _best_match(cv, published)
    best_corr, corr = _best_match(cv, corroborating)
    _, rej = _best_match(cv, rejected)
    reasons: list[str] = []
    duplicate_of: str | None = None

    if rej >= _SIM_REJECTED:
        suggestion, confidence = "reject", rej
        reasons.append(f"resembles a previously rejected shard ({rej:.0%})")
    elif dup >= _SIM_DUP and best_dup is not None:
        suggestion, confidence = "reject", dup
        duplicate_of = best_dup.id
        reasons.append(f"near-duplicate of published {best_dup.id} ({dup:.0%}) — merge candidate")
    elif support >= 2 or corr >= _SIM_STRONG:
        suggestion = "accept"
        confidence = min(1.0, max(corr, 0.6 + 0.1 * support) + (0.1 if human_derived else 0.0))
        if support >= 2:
            reasons.append(f"recurs across {support} candidates")
        if corr >= _SIM_STRONG and best_corr is not None:
            reasons.append(f"corroborated by trusted {best_corr.id} ({corr:.0%})")
        if human_derived:
            reasons.append("from a human-reviewed decision")
    else:
        suggestion, confidence = "review", 0.3
        reasons.append("novel — no strong signal either way")

    # Distinct-source recurrence (GRPH-306). A VETO on an accept, never a new accept path —
    # PRD-16's success metric requires the scorer's verdicts to be unchanged for inputs that
    # lack the new signal, and a veto is the only shape that guarantees that.
    #
    # The failure it closes: `support` counts corroborating candidates, and one long session
    # restating itself produces as many as three independent ones. Recurrence within a single
    # source is repetition, not evidence, and promoting on it would let a lesson that happened
    # once look like a pattern.
    if suggestion == "accept" and distinct_sources is not None and support >= 2:
        need = MIN_DISTINCT_SOURCES_CORRECTION if correction else MIN_DISTINCT_SOURCES
        if distinct_sources < need:
            suggestion, confidence = "review", min(confidence, 0.45)
            reasons.append(
                f"recurs {support}× but across only {distinct_sources} source(s) — "
                f"repetition within one session is not independent evidence")

    return suggestion, round(confidence, 3), reasons, duplicate_of


def score_candidates(db: Session, *, project_id: str | None = None, judge: bool = True) -> list[dict]:
    """Advisory accept/reject suggestions for the review queue (AL-151).

    For each candidate, compare its embedding against the trusted (`published`) and
    vetoed (`rejected`) pools and its own recurrence (clusters), then emit a suggestion
    (`accept` | `reject` | `review`), a confidence, and human-readable reasons. Never
    mutates and never auto-publishes — the AL-49 human boundary holds. Sorted most
    actionable first (highest confidence), so obvious accepts/dupes rise to the top.

    A cluster is collapsed to one representative first (GRPH-346), so a recurring lesson
    is offered for promotion ONCE with its recurrence as the evidence, and its other
    occurrences are offered as merges into it.

    Similarity always runs. When `memory_llm_judge` is on, a resolved decider scores
    non-vetoed candidates until `DECIDER_QUEUE_BUDGET_S` (D9); the chat judge is still
    capped at `REVIEW_JUDGE_MAX`. On-demand keep/quality is `advisory_judge`.

    `judge=False` never asks a model (GRPH-1227): a candidate carries only the verdict
    already stored on it, if any. Queue membership and similarity suggestions are identical;
    only fresh judge calls (and a stale-key cached verdict being refused) are skipped. A
    candidate with nothing stored is `not_judged`. GET /candidates/scored uses this
    (GRPH-1242); `refresh_judgements` is what calls `judge=True`."""
    cands = [s for s in list_shards(db, project_id=project_id, status="candidate") if s.embedding is not None]
    hold_items(db, cands)  # the router renders each row's `item_key` (GRPH-2212)
    published = VecPool((s, list(s.embedding)) for s in list_shards(db, project_id=project_id, status="published") if s.embedding is not None)
    rejected = VecPool((s, list(s.embedding)) for s in list_shards(db, project_id=project_id, status="rejected") if s.embedding is not None)
    corroborating = _corroboration_pool(db, project_id)

    # Recurrence: how many candidates each one clusters with (reuse AL-50 clustering).
    cluster_size: dict[str, int] = {}
    cluster_sources: dict[str, int] = {}
    # Every member EXCEPT the one that speaks for the cluster, mapped to it (GRPH-346).
    speaks_for: dict[str, tuple[MemoryShard, list[float]]] = {}
    for group in cluster_candidates(db, project_id=project_id):
        distinct = _distinct_origins(group)
        rep = _cluster_representative(group)
        rep_vec = list(rep.embedding) if rep.embedding is not None else None
        for s in group:
            cluster_size[s.id] = len(group)
            cluster_sources[s.id] = distinct
            if s.id != rep.id and rep_vec is not None:
                speaks_for[s.id] = (rep, rep_vec)

    out: list[dict] = []
    for c in cands:
        # A cluster is ONE lesson. Scoring every member on the cluster's own size made 96
        # accepts out of 19 distinct texts, 32 of them the same string — and publishing that
        # set would have put 32 copies into the corroboration pool, where they would read as
        # 32 independent pieces of evidence for whatever was scored next. The ingest runner
        # closes this exact hole one layer down; the ladder had it open (GRPH-346).
        #
        # Surfaced as a duplicate rather than dropped: a queue that silently shed 77 rows
        # would look like a corpus that never had them.
        rep_pair = speaks_for.get(c.id)
        if rep_pair is not None:
            rep, rep_vec = rep_pair
            sim = cosine_similarity(list(c.embedding), rep_vec)
            out.append({
                "shard": c,
                "suggestion": "reject",
                "confidence": round(sim, 3),
                "reasons": [f"same lesson as candidate {rep.id} ({sim:.0%}) — "
                            f"one of {cluster_size.get(c.id, 1)} occurrences; "
                            f"promote {rep.id} and merge this into it"],
                "duplicate_of": rep.id,
            })
            continue
        support = cluster_size.get(c.id, 1)
        human_derived = c.origin.startswith("user:") or "grill" in c.origin
        suggestion, confidence, reasons, duplicate_of = _score_shard(
            list(c.embedding), published, rejected, support, human_derived, corroborating,
            distinct_sources=cluster_sources.get(c.id), correction=_is_correction(c),
        )
        # An ingested failure nothing ever fixed, or one that succeeded on an IDENTICAL
        # retry, is evidence — not a lesson. Classification already refuses both; the
        # promotion path refused neither, so "the identical call succeeded on retry" could
        # be published into trusted memory as something learned (GRPH-350).
        #
        # A VETO, never a new accept path — it can only hold something back, so every
        # verdict that does not involve one of these is unchanged. Same shape as the
        # distinct-source rule, and for the same reason.
        if suggestion == "accept" and _unpromotable_state(c):
            suggestion, confidence = "review", min(confidence, 0.45)
            reasons.append(
                f"an {_unpromotable_state(c)} failure — evidence that something is "
                f"repeatedly painful, but it records nothing that was done differently")
        out.append({
            "shard": c,
            "suggestion": suggestion,
            "confidence": confidence,
            "reasons": reasons,
            "duplicate_of": duplicate_of,
        })

    _, _, llm_judge = _triage_prefs(db, project_id)
    published_texts = [s.text for s, _ in published if (s.text or "").strip()][:8]
    use_decider = bool(llm_judge and _resolved_decider(db, project_id) is not None)
    if use_decider:
        # D9: score in confidence order until the wall-clock budget is spent.
        # REVIEW_JUDGE_MAX does not apply on this branch.
        out.sort(key=lambda r: -float(r["confidence"]))
    asked = 0
    unjudged: str | None = None  # resolved once, only if some row needs it
    t0 = time.monotonic()
    for row in out:
        default_cause = "off" if not llm_judge else (
            "unscored_budget" if use_decider else "capped"
        )
        row.update(_empty_review_judge(cause=default_cause))
        row["judge_source"] = ""
        if not llm_judge:
            row["ungraded_reason"] = JUDGE_CAUSES["off"]
            continue
        if row["suggestion"] == "reject":
            # Similarity already vetoed. Spending a judge call cannot un-duplicate.
            row["ungraded_reason"] = "similarity already vetoed — the judge is not asked"
            continue
        if use_decider:
            allow = (time.monotonic() - t0) < DECIDER_QUEUE_BUDGET_S
        else:
            allow = asked < REVIEW_JUDGE_MAX
        if judge:
            verdict, cause = review_judge(db, row["shard"], published_texts=published_texts,
                                          allow_call=allow)
        else:
            verdict, cause = row["shard"].review_judge_verdict or None, "cached"
            if verdict is None:
                unjudged = unjudged or ("not_judged" if use_decider
                                        else _unjudged_cause(db, project_id))
                row.update(_empty_review_judge(cause=unjudged))
                continue
        if cause == "capped":
            if use_decider:
                row.update(_empty_review_judge(cause="unscored_budget"))
            continue
        if cause != "cached":
            # The cap counts MODEL CALLS, not rows. A failed call spent the slot too, and
            # a cached row spent nothing — so a queue whose verdicts are already known
            # keeps judging new candidates instead of re-buying old ones.
            asked += 1
        if verdict is None:
            row.update(_empty_review_judge(cause=cause))
            continue
        row.update({
            "judged": True,
            "grounded": verdict["grounded"],
            "ready": verdict["ready"],
            "conflicts": verdict["conflicts"],
            "judge_reason": verdict["reason"],
            "ungraded_reason": "",
            "judge_source": verdict.get("source") or ("decider" if use_decider else "llm"),
        })
        if verdict["reason"]:
            row["reasons"] = list(row["reasons"]) + [f"review judge: {verdict['reason']}"]
        # Ungrounded work that similarity wanted to accept is the fabrication the
        # human is here to catch. Demote to review; do not auto-reject — that is
        # still the human's call.
        if verdict["grounded"] is False and row["suggestion"] == "accept":
            row["suggestion"] = "review"
            row["confidence"] = min(float(row["confidence"]), 0.45)

    # Ungrounded judged rows first — those are the ones a reviewer must see.
    # Then the original confidence order.
    out.sort(key=lambda r: (
        0 if (r.get("judged") and r.get("grounded") is False) else 1,
        -float(r["confidence"]),
    ))
    return out


WRITE_MODES = ("review", "auto", "trusted")


def _triage_prefs(db: Session, project_id: str | None) -> tuple[str, bool, bool]:
    """(write_mode, auto_reject, llm_judge) for a project (AL-280). Project-less
    ("global") shards, or an unknown project, fall back to the platform defaults:
    review, reject on, judge off — the conservative combination, because a shard
    with no project has no owner to have chosen otherwise."""
    if project_id is None:
        return "review", True, False
    project = db.get(Project, project_id)
    if project is None:
        return "review", True, False
    # GRPH-1603: the resolved rule — the project's column, or the org's value while it is locked.
    from app.services import rule_toggles
    mode = rule_toggles.memory_write_mode(db, project_id)
    return mode, bool(project.memory_auto_reject), bool(project.memory_llm_judge)


# --- LLM judge (AL-227) ---------------------------------------------------------
# When `memory_llm_judge` is on, the project's chat model rates a candidate's quality
# / actionability, enriching the offline similarity signal. Structural vetoes (near-
# duplicate, resembles-rejected) still win — the judge refines the accept/quality view,
# it can't rescue a duplicate. Falls back to similarity when no real model is configured.
_JUDGE_SYSTEM = (
    "You are a strict reviewer of an AI coding agent's memory notes. A GOOD memory is a "
    "durable, specific, actionable fact, decision, or convention that will help a future "
    "agent working on this project. REJECT notes that are vague, transient, obvious, "
    "redundant, or low-signal. Respond with ONLY a compact JSON object and nothing else: "
    '{"keep": <true|false>, "quality": <number 0..1>, "reason": "<one short sentence>"}'
)
_JUDGE_QUESTION = "Rate this candidate memory. Return only the JSON object."
_JSON_OBJ_RE = re.compile(r"\{.*\}", re.DOTALL)

# How many times the judge is asked before its answer is trusted (GRPH-348).
#
# `temperature=0` was assumed to make this unnecessary. It does not: judging one stored
# shard five times through ollama returned `keep=False q=0.1` four times and
# `keep=True q=0.8` once. A single sample from a judge that disagrees with itself is not an
# adjudication, and `agent_publish` promises "the JUDGE decides" — which is only worth
# something if it decides the same thing twice.
#
# Unanimity on `keep`, not a majority: a split means the judge has no answer, and inventing
# one from 2-of-3 would report a coin flip as a verdict. Disagreement returns None, which
# every caller already handles as "degrade to similarity" / "a human decides".
JUDGE_SAMPLES = 3

# The bar a judge's own quality score must clear to publish. Its own constant, because this
# previously borrowed `_SIM_STRONG` (0.88) — a COSINE SIMILARITY threshold. A model's
# self-reported rating and a vector distance are not the same scale and nothing says they
# should share a number; the coincidence rejected two shards the judge had described as
# "Specific actionable instruction to read a file before writing" (0.80) and "Specific
# actionable advice for a common unauthorized error" (0.70).
#
# 0.75 sits above the observed junk (0.0-0.2 for vague error text) and below the observed
# clear positives (0.8-0.9). A number to move on evidence, which is the point of naming it.
_JUDGE_PUBLISH_MIN = 0.75

# D7 — S0 holdout 2026-09-29, graphban-memory-v3 served as `typed-decisions` on
# ms-s1-ubt. Frozen 60 diverse human labels (29 keep / 31 reject). HTTP AUC 0.9733,
# pass_keep and pass_quality. Operating point is the certainty tails, not 0.5 and
# not the script's 2% cut (that cut auto-kept two holdout rejects). Highest reject
# on the set was 0.461; one labelled keep sat at 0.147. Quality is the 90%-precision
# level on human-published. `DECIDER_CHOICE_MIN` is a provisional prior, not a
# measured threshold: review-pass `contradicts` was not in S0, and no
# conflict-labelled holdout exists to run `scripts/decider_calibrate.py
# --review-pass` against. D7 names it as such.
DECIDER_KEEP_MIN = 0.55
DECIDER_REJECT_MAX = 0.15
DECIDER_QUALITY_MIN = 0.6468
DECIDER_CHOICE_MIN = 0.70
DECIDER_QUEUE_BUDGET_S = 2.0
_DECIDER_QUALITY_LEVELS = ("useless", "weak", "fair", "good", "excellent")

# The judge answering that it received NOTHING. Not a quality verdict — a report that the
# prompt was empty — and `_parse_judge` was accepting it as quality 0.0, which reads as
# "worthless" when it means "unread". Three shards were rejected on exactly this.
#
# A heuristic over model prose, and deliberately biased safe: a false positive degrades to
# the similarity signal, which is the behaviour when no model is configured at all.
_NO_INPUT_RE = re.compile(
    r"\bno\s+(?:memory\s+)?(?:note|content|text|input|candidate)\b[^.]*\b"
    r"(?:provided|supplied|given|found|present)\b"
    r"|\b(?:nothing|no\s+data)\s+(?:was\s+)?(?:provided|supplied|given)\b"
    r"|\bempty\s+(?:input|prompt|note|content)\b", re.I)


def _parse_judge(raw: str) -> dict | None:
    """Parse the judge's reply into {keep, quality, reason}, defensively. Returns None
    if no well-formed verdict is present — the caller then falls back to similarity."""
    if not raw:
        return None
    match = _JSON_OBJ_RE.search(raw)
    if match is None:
        return None
    try:
        data = json.loads(match.group(0))
    except (ValueError, TypeError):
        return None
    if not isinstance(data, dict) or "keep" not in data:
        return None
    reason = str(data.get("reason", "")).strip()
    # A judge that says it saw no input has not judged (GRPH-348). Treating that as
    # quality 0.0 makes "I could not read this" indistinguishable from "this is worthless",
    # and only one of those is a reason to reject something.
    if _NO_INPUT_RE.search(reason):
        logger.warning("llm judge: reply claims no input was given (%r); "
                       "treating as no verdict", reason[:120])
        return None
    try:
        quality = float(data.get("quality", 0.0))
    except (ValueError, TypeError):
        quality = 0.0
    return {
        "keep": bool(data["keep"]),
        "quality": max(0.0, min(1.0, quality)),
        "reason": reason,
    }


# Why the judge produced no verdict (GRPH-351). `None` used to have exactly one cause, and
# the message a caller showed said so. GRPH-348 gave it three more and left the message
# alone, so an operator was told "no chat model is configured" about a model that had just
# judged five other shards in the same run.
#
# `split` and `no_input` are properties of the CANDIDATE — this shard is contested, or is
# shaped so the judge cannot read it. `no_provider` and `error` are properties of the
# INSTALLATION. Only the second pair is something an operator can go and fix.
JUDGE_CAUSES = {
    "no_provider": "no independent chat model is configured for this project",
    "split": "the judge did not agree with itself across samples, so this candidate has no "
             "adjudication rather than a negative one",
    "no_input": "the judge replied that it received no content to rate, so its answer is "
                "not a verdict about this candidate",
    "unparseable": "the judge did not answer in the required form",
    "error": "the judge could not be reached",
    "off": "llm judge is off for this project",
    "capped": "not asked this pass — the review judge is capped so a large queue cannot "
              "stall the page",
    "undecided": "the decider's keep probability is inside the abstain band, so this "
                 "candidate has no adjudication rather than a negative one",
    "unscored_budget": "not scored yet — the decider queue budget ran out this pass",
    "not_judged": "not yet judged — the judge is asked by a background pass, never on page "
                  "load; this row fills in once that pass reaches it",
}

# Extra causes the on-demand review endpoint can report (GRPH-650). Not in
# JUDGE_CAUSES: `agent_publish` would then tell an operator "no chat model is
# configured" about a toggle they left off, or about a shard that is already
# published. Those are not verdicts about the note.
ADVISORY_CAUSES = {
    **JUDGE_CAUSES,
    "judge_off": "the LLM judge is off for this project — similarity is the signal you have",
    "not_candidate": "only a candidate can be scored this way; this shard is already "
                     "published or rejected",
}

# Bound the review-queue LLM pass (GRPH-79). Similarity is cheap and always runs;
# the judge is a chat call × JUDGE_SAMPLES. Scoring every candidate on every GET
# would make opening Memory review a bill. Rejects are skipped (the veto already
# decided); the rest are asked in confidence order until this cap.
REVIEW_JUDGE_MAX = 8

_REVIEW_SYSTEM = (
    "You review a candidate memory shard for a human who will publish or reject it. "
    "Similarity already handled duplicates. You judge what similarity cannot: whether "
    "the claim CONTRADICTS the published memory, the linked item, or the code notes "
    "(groundedness), and whether it is specific, durable, and non-trivial enough to "
    "commit (readiness). Respond with ONLY a compact JSON object: "
    '{"grounded": <true|false>, "ready": <true|false>, '
    '"conflicts": ["<short quote or id>"], "reason": "<one short sentence>"}'
)
_REVIEW_QUESTION = "Score this candidate for a human reviewer. Return only the JSON object."


#: Set on a session by `refresh_judgements`: its transaction may be ended before a model
#: is asked. Unset everywhere else — `judge_verdict` also runs inside request writes that
#: own their commit, and those must not be committed halfway by a judge.
_RELEASE_BEFORE_MODEL = "gb_release_before_model_call"


def _release_before_model_call(db: Session) -> None:
    """End the background pass's transaction just before a judge model is asked (GRPH-2797).

    The pass reads its shards and then waits on a model, three samples a shard. Left open,
    its connection sits `idle in transaction` for every one of those calls and pins the
    snapshot the reads took. Call this with every input already in a local: touching a row
    between here and the call would begin a transaction again."""
    if db.info.get(_RELEASE_BEFORE_MODEL):
        db.commit()


def _resolved_decider(db: Session, project_id: str | None):
    """A live Decider adapter, or None. Never raises — a broken pointer degrades."""
    from app.services import platform as platform_svc  # lazy: avoid import cycle

    try:
        resolved = platform_svc.resolve_decider(db, project_id or "core")
    except Exception:  # noqa: BLE001 — never let provider resolution break a write
        logger.exception("decider: provider resolution failed")
        return None
    if resolved is None or getattr(resolved, "decider", None) is None:
        return None
    return resolved


def _decider_keep_questions():
    from app.providers import noul, score
    return [
        noul(
            "keep",
            "The note is a durable, specific, actionable fact, decision or "
            "convention a future agent working on this project can act on.",
            true="a rule, gotcha or decision with enough detail to act on",
            false="vague, transient, obvious, redundant, or a status update",
        ),
        score(
            "quality",
            "How useful this note is to a future agent on this project.",
            list(_DECIDER_QUALITY_LEVELS),
        ),
    ]


def _decider_keep_state(text: str) -> dict:
    """The measured S0 request shape. Bare shard text would un-calibrate D7."""
    return {"instructions": _JUDGE_SYSTEM, "note": text, "question": _JUDGE_QUESTION}


def _decider_judge(db: Session, resolved, shard: MemoryShard) -> tuple[dict | None, str]:
    """Keep/quality via D6's questions and D7's abstain band (PRD-45 S3).

    An abstention comes back as `(record, "undecided")` where `record` is NOT a verdict —
    it carries `undecided: True` and the keep probability so `judge_verdict` can store it
    (GRPH-2009). Every other non-`ok` cause returns `None`."""
    from app.providers import llm_meter
    from app.services import platform as platform_svc

    text = " ".join((shard.text or "").split())
    try:
        with llm_meter.llm_context(feature="memory.decide", project_id=shard.project_id or ""):
            _release_before_model_call(db)
            decision = resolved.decider.decide(
                state=_decider_keep_state(text),
                questions=_decider_keep_questions(),
            )
    except Exception as exc:  # noqa: BLE001 — a model outage must not fail the memory write
        logger.exception("decider judge: decide call failed")
        # The row said `valid` because the probe only asks about health. Record that it was
        # actually asked and did not answer, or nothing downstream can tell this decider
        # from a working one (GRPH-995).
        platform_svc.note_decide_failure(
            db, resolved.credential_id, f"{type(exc).__name__}: {exc}")
        return None, "error"
    # A later answer must undo the runtime mark, or one timeout is a permanent banner
    # on the deployment default (S2 still calls it). A project pointer is recovered
    # by the retry sweep, not this path (usable() is False so we never get here).
    platform_svc.note_decide_success(db, resolved.credential_id)
    keep_ans = (decision.answers or {}).get("keep")
    if keep_ans is None:
        return None, "unparseable"
    try:
        keep_p = float(keep_ans.value)
    except (TypeError, ValueError):
        return None, "unparseable"
    # D7: quality is read only when keep is decided. An abstaining keep ignores
    # quality entirely — a missing score must not turn "undecided" into "unparseable".
    if DECIDER_REJECT_MAX < keep_p < DECIDER_KEEP_MIN:
        return {
            "undecided": True,
            "keep_prob": round(keep_p, 4),
            "reason": f"decider: keep {keep_p:.2f} is inside the abstain band",
            "source": "decider",
            "head": decision.model or resolved.model,
        }, "undecided"
    q_ans = (decision.answers or {}).get("quality")
    if q_ans is None:
        return None, "unparseable"
    try:
        q_raw = float(q_ans.value)
    except (TypeError, ValueError):
        return None, "unparseable"
    top = len(_DECIDER_QUALITY_LEVELS) - 1
    quality = min(max(q_raw / top, 0.0), 1.0)
    head = decision.model or resolved.model
    keep = keep_p >= DECIDER_KEEP_MIN
    reason = f"decider: keep {keep_p:.2f} · quality {q_raw:.1f}/{top}"
    return {
        "keep": keep,
        "quality": round(quality, 4),
        "reason": reason,
        "source": "decider",
        "head": head,
        "keep_prob": round(keep_p, 4),
    }, "ok"


def _decider_review_questions(published: list[tuple[str, str]]):
    from app.providers import choice, noul
    opts: dict[str, str] = {"none": "does not contradict any published note"}
    for sid, _text in published:
        opts[sid] = f"published shard {sid}"
    return [
        noul(
            "grounded",
            "The candidate is consistent with the numbered published memory; "
            "it does not contradict any of it.",
            true="consistent with the published notes",
            false="contradicts a published note",
        ),
        noul(
            "ready",
            "Specific, durable and non-trivial enough to publish as-is.",
            true="specific, durable and non-trivial enough to publish as-is",
            false="vague, transient, or not ready to publish",
        ),
        choice(
            "contradicts",
            "Which published note, if any, the candidate contradicts.",
            opts,
        ),
    ]


def _decider_review_state(shard: MemoryShard, published: list[tuple[str, str]]) -> str:
    parts = [f"CANDIDATE:\n{(shard.text or '').strip() or '(empty)'}"]
    if published:
        numbered = "\n".join(
            f"{i}. [{sid}] {text}" for i, (sid, text) in enumerate(published, 1)
        )
        parts.append("PUBLISHED MEMORY (trusted):\n" + numbered)
    else:
        parts.append("PUBLISHED MEMORY: none — there is no trusted memory to contradict.")
    return "\n\n".join(parts)


def _decider_review_judge(
    db: Session, resolved, shard: MemoryShard, *, allow_call: bool,
) -> tuple[dict | None, str]:
    """Grounded / ready / contradicts on the decider (PRD-45 D6 review pass)."""
    from app.providers import llm_meter
    from app.services import platform as platform_svc

    pubs = [
        (s.id, s.text) for s in list_shards(db, project_id=shard.project_id, status="published")
        if (s.text or "").strip()
    ][:5]
    context = _decider_review_state(shard, pubs)
    key = hashlib.sha256(
        "\x00".join(["decider", str(resolved.model or ""), context]).encode("utf-8")
    ).hexdigest()
    if shard.review_judge_key == key and shard.review_judge_verdict:
        return dict(shard.review_judge_verdict), "cached"
    if not allow_call:
        return None, "capped"
    try:
        with llm_meter.llm_context(feature="memory.decide", project_id=shard.project_id or ""):
            _release_before_model_call(db)
            decision = resolved.decider.decide(
                state=context,
                questions=_decider_review_questions(pubs),
            )
    except Exception as exc:  # noqa: BLE001
        logger.exception("decider review: decide call failed")
        # Same recording as the keep/quality path: this is the call the Memory review page
        # depends on, so a failure here that only shows as one ungraded row leaves the page
        # looking like a queue nobody has asked about yet (GRPH-995).
        platform_svc.note_decide_failure(
            db, resolved.credential_id, f"{type(exc).__name__}: {exc}")
        return None, "error"
    platform_svc.note_decide_success(db, resolved.credential_id)
    g_ans = (decision.answers or {}).get("grounded")
    r_ans = (decision.answers or {}).get("ready")
    if g_ans is None or r_ans is None:
        return None, "unparseable"
    try:
        grounded_p = float(g_ans.value)
        ready_p = float(r_ans.value)
    except (TypeError, ValueError):
        return None, "unparseable"
    conflicts: list[str] = []
    contra = (decision.answers or {}).get("contradicts")
    if contra is not None:
        choice_val = str(contra.value or "")
        conf = contra.confidence
        if choice_val and choice_val != "none":
            if conf is None or conf >= DECIDER_CHOICE_MIN:
                conflicts = [choice_val]
    reason = f"decider: grounded {grounded_p:.2f} · ready {ready_p:.2f}"
    if conflicts:
        reason += f" · contradicts {conflicts[0]}"
    verdict = {
        "grounded": grounded_p >= 0.5,
        "ready": ready_p >= 0.5,
        "conflicts": conflicts,
        "reason": reason,
        "source": "decider",
        "head": decision.model or resolved.model,
        "samples": 1,
    }
    shard.review_judge_key = key
    shard.review_judge_verdict = verdict
    db.commit()
    return dict(verdict), "ok"


def judge_verdict(db: Session, shard: MemoryShard) -> tuple[dict | None, str]:
    """`(verdict, cause)` — the judge's answer and, when there is none, WHY (GRPH-351).

    `_llm_judge` keeps returning a bare `dict | None` for callers that only act on a
    verdict; anything that reports a failure to a human should come through here, because
    "the model is missing" and "the model cannot decide about this shard" send a reader to
    completely different places.

    D5: a resolved decider is the memory judge; otherwise the chat judge; otherwise
    similarity. One judge per verdict, named on the shard.
    """
    from app.services import platform as platform_svc  # lazy: avoid import cycle

    decider_res = _resolved_decider(db, shard.project_id)
    if decider_res is not None:
        verdict, cause = _decider_judge(db, decider_res, shard)
        if verdict is not None:
            # An abstention is stored too, keyed like a verdict (GRPH-2009): the decider is
            # deterministic for identical input, so re-asking about the same text with the
            # same head cannot change the answer — it only spends the refresh budget on the
            # same rows every pass and starves the rows behind them.
            _store_keep_verdict(shard, _keep_identity(decider_res=decider_res), verdict)
        if cause == "undecided":
            return None, cause
        return verdict, cause

    try:
        _resolved = platform_svc.resolve_role(db, shard.project_id or "core", "memory.judge")
        provider, model = _resolved.provider_id, _resolved.chat
    except Exception:  # noqa: BLE001 — never let provider resolution break a write
        logger.exception("llm judge: provider resolution failed")
        return None, "error"
    if provider == "stub":
        return None, "no_provider"

    text = " ".join((shard.text or "").split())
    verdicts: list[dict] = []
    from app.providers import llm_meter
    with llm_meter.llm_context(feature="memory.judge", project_id=shard.project_id or ""):
        for _ in range(JUDGE_SAMPLES):
            _release_before_model_call(db)
            try:
                raw = model.chat(system=_JUDGE_SYSTEM, context=text,
                                 question=_JUDGE_QUESTION, temperature=0)
            except Exception:  # noqa: BLE001 — a model outage must not fail the memory write
                logger.exception("llm judge: chat call failed")
                return None, "error"
            verdict = _parse_judge(raw)
            if verdict is None:
                # Two different failures, and collapsing them would be the very conflation this
                # function exists to undo: the judge SAYING it saw nothing is a fact about this
                # candidate, while an unparseable reply is a fact about the model.
                return None, ("no_input" if _NO_INPUT_RE.search(raw or "") else "unparseable")
            if verdicts and verdict["keep"] != verdicts[0]["keep"]:
                logger.info("llm judge: split verdict on shard %s after %d samples; "
                            "no adjudication", shard.id, len(verdicts) + 1)
                return None, "split"
            verdicts.append(verdict)

    # Agreed. Average the quality so one outlier rating cannot carry a publish on its own,
    # and keep the first reason — they concur on the verdict, so any of them explains it.
    agreed = {
        "keep": verdicts[0]["keep"],
        "quality": round(sum(v["quality"] for v in verdicts) / len(verdicts), 3),
        "reason": verdicts[0]["reason"],
    }
    _store_keep_verdict(shard, _keep_identity(provider=provider, model=model), agreed)
    return agreed, "ok"


# --- Stored keep/quality verdicts (GRPH-1242) ------------------------------------------
# The stale queue used to call `judge_verdict` for up to STALE_JUDGE_MAX rows on EVERY GET —
# eight sequential decider calls, ~4s a page view. A verdict is now stored where it is
# reached, the GET reads only what is stored, and `refresh_judgements` (a background pass)
# asks the judge about rows whose stored verdict is missing or was reached by a different
# judge or about different text.
_KEEP_STORE_FIELDS = ("key", "text_sha")


def _text_sha(text: str | None) -> str:
    return hashlib.sha256(" ".join((text or "").split()).encode("utf-8")).hexdigest()


def _keep_identity(*, decider_res=None, provider: str = "", model=None) -> str:
    """Which judge reached a keep verdict. The chat judge's sample count rides along for
    the reason `_judge_cache_key` gives: unanimity across three is part of the verdict."""
    if decider_res is not None:
        return "\x00".join(["decider", str(decider_res.model or "")])
    return "\x00".join([provider, str(getattr(model, "model", "")), str(JUDGE_SAMPLES)])


def _keep_key(identity: str, text: str | None) -> str:
    return hashlib.sha256("\x00".join([identity, _text_sha(text)]).encode("utf-8")).hexdigest()


def _keep_judge_identity(db: Session, project_id: str | None) -> str | None:
    """The identity `judge_verdict` would stamp, resolved without asking a model. None when
    no judge could answer — a stored verdict then cannot be confirmed current."""
    from app.services import platform as platform_svc

    decider_res = _resolved_decider(db, project_id)
    if decider_res is not None:
        return _keep_identity(decider_res=decider_res)
    try:
        resolved = platform_svc.resolve_role(db, project_id or "core", "memory.judge")
    except Exception:  # noqa: BLE001 — unresolvable is "cannot confirm", not a crash
        logger.exception("llm judge: provider resolution failed")
        return None
    if resolved.provider_id == "stub":
        return None
    return _keep_identity(provider=resolved.provider_id, model=resolved.chat)


def _unjudged_cause(db: Session, project_id: str | None) -> str:
    """Why a row with nothing stored has no verdict, found without asking a model.
    `not_judged` only when a judge resolves — telling a project with no model that the
    background pass will get to it would be a promise nothing keeps."""
    if _resolved_decider(db, project_id) is not None:
        return "not_judged"
    return "not_judged" if _keep_judge_identity(db, project_id) is not None else "no_provider"


def _store_keep_verdict(shard: MemoryShard, identity: str, verdict: dict) -> None:
    # Not committed here: `judge_verdict` runs inside write paths that own their commit.
    shard.keep_judge_verdict = {
        **verdict, "key": _keep_key(identity, shard.text), "text_sha": _text_sha(shard.text),
    }


def stored_keep_verdict(shard: MemoryShard) -> dict | None:
    """The stored keep/quality verdict, or None. A verdict about text the shard no longer
    says is not a verdict about this shard, so it reads as not yet judged. A stored
    abstention is not a verdict either — it is never keep and never reject (GRPH-2009)."""
    stored = shard.keep_judge_verdict
    if not stored or stored.get("text_sha") != _text_sha(shard.text):
        return None
    if stored.get("undecided"):
        return None
    return {k: v for k, v in stored.items() if k not in _KEEP_STORE_FIELDS}


def stored_keep_abstained(shard: MemoryShard) -> bool:
    """True when the stored answer about this shard's CURRENT text is a decider abstention."""
    stored = shard.keep_judge_verdict
    return bool(stored and stored.get("undecided")
                and stored.get("text_sha") == _text_sha(shard.text))


def _keep_judge(
    db: Session, shard: MemoryShard, *, allow_call: bool,
) -> tuple[dict | None, str, bool]:
    """`(verdict, cause, asked)` — `judge_verdict`, unless the stored answer was reached by
    this judge about this text: a verdict reads `cached`, an abstention `undecided`, and
    neither asks a model (GRPH-2009). `allow_call=False` reports `capped` instead of asking.
    `asked` is whether a model call was spent."""
    identity = _keep_judge_identity(db, shard.project_id)
    stored = shard.keep_judge_verdict
    if identity is not None and stored and stored.get("key") == _keep_key(identity, shard.text):
        if stored.get("undecided"):
            return None, "undecided", False
        return stored_keep_verdict(shard), "cached", False
    if not allow_call:
        return None, "capped", False
    verdict, cause = judge_verdict(db, shard)
    return verdict, cause, True


def _parse_review_judge(raw: str) -> dict | None:
    if not raw:
        return None
    match = _JSON_OBJ_RE.search(raw)
    if match is None:
        return None
    try:
        data = json.loads(match.group(0))
    except (ValueError, TypeError):
        return None
    if not isinstance(data, dict) or "grounded" not in data or "ready" not in data:
        return None
    if _NO_INPUT_RE.search(str(data.get("reason") or "")):
        return None
    conflicts = data.get("conflicts") or []
    if not isinstance(conflicts, list):
        conflicts = []
    return {
        "grounded": bool(data["grounded"]),
        "ready": bool(data["ready"]),
        "conflicts": [str(c).strip() for c in conflicts if str(c).strip()][:5],
        "reason": str(data.get("reason") or "").strip(),
    }


def _review_context(db: Session, shard: MemoryShard, published_texts: list[str]) -> str:
    """What the review judge is shown. Absence is named: empty published / no item /
    no code match are sentences, not omitted fields."""
    parts = [f"CANDIDATE:\n{(shard.text or '').strip() or '(empty)'}"]
    if published_texts:
        parts.append("PUBLISHED MEMORY (trusted):\n" + "\n".join(
            f"- {t}" for t in published_texts[:5]))
    else:
        parts.append("PUBLISHED MEMORY: none — there is no trusted memory to contradict.")
    if shard.item_id:
        item = db.get(Item, shard.item_id)
        if item is None:
            parts.append(f"LINKED ITEM {shard.item_id}: missing — the pointer does not resolve.")
        else:
            parts.append(
                f"LINKED ITEM {item.id} {item.title} ({item.status}):\n"
                f"{(item.description or '(no description)')[:1200]}"
            )
    else:
        parts.append("LINKED ITEM: none.")
    pid = shard.project_id or ""
    if pid:
        try:
            from app.services import code_graph as code_svc
            hits = code_svc.search_code(db, shard.text or "", project_id=pid, top_k=3)
        except Exception:  # noqa: BLE001 — a graph miss is unmeasured, not a crash
            logger.exception("review judge: code search failed")
            hits = []
        if hits:
            parts.append("CODE NOTES:\n" + "\n".join(
                f"- [{n.kind}] {n.path} — {n.summary}" for n, _sc in hits))
        else:
            parts.append("CODE NOTES: no described nodes matched — the graph was asked.")
    else:
        parts.append("CODE NOTES: no project, so the code graph was not asked.")
    return "\n\n".join(parts)


def _judge_cache_key(context: str, provider: str, model) -> str:
    """What makes two askings the same asking.

    The CONTEXT string is the whole question — candidate text, the published memory it is
    checked against, the linked item, the code match — so hashing it means the cache
    invalidates on anything the judge can actually see, and on nothing it cannot. The
    sample count rides along because unanimity across three is part of what the verdict
    means; drop to one sample and the same words are a weaker claim.
    """
    parts = [context, provider, str(getattr(model, "model", "")), str(JUDGE_SAMPLES)]
    return hashlib.sha256("\x00".join(parts).encode("utf-8")).hexdigest()


def review_judge(db: Session, shard: MemoryShard, *,
                 published_texts: list[str] | None = None,
                 allow_call: bool = True) -> tuple[dict | None, str]:
    """Groundedness + readiness for the human review queue (GRPH-79).

    Separate from `judge_verdict`, which rates keep/quality for auto-triage and
    cannot tell consistent-from-contradictory (GRPH-358). Stub / split / unusable
    is ungraded, never a fabricated 0.

    A verdict already reached for this exact question is REUSED, and the cause is
    `cached`. Before that, every load of the review queue re-asked the model about every
    candidate — up to 24 calls a page on a host that serves one at a time. It also made
    the queue's own answer unstable: three fresh samples can split where the last three
    agreed, so refreshing the page could change a candidate's suggestion without anything
    about the candidate changing.

    `allow_call=False` means the caller's budget is spent: report `capped` rather than
    ask. A cache HIT still returns, because it costs nothing — which is the point, and
    why a cap counted in model calls lets more candidates get judged over time.
    """
    from app.services import platform as platform_svc

    decider_res = _resolved_decider(db, shard.project_id)
    if decider_res is not None:
        return _decider_review_judge(db, decider_res, shard, allow_call=allow_call)

    try:
        resolved = platform_svc.resolve_role(db, shard.project_id or "core", "memory.judge")
        provider, model = resolved.provider_id, resolved.chat
    except Exception:  # noqa: BLE001
        logger.exception("review judge: provider resolution failed")
        return None, "error"
    if provider == "stub":
        return None, "no_provider"

    context = _review_context(db, shard, published_texts or [])
    key = _judge_cache_key(context, provider, model)
    if shard.review_judge_key == key and shard.review_judge_verdict:
        return dict(shard.review_judge_verdict), "cached"
    if not allow_call:
        return None, "capped"

    verdicts: list[dict] = []
    from app.providers import llm_meter
    with llm_meter.llm_context(feature="memory.review_judge", project_id=shard.project_id or ""):
        for _ in range(JUDGE_SAMPLES):
            _release_before_model_call(db)
            try:
                raw = model.chat(system=_REVIEW_SYSTEM, context=context,
                                 question=_REVIEW_QUESTION, temperature=0)
            except Exception:  # noqa: BLE001
                logger.exception("review judge: chat call failed")
                return None, "error"
            parsed = _parse_review_judge(raw)
            if parsed is None:
                return None, ("no_input" if _NO_INPUT_RE.search(raw or "") else "unparseable")
            if verdicts and (parsed["grounded"] != verdicts[0]["grounded"]
                             or parsed["ready"] != verdicts[0]["ready"]):
                return None, "split"
            verdicts.append(parsed)
    first = verdicts[0]
    verdict = {
        "grounded": first["grounded"],
        "ready": first["ready"],
        "conflicts": first["conflicts"],
        "reason": first["reason"],
        "samples": len(verdicts),
    }
    # Stored only here, on the success path. Every `return None` above is a failure of the
    # moment — unreachable, split, unparseable — and writing those would make a transient
    # outage a permanent fact about the candidate.
    shard.review_judge_key = key
    shard.review_judge_verdict = verdict
    db.commit()
    return dict(verdict), "ok"


def _empty_review_judge(*, cause: str) -> dict:
    return {
        "judged": False,
        "grounded": None,
        "ready": None,
        "conflicts": [],
        "judge_reason": "",
        "ungraded_reason": JUDGE_CAUSES.get(cause, cause),
        "judge_source": "",
    }


def _llm_judge(db: Session, shard: MemoryShard) -> dict | None:
    """The judge's verdict, or None however it failed (AL-227 / GRPH-348).

    A thin view over `judge_verdict` for callers that only act on a verdict and never
    report why there wasn't one. Anything that shows a human a reason must call
    `judge_verdict` instead — see JUDGE_CAUSES for why the distinction matters.
    """
    return judge_verdict(db, shard)[0]


def advisory_judge(db: Session, shard: MemoryShard) -> tuple[dict | None, str]:
    """On-demand judge for the human review queue (GRPH-650). Never mutates status.

    Returns `(verdict, cause)` like `judge_verdict`. `ok` means a verdict is present.
    Distinguishes `judge_off` from `no_provider` so a missing score cannot read as
    "the model said this is fine" or "no model is configured" when the operator
    simply left the toggle off.
    """
    if shard.status != "candidate":
        return None, "not_candidate"
    _mode, _reject, llm_judge = _triage_prefs(db, shard.project_id)
    if not llm_judge:
        return None, "judge_off"
    return judge_verdict(db, shard)


def advisory_judge_view(db: Session, shard: MemoryShard) -> dict:
    """Wire shape for POST /memory/shards/{id}/judge. `verdict` XOR `cause` —
    a missing quality number is not 0."""
    verdict, cause = advisory_judge(db, shard)
    if verdict is not None:
        return {
            "shard_id": shard.id,
            "verdict": verdict,
            "cause": None,
            "cause_detail": "",
        }
    return {
        "shard_id": shard.id,
        "verdict": None,
        "cause": cause,
        "cause_detail": ADVISORY_CAUSES.get(cause, cause),
    }


def judge_status(db: Session, project_id: str | None) -> dict:
    """Which judge will answer this project's next candidate, and can it (GRPH-995).

    The review queue could not answer that. Its rows look the same whether the decider
    graded them, could not be reached, or was never configured, and the page's only
    project-level fact was the `memory_llm_judge` toggle — which says what was ASKED for,
    not what happened. So a deployment whose decider row was `valid` (the probe only asks
    about health) and whose `decide()` failed on every call rendered as a queue with
    nothing wrong with it, and the operator's only clue was one ungraded row.

    `judge` is a positive answer for that reason, not an absence: `similarity` means
    nothing else will grade this project's memory, and `falling_back` says whether that was
    the operator's choice. A judge that is OFF is not falling back — `judge_on: false`
    reports it, and the two have completely different remedies.
    """
    _mode, _reject, judge_on = _triage_prefs(db, project_id)
    out = {
        "judge_on": judge_on,
        "judge": "off",
        "decider_configured": False,
        "credential_label": "",
        "falling_back": False,
        "reason": JUDGE_CAUSES["off"] if not judge_on else "",
    }
    if not judge_on:
        return out

    from app.services import platform as platform_svc  # lazy: avoid import cycle

    health = platform_svc.decider_health(db, project_id or "core")
    out["decider_configured"] = health["configured"]
    out["credential_label"] = health["label"]
    if health["configured"]:
        if health["usable"]:
            out["judge"] = "decider"
            return out
        # `resolve_decider` still hands back an unreachable DEFAULT — the S2 asymmetry — so
        # a resolution that succeeded is not evidence adjudication is happening.
        out["judge"] = "similarity"
        out["falling_back"] = True
        out["reason"] = (
            f"the decider ({health['label']}) could not be reached"
            + (f": {health['last_error']}" if health["last_error"] else "")
        )
        return out

    try:
        provider = platform_svc.resolve_role(db, project_id or "core", "memory.judge").provider_id
    except Exception:  # noqa: BLE001 — a broken pointer degrades, and says so
        logger.exception("judge status: provider resolution failed")
        provider = "stub"
    if provider == "stub":
        out["judge"] = "similarity"
        out["falling_back"] = True
        out["reason"] = JUDGE_CAUSES["no_provider"]
    else:
        out["judge"] = "chat"
    return out


# Origins whose shards may be auto-REJECTED but never auto-PUBLISHED (GRPH-358).
#
# `agent:auto-extract` is a distillation of an item's own text, produced when the item
# closes. An item's DESCRIPTION is written before the work — it holds the proposal, the
# options weighed, and framing the build then revised — so an extracted lesson can state,
# fluently and specifically, something the shipped code contradicts. That is not
# hypothetical: closing GRPH-354 published *"discovered artifacts inherit the existing
# MEASURABLE_TIERS logic"* on the same day the opposite shipped and was pinned by a test.
#
# The reason this is a hard veto rather than a higher threshold: **no signal the scorer
# reads can detect this class.** The shard is fluent, specific, novel, and perfectly
# consistent with the item it came from — similarity says "not a duplicate", recurrence says
# nothing either way, and an LLM judge asked "is this a good lesson?" says yes, because it
# reads like one. Every input agrees while the claim is false. Raising `_AUTO_ACCEPT_MIN`
# would not have caught it at any value.
#
# Shaped as a VETO deliberately, the same as the distinct-source signal above: it can only
# withhold an accept, never create one, so every other verdict is provably unchanged.
# Auto-REJECT still applies — near-duplicate cleanup is safe here and keeps the queue
# readable, and holding back a publish is not a reason to also stop discarding restatements.
_UNPUBLISHABLE_ORIGINS = ("agent:auto-extract", "agent:eval-sample")


def may_auto_publish(shard: MemoryShard) -> bool:
    """Whether anything may publish this shard without a human (GRPH-358).

    Covers `trusted` mode too, and that is the deliberate part. `trusted` (AL-280) exists so
    an agent can read back what it just wrote inside the same task — an extracted lesson has
    no such consumer, nobody is waiting on it, and it is the one write on that path whose
    source text is known to go stale. Eval samples (GRPH-644) are the same shape: a human
    has to label them or they stay ungraded, never a pass.
    """
    return not (shard.origin or "").startswith(_UNPUBLISHABLE_ORIGINS)


def needs_human_review(db: Session, shard: MemoryShard) -> bool:
    """Whether this shard's class is one the project reserves for a human (GRPH-1214).

    Read at decision time from the shard's current class, so reclassifying cannot launder a
    principle past the gate. Project-less shards have no owner to have chosen; they take the
    platform default (principles).
    """
    if not shard.shard_class:
        return False
    project = db.get(Project, shard.project_id) if shard.project_id else None
    classes = project.memory_human_review_classes if project is not None else ["principle"]
    return shard.shard_class in (classes or [])


def triage_candidate(db: Session, shard: MemoryShard) -> MemoryShard:
    """Synchronously score a freshly-written candidate and act on it if the project
    opts in (AL-227): auto-reject near-dups / resembles-rejected, or auto-publish a
    high-confidence corroborated lesson (>= `_AUTO_ACCEPT_MIN`). Records the score on
    the shard plus a system audit event, so every auto-action shows in the "recent
    auto-actions" lane and can be undone.

    When `memory_llm_judge` is on and a real chat model is configured, the model's
    quality assessment refines the accept-side decision (and can auto-reject a
    low-quality note) — but never overrides a structural veto. It degrades to the
    similarity signal when only the offline stub is available.

    Under `trusted` (AL-280) a novel shard publishes on write, so an agent can read
    back what it just wrote. The structural vetoes still run first: `auto_reject`
    is orthogonal to the mode, and trusted-without-dedup would fill the store with
    restatements of one fact.

    **Deliberately does NOT collapse clusters the way `score_candidates` does (GRPH-346).**
    On the write path duplicates are the point: `support` counts sibling candidates, so a
    lesson only becomes evidence by recurring, and rejecting the second occurrence on
    arrival would mean no cluster ever reached two and nothing ever promoted on recurrence
    at all. Collapsing belongs at PROMOTION, where the question is "how many shards should
    this publish", not at arrival, where it is "has this happened before".

    It self-limits without needing the rule: once one member of a cluster publishes, the
    next arrival is a near-duplicate of a PUBLISHED shard and the existing dedup veto
    catches it.

    A no-op returning the shard unchanged when it isn't a candidate, has no embedding,
    or nothing is switched on — so the AL-49 human boundary holds by default for
    anything novel."""
    if shard.status != "candidate" or shard.embedding is None:
        return shard
    mode, auto_reject, llm_judge = _triage_prefs(db, shard.project_id)
    if mode == "review" and not auto_reject:
        return shard  # nothing may act; skip the scoring work entirely

    published = VecPool((s, list(s.embedding)) for s in list_shards(db, project_id=shard.project_id, status="published") if s.embedding is not None)
    rejected = VecPool((s, list(s.embedding)) for s in list_shards(db, project_id=shard.project_id, status="rejected") if s.embedding is not None)
    # Recurrence: the size of the candidate cluster this shard belongs to (AL-50).
    support, distinct_sources = 1, None
    for group in cluster_candidates(db, project_id=shard.project_id):
        if any(s.id == shard.id for s in group):
            support = len(group)
            distinct_sources = _distinct_origins(group)
            break
    human_derived = shard.origin.startswith("user:") or "grill" in shard.origin
    suggestion, confidence, reasons, duplicate_of = _score_shard(
        list(shard.embedding), published, rejected, support, human_derived,
        _corroboration_pool(db, shard.project_id),
        distinct_sources=distinct_sources, correction=_is_correction(shard),
    )
    source = "similarity"
    head = ""

    # LLM / decider enrichment: refine the accept/quality view unless similarity
    # already vetoed it as a structural duplicate / rejected-alike (those stay hard
    # rejects). D8: vetoes win over every accept path.
    if llm_judge and suggestion != "reject":
        verdict = _llm_judge(db, shard)
        if verdict is not None:
            source = verdict.get("source") or "llm"
            head = str(verdict.get("head") or "") if source == "decider" else ""
            reason = verdict["reason"]
            quality_bar = (DECIDER_QUALITY_MIN if source == "decider"
                           else _JUDGE_PUBLISH_MIN)
            if verdict["keep"]:
                suggestion = ("accept" if verdict["quality"] >= quality_bar
                              else "review")
                confidence = (verdict.get("keep_prob", verdict["quality"])
                              if source == "decider" else verdict["quality"])
                label = "decider" if source == "decider" else "LLM judge"
                reasons = [f"{label}: {reason}"] if reason else [f"{label} rated it publish-worthy"]
            else:
                suggestion = "reject"
                confidence = (round(1.0 - float(verdict.get("keep_prob", verdict["quality"])), 3)
                              if source == "decider"
                              else round(1.0 - verdict["quality"], 3))
                label = "decider" if source == "decider" else "LLM judge"
                reasons = [f"{label}: {reason}"] if reason else [f"{label} rated it low-quality"]

    # Vetoes win over every accept path, in every mode.
    if suggestion == "reject" and auto_reject:
        action, new_status = "auto_reject_shard", "rejected"
    elif not may_auto_publish(shard):
        return shard  # GRPH-358 — see below; reject above still applies
    elif needs_human_review(db, shard):
        return shard  # GRPH-1214 — a class the project reserves for a human
    elif mode == "trusted":
        # Provenance, not a score: `trusted` marks the shard as published without
        # anyone — human or judge — having assessed it, so a human arriving later
        # can find exactly this set (and AL-282 can exclude it from corroboration).
        action, new_status, source = "trusted_publish_shard", "published", "trusted"
    elif mode == "auto" and suggestion == "accept" and confidence >= _AUTO_ACCEPT_MIN:
        action, new_status = "auto_publish_shard", "published"
    else:
        return shard  # left as a candidate for human review

    shard.status = new_status
    shard.scoring_source = source
    shard.auto_confidence = confidence
    if new_status == "published":
        snapshot_cited_code(db, shard)
    db.commit()
    db.refresh(shard)
    events_svc.record(
        db, actor_type="system", actor_label="memory-auto-triage", surface="system",
        action=action, target_type="shard", target_id=shard.id, project_id=shard.project_id,
        meta={"confidence": confidence, "source": source, "reasons": reasons,
              "duplicate_of": duplicate_of, **({"head": head} if head else {})},
    )
    return shard


def auto_triaged_shards(
    db: Session, *, project_id: str | None = None, limit: int = 20
) -> list[MemoryShard]:
    """The "recent auto-actions" lane (AL-227): shards the scorer published or rejected
    without a human, newest first. `scoring_source != ""` marks an auto-action."""
    stmt = select(MemoryShard).where(MemoryShard.scoring_source != "")
    if project_id:
        stmt = stmt.where(MemoryShard.project_id == project_id)
    stmt = stmt.order_by(MemoryShard.created_at.desc()).limit(limit)
    return list(db.scalars(stmt).all())


def undo_triage(db: Session, shard_id: str) -> MemoryShard | None:
    """Undo an auto-action (AL-227): return the shard to the `candidate` queue for
    human review and clear the auto-triage markers so it leaves the auto-actions lane."""
    shard = db.get(MemoryShard, shard_id)
    if shard is None:
        return None
    shard.status = "candidate"
    shard.scoring_source = ""
    shard.auto_confidence = None
    db.commit()
    db.refresh(shard)
    return shard


# --- Agent adjudication of the memory quality gate (AL-282 / PRD-14 D2) --------------
# The product could already let an agent approve its own PRD (`update_prd` takes a
# status) while refusing to let it publish its own memory note. PRD-14 resolves that by
# deciding WHO may operate each gate rather than which features exist.
#
# The asymmetry below is the whole design:
#
#   REJECT is not an escalation. An agent discarding its own candidate removes nothing
#   from the trusted pool, so it may do that directly.
#
#   PUBLISH is an escalation, so an agent never performs it — it SUBMITS the shard and
#   an independent judge decides. `agent_publish` therefore returns the verdict, not an
#   acknowledgement, and a rejected submission is a normal outcome rather than an error.
#
# That is what makes "an agent may hold a quality gate" different from "an agent may
# approve its own work". Without a real chat model the judge cannot run and the shard
# stays a candidate — it degrades to the human boundary, never past it.

class AdjudicationUnavailable(Exception):
    """No independent judge is configured, so nothing can be adjudicated. Raised rather
    than falling back to publishing: silently self-approving is the failure this whole
    path exists to prevent."""


def agent_adjudication_enabled(db: Session, project_id: str | None) -> bool:
    if project_id is None:
        return False  # a project-less shard has no owner to have opted in
    project = db.get(Project, project_id)
    return bool(project and project.agent_adjudication)


#: GRPH-1497: the project's memory write mode as a rule. Changing it is recorded in the rule's
#: history (a `set_rule_toggle` event on this id), the same record a library toggle leaves.
WRITE_MODE_RULE = "memory.write_mode"
WRITE_MODE_MEANING = {
    "review": "Every candidate waits for a person or an independent judge.",
    "auto": "A candidate the judge scores high enough is published; the rest wait.",
    "trusted": "Candidates are published with no judge and no person assessing them.",
}


def set_write_mode(db: Session, project: Project, mode: str, *, actor: object,
                   reason: str | None, require_reason: bool = True, commit: bool = True) -> bool:
    """Set `Project.memory_write_mode` and record who, when, old and new, and why.

    A person only (`rules.person_adopts`). The Rules page requires the reason; the settings
    update passes `require_reason=False` and records whatever it was given, so the history is
    never missing a change. Returns whether the mode changed.

    GRPH-1603: when the loaded pack carries `memory.write_mode` as a library rule, this column
    is that rule's project layer, so an org lock refuses a change here as it does on the rules
    view (`rules.org_lock_holds`). `commit=False` is the rules view's staged write: the column
    is set in the session and the caller commits and records the change in the rule history."""
    from app.services import rule_toggles
    user = rule_toggles._require_person(db, actor)
    if mode not in WRITE_MODES:
        raise Validation(f"memory write mode must be one of: {', '.join(WRITE_MODES)}")
    why = rule_toggles._reason(reason) if require_reason else (reason or "").strip()
    old = project.memory_write_mode
    if old == mode:
        return False
    rule_toggles.refuse_if_locked(db, WRITE_MODE_RULE, project.id)
    project.memory_write_mode = mode
    if not commit:
        return True
    db.commit()
    events_svc.record_user(
        db, user, action="set_rule_toggle", target_type="rule", target_id=WRITE_MODE_RULE,
        project_id=project.id,
        meta={"scope": "project", "reason": why, "old": {"value": old}, "new": {"value": mode}})
    return True


#: The rule an `agent_reject_shard` event names (GRPH-1158): an agent holds only the "no" side
#: of the memory gate — it may discard a candidate, but publishing is the judge's call.
ADJUDICATION_RULE = "memory.independent_adjudication"


def agent_reject(db: Session, shard: MemoryShard, *, origin: str) -> MemoryShard:
    """An agent discards its own candidate. Kept for provenance, never surfaced."""
    shard.status = "rejected"
    shard.scoring_source = "agent"
    db.commit()
    db.refresh(shard)
    events_svc.record(
        db, actor_type="agent", actor_label=origin, surface="mcp",
        action="agent_reject_shard", target_type="shard", target_id=shard.id,
        project_id=shard.project_id, meta={"source": "agent", "rule_id": ADJUDICATION_RULE},
    )
    return shard


def agent_publish(db: Session, shard: MemoryShard, *, origin: str) -> tuple[MemoryShard, dict]:
    """Submit a candidate for independent adjudication. The JUDGE decides; the caller
    does not. Returns (shard, verdict) — `verdict["keep"]` False means the judge rejected
    it, which is a successful call with a negative outcome.

    Raises AdjudicationUnavailable when no real chat model is configured, so an offline
    instance degrades to the human boundary instead of rubber-stamping."""
    if needs_human_review(db, shard):
        raise AdjudicationUnavailable(
            f"{shard.shard_class} candidates are reserved for human review in this project, "
            f"so an agent cannot publish this one; a human publishes it from Memory review"
        )
    verdict, cause = judge_verdict(db, shard)
    if verdict is None:
        # Say WHICH failure (GRPH-351). This read "no independent chat model is configured"
        # for every cause, and reported exactly that about a model that had just judged five
        # other shards in the same run — sending a reader to look for a provider that was
        # present and working, while the real finding (this shard is one the judge cannot
        # decide) stayed invisible.
        raise AdjudicationUnavailable(
            f"{JUDGE_CAUSES.get(cause, cause)}, so this candidate cannot be adjudicated; "
            f"a human publishes it from Memory review"
        )
    quality_bar = (DECIDER_QUALITY_MIN if verdict.get("source") == "decider"
                   else _JUDGE_PUBLISH_MIN)
    keep = verdict["keep"] and verdict["quality"] >= quality_bar
    shard.status = "published" if keep else "rejected"
    shard.scoring_source = "agent"
    shard.auto_confidence = verdict["quality"]
    if keep:
        snapshot_cited_code(db, shard)
    db.commit()
    db.refresh(shard)
    events_svc.record(
        db, actor_type="agent", actor_label=origin, surface="mcp",
        action="agent_publish_shard" if keep else "agent_reject_shard",
        target_type="shard", target_id=shard.id, project_id=shard.project_id,
        meta={"source": "agent", "confidence": verdict["quality"],
              "reason": verdict.get("reason", ""), "kept": keep,
              **({} if keep else {"rule_id": ADJUDICATION_RULE})},
    )
    if keep:
        maybe_record_recurrence_miss(db, shard)
    return shard, verdict


def set_status(db: Session, shard_id: str, status: str) -> MemoryShard | None:
    """Promote (→published) or reject (→rejected) a candidate shard (AL-49)."""
    if status not in ("candidate", "published", "rejected"):
        raise ValueError(f"invalid shard status: {status}")
    shard = db.get(MemoryShard, shard_id)
    if shard is None:
        return None
    prev = shard.status
    shard.status = status
    if status == "published" and prev != "published":
        snapshot_cited_code(db, shard)
    db.commit()
    db.refresh(shard)
    # A second publish of an already-published row is not a new stand-behind.
    if status == "published" and prev != "published":
        maybe_record_recurrence_miss(db, shard)
    return shard


def update_shard(
    db: Session, shard_id: str, *, text_body: str | None = None, shard_class: str | None = None
) -> MemoryShard | None:
    """Edit a shard's text (RE-EMBEDS, R-27) and/or its class ("" clears it).

    Changing the class alone never re-embeds: the vector is of the text.
    """
    if shard_class is not None and shard_class not in ("", *SHARD_CLASSES):
        raise ValueError(f"shard_class must be one of {', '.join(SHARD_CLASSES)} or empty")
    shard = db.get(MemoryShard, shard_id)
    if shard is None:
        return None
    if text_body is not None:
        shard.text = text_body
        # An edit is a write too — don't lose the user's text to a down embedder.
        shard.embedding = safe_embed(text_body)
    if shard_class is not None:
        shard.shard_class = shard_class
    db.commit()
    db.refresh(shard)
    return shard


def backfill_embeddings(db: Session) -> int:
    """Re-embed every shard with the current provider. Run after switching providers."""
    embedder = get_embedder()
    shards = list(db.scalars(select(MemoryShard)).all())
    for s in shards:
        s.embedding = embedder.embed(s.text)
    db.commit()
    return len(shards)


def export_shards(db: Session, project_id: str | None = None) -> list[dict]:
    out = []
    for s in list_shards(db, project_id=project_id):
        out.append({"text": s.text, "scope": s.scope, "source": s.source, "item_id": s.item_id})
    return out


def import_shards(db: Session, rows: list[dict], project_id: str = "core") -> int:
    # Old dumps have no reach/attribution. The column default is project + NULL;
    # inferring org on import would promote unexamined rows.
    for row in rows:
        add_memory(
            db,
            text_body=row["text"],
            scope=row.get("scope", "global"),
            source=row.get("source", ""),
            item_id=row.get("item_id"),
            project_id=project_id,
        )
    return len(rows)


def _vector_literal(vec: list[float]) -> str:
    return "[" + ",".join(f"{x:.8f}" for x in vec) + "]"


def search_memory(
    db: Session, query: str, top_k: int = 5, project_id: str | None = None,
    include_candidates: bool = False,
) -> list[tuple[MemoryShard, float]]:
    """Return (shard, similarity) pairs ranked by cosine similarity, best first.

    The trusted-publication boundary (AL-49): only `published` shards surface by
    default. `include_candidates` also returns unreviewed agent self-reports;
    `rejected` shards never surface."""
    from app.providers import llm_meter
    with llm_meter.llm_context(feature="memory.search", project_id=project_id or ""):
        qvec = get_embedder().embed(query)
    allowed = ("published", "candidate") if include_candidates else ("published",)

    if not settings.is_sqlite:
        # pgvector: cosine distance operator `<=>`; similarity = 1 - distance.
        params: dict = {"qv": _vector_literal(qvec), "k": top_k}
        project_clause = ""
        expanding = False
        if project_id is not None:
            params["pid"] = project_id
            sibs = list(sibling_project_ids(db, project_id) or [project_id])
            params["sibling_ids"] = sibs
            project_clause = _project_match_sql(_includes_global(db, project_id))
            expanding = True
        # Bind the allowed statuses as an IN-list (never surface `rejected`).
        status_names = [f":st{i}" for i in range(len(allowed))]
        for i, st in enumerate(allowed):
            params[f"st{i}"] = st
        # bandit B608: only bind-parameter NAMES and _project_match_sql's fixed clause are
        # interpolated; every value travels as a bound parameter.
        sql = text(
            f"""
            SELECT id, (embedding <=> (:qv)::vector) AS distance
            FROM memory_shards
            WHERE embedding IS NOT NULL
              AND status IN ({", ".join(status_names)})
              {project_clause}
            ORDER BY distance ASC
            LIMIT :k
            """  # nosec B608
        )
        if expanding:
            sql = sql.bindparams(bindparam("sibling_ids", expanding=True))
        rows = db.execute(sql, params).all()
        out: list[tuple[MemoryShard, float]] = []
        for row in rows:
            shard = db.get(MemoryShard, row.id)
            if shard is not None:
                out.append((shard, 1.0 - float(row.distance)))
        return out

    # SQLite fallback: cosine in Python over the (small) shard set.
    shards = [s for s in list_shards(db, project_id=project_id) if s.status in allowed]
    scored = [
        (s, cosine_similarity(qvec, s.embedding)) for s in shards if s.embedding is not None
    ]
    scored.sort(key=lambda t: t[1], reverse=True)
    return scored[:top_k]


def _aware(dt: datetime | None) -> datetime | None:
    if dt is None:
        return None
    if dt.tzinfo is None:
        return dt.replace(tzinfo=timezone.utc)
    return dt


def _user_of(shard: MemoryShard) -> str | None:
    return shard.actor_user_id  # None until populated; origin strings do not count


def _project_of(shard: MemoryShard) -> str | None:
    # Ingest without per-source attribution is unmeasured, even though project_id
    # is always filled (often "core").
    if (shard.origin or "").startswith("ingest:"):
        return shard.attributed_project_id
    return shard.attributed_project_id or shard.project_id


def _touchpoint_hits(paths: set[str], touchpoint: str) -> int:
    """Code-graph nodes that sit at `touchpoint`.

    Sibling-directory match would treat a leftover file as the claimed path still
    existing. Exact path, a symbol beneath it, or an explicit glob — same bar as
    evidence_rollup.
    """
    tp = (touchpoint or "").strip()
    if not tp:
        return 0
    if "*" in tp:
        return sum(1 for p in paths if fnmatch.fnmatch(p, tp))
    return sum(1 for p in paths if p == tp or p.startswith(f"{tp}::"))


def _caught_state(n_caught: int, n_missed: int) -> str:
    if n_caught == 0 and n_missed == 0:
        return "unknown"
    if n_caught > 0 and n_missed == 0:
        return "caught"
    if n_caught == 0 and n_missed > 0:
        return "missed"
    return "mixed"


def lesson_effectiveness(
    shard: MemoryShard,
    outcomes: list[LessonOutcome],
    *,
    origin_path: str,
    now: datetime | None = None,
) -> dict:
    """Recompute from evidence. Never writes the shard.

    An empty list is a first-class input: score is None, not 1.0. Quiet does not
    raise. origin_path=gone forces trend=dropping even when score is None;
    unindexed/unknown do not — an empty code graph is not a deleted path.
    """
    now = now or datetime.now(timezone.utc)
    now = _aware(now) or now
    ordered = sorted(outcomes, key=lambda o: _aware(o.created_at) or datetime.min.replace(tzinfo=timezone.utc))

    n_caught = 0
    n_missed = 0
    history: list[dict] = []
    last_counted_kind: str | None = None
    applied_at: list[datetime] = []
    drop_reasons: list[str] = []

    for o in ordered:
        kind = o.kind
        at = _aware(o.created_at)
        if kind == "applied":
            if at is not None:
                applied_at.append(at)
            continue
        if kind == "caught":
            n_caught += 1
            last_counted_kind = "caught"
        elif kind in _MISS_KINDS:
            n_missed += 1
            last_counted_kind = kind
        else:
            continue
        denom = n_caught + n_missed
        history.append({
            "at": at,
            "score": n_caught / denom,
            "caught_state": _caught_state(n_caught, n_missed),
            "outcome_id": getattr(o, "id", None),
        })

    if any(o.kind == "contradicted" for o in ordered):
        drop_reasons.append("contradicted")

    missed_times = [_aware(o.created_at) for o in ordered if o.kind in _MISS_KINDS]
    missed_times = [t for t in missed_times if t is not None]
    if applied_at and missed_times:
        first_applied = min(applied_at)
        if any(t > first_applied for t in missed_times):
            drop_reasons.append("applied_and_recurred")

    if applied_at:
        last_corroboration = max(applied_at)
        if (now - last_corroboration).days >= PUBLISHED_STALE_DAYS and any(
            t > last_corroboration for t in missed_times
        ):
            drop_reasons.append("quiet_while_defects")

    if origin_path == "gone":
        drop_reasons.append("origin_path_gone")

    counted = n_caught + n_missed
    if counted == 0:
        trend = "dropping" if origin_path == "gone" else "unmeasured"
        return {
            "score": None,
            "caught_state": "unknown",
            "trend": trend,
            "drop_reasons": list(drop_reasons),
            "history": [],
        }

    score = n_caught / counted
    if drop_reasons:
        trend = "dropping"
    elif len(history) >= 2 and history[-1]["score"] < history[-2]["score"]:
        trend = "dropping"
    elif (
        len(history) >= 2
        and history[-1]["score"] > history[-2]["score"]
        and last_counted_kind == "caught"
    ):
        trend = "rising"
    else:
        trend = "stable"

    return {
        "score": score,
        "caught_state": _caught_state(n_caught, n_missed),
        "trend": trend,
        "drop_reasons": list(drop_reasons),
        "history": history,
    }


class CodeIndex:
    """The code graph, read once per project for one pass over many shards (GRPH-2212).

    `origin_path_state` counted a project's code nodes and then read every one of their paths
    — once per SHARD. The stale queue and the queue cards walk every published shard, so on a
    box with a code graph that was two full scans per shard, and most of the 12–14 s those two
    reads took. One instance answers each project from one read, and each item's cited nodes
    from that read, by the same rule (`_touchpoint_hits`)."""

    def __init__(self, db: Session):
        self.db = db
        self._nodes: dict[str, tuple[dict[str, str], dict[str, list[str]]]] = {}
        self._cited: dict[str, dict[str, str]] = {}

    def _project(self, project_id: str) -> tuple[dict[str, str], dict[str, list[str]]]:
        """({path: content_hash}, {path before `::`: [paths]}) for a project's code nodes."""
        hit = self._nodes.get(project_id)
        if hit is None:
            nodes = {p: h or "" for (p, h) in self.db.execute(
                select(CodeNode.path, CodeNode.content_hash)
                .where(CodeNode.project_id == project_id)
            ).all()}
            by_base: dict[str, list[str]] = {}
            for p in nodes:
                by_base.setdefault(p.split("::", 1)[0], []).append(p)
            hit = self._nodes[project_id] = (nodes, by_base)
        return hit

    def indexed(self, project_id: str) -> bool:
        return bool(self._project(project_id)[0])

    def cited(self, item: Item) -> dict[str, str]:
        """`_cited_code_nodes`: {path: content_hash} of the nodes at the item's touchpoints."""
        hit = self._cited.get(item.id)
        if hit is not None:
            return hit
        nodes, by_base = self._project(item.project_id)
        found: set[str] = set()
        for tp in item.touchpoints or []:
            t = (tp or "").strip()
            if not t:
                continue
            if "*" in t or "::" in t:  # the general rule; rare, so the scan is affordable
                found.update(p for p in nodes if _touchpoint_hits({p}, t) > 0)
            else:  # exact path or a symbol beneath it: exactly the nodes whose base is `t`
                found.update(by_base.get(t, ()))
        hit = self._cited[item.id] = {p: nodes[p] for p in found}
        return hit


def origin_path_state(db: Session, shard: MemoryShard, code: CodeIndex | None = None) -> str:
    """ok | changed | gone | unknown | unindexed.

    Walks CodeNode for the originating item's project, never the viewer's.
    An empty graph is unindexed, not gone — absence of an index is not a deleted path.

    `code` shares one read of the graph across a pass over many shards (GRPH-2212).
    """
    if not shard.item_id:
        return "unknown"
    item = db.get(Item, shard.item_id)
    if item is None or not item.touchpoints:
        return "unknown"
    code = code or CodeIndex(db)
    if not code.indexed(item.project_id):
        return "unindexed"
    # A touchpoint with no node at it is a path that no longer exists.
    current = code.cited(item)
    if not current:
        return "gone"
    # The path exists. Did the code behind it move since the shard was published (or last
    # kept)? Content hashes answer that; `updated_at` cannot, because a re-describe at a new
    # revision moves it with identical source. No baseline, or a cited node that no longer
    # carries a hash, has not shown the code is unchanged: that is `unknown`, never `ok`.
    baseline = shard.cited_code_hashes
    if not baseline:
        return "unknown"
    for path, h in baseline.items():
        if path not in current or (current[path] and current[path] != h):
            return "changed"
    if any(h and p not in baseline for p, h in current.items()):
        return "changed"
    if any(not current[p] for p in baseline):
        return "unknown"
    return "ok"


def hold_items(db: Session, shards) -> None:
    """Read the items `shards` cite, with their projects, in one statement, and keep them for
    the rest of the session (GRPH-2212).

    `MemoryShard.item_key` and `origin_path_state` each `session.get` the shard's item, and the
    item's key lazy-loads its project. The identity map holds objects weakly, so an item read
    for one shard was gone by the next use: a statement or two per shard, on every queue the
    Memory page opens (1,300+ statements for 2,000 shards). `session.info` holds them strongly
    until the request's session closes, which is also when the router has finished serializing
    `item_key`."""
    from sqlalchemy.orm import selectinload

    ids = sorted({s.item_id for s in shards if s.item_id})
    held = db.info.setdefault("memory_held_items", {})
    ids = [i for i in ids if i not in held]
    for k in range(0, len(ids), _HOLD_CHUNK):
        for it in db.scalars(select(Item).options(selectinload(Item.project))
                             .where(Item.id.in_(ids[k:k + _HOLD_CHUNK]))):
            held[it.id] = it


#: Ids per `IN` list. Under every engine's bound-parameter limit with room to spare.
_HOLD_CHUNK = 5000


def _cited_code_nodes(db: Session, item: Item) -> dict[str, str]:
    """{path: content_hash} of the item's project's code-graph nodes at its touchpoints."""
    return CodeIndex(db).cited(item)


def snapshot_cited_code(db: Session, shard: MemoryShard) -> None:
    """Record the cited code's content hashes as the shard's `changed` baseline (GRPH-1213).

    Taken at publish and at Keep; the caller commits. Only hashed nodes enter it, so a
    shard whose code the graph cannot hash keeps no baseline and reads `unknown`."""
    item = db.get(Item, shard.item_id) if shard.item_id else None
    if item is None or not item.touchpoints:
        shard.cited_code_hashes = None
        return
    hashed = {p: h for p, h in _cited_code_nodes(db, item).items() if h}
    shard.cited_code_hashes = hashed or None


def published_cluster(
    db: Session,
    shard: MemoryShard,
    *,
    readable_project_ids: set[str],
    viewer_project_id: str | None,
    cache: dict | None = None,
) -> dict:
    """Eligibility/transferability scan. Not retrieval.

    `cache` lets a caller judging many shards (list_lessons) share the sibling-id
    lookup and the sibling pool — loaded and unit-normalised once per sibling set —
    instead of re-reading every published embedding per row (GRPH-2136: 585 lessons
    took over 50 s that way). Same members, same order, with or without it.

    A missing scan is cluster_scope_unmeasured, not independence 1. Unreadable
    members are counted, never serialised as text/source/origin/tag.
    """
    del viewer_project_id  # listing context; authz redaction is readable_project_ids
    if shard.embedding is None or not shard.project_id:
        return {
            "members": [shard],
            "scan": "cluster_scope_unmeasured",
            "readable_ids": {shard.id} if shard.project_id in readable_project_ids else set(),
            "counted_project_ids": [shard.project_id] if shard.project_id else [],
        }

    cache = {} if cache is None else cache
    siblings_by = cache.setdefault("siblings", {})
    if shard.project_id not in siblings_by:
        siblings_by[shard.project_id] = frozenset(sibling_project_ids(db, shard.project_id))
    sibling_ids = siblings_by[shard.project_id]
    if not sibling_ids:
        return {
            "members": [shard],
            "scan": "cluster_scope_unmeasured",
            "readable_ids": {shard.id} if shard.project_id in readable_project_ids else set(),
            "counted_project_ids": [shard.project_id] if shard.project_id else [],
        }

    pools = cache.setdefault("pools", {})
    pool = pools.get(sibling_ids)
    if pool is None:
        pool = VecPool(
            (s, list(s.embedding))
            for s in db.scalars(
                select(MemoryShard).where(
                    MemoryShard.status == "published",
                    MemoryShard.project_id.in_(sibling_ids),
                )
            ).all()
            if s.embedding is not None
        )
        pools[sibling_ids] = pool
    members = [shard]
    seen = {shard.id}
    seed = np.asarray(list(shard.embedding), dtype=np.float64)
    seed_norm = float(np.linalg.norm(seed))
    try:
        mat = pool.matrix() if pool else None
    except ValueError:  # ragged embedding dimensions: no single matrix
        mat = None
    if seed_norm and mat is not None and mat.shape[1] == seed.shape[0]:
        sims = unit_sims(mat, seed / seed_norm)
        for i in np.flatnonzero(sims >= _SIM_STRONG):
            other = pool[int(i)][0]
            if other.id not in seen:
                members.append(other)
                seen.add(other.id)
    elif pool:
        # Ragged dimensions cannot form one matrix; compare pairwise as before.
        seed_vec = list(shard.embedding)
        for other, vec in pool:
            if other.id in seen or len(vec) != len(seed_vec):
                continue
            if cosine_similarity(seed_vec, vec) >= _SIM_STRONG:
                members.append(other)
                seen.add(other.id)

    counted = []
    for m in members:
        if m.project_id and m.project_id not in counted:
            counted.append(m.project_id)
    readable_ids = {m.id for m in members if m.project_id in readable_project_ids}
    return {
        "members": members,
        "scan": "scanned",
        "readable_ids": readable_ids,
        "counted_project_ids": counted,
    }


def org_eligibility(shard: MemoryShard, cluster: list[MemoryShard], *, scan: str) -> dict:
    """eligible | ineligible | unverifiable | promoted.

    Independence only. Missing inputs or scan != scanned → unverifiable, not
    ineligible. A cluster-of-one that was never expanded is not independence 1.
    """
    if shard.reach == "org":
        return {
            "state": "promoted",
            "independence": None,
            "distinct_projects": None,
            "distinct_users": None,
            "cluster_scan": scan,
            "reason": "already org-reach",
        }

    if scan != "scanned":
        return {
            "state": "unverifiable",
            "independence": None,
            "distinct_projects": None,
            "distinct_users": None,
            "cluster_scan": "cluster_scope_unmeasured",
            "reason": "unmeasured: cluster_scope_unmeasured",
        }

    users = [_user_of(s) for s in cluster]
    projects = [_project_of(s) for s in cluster]

    users_measured = bool(users) and all(u is not None for u in users)
    projects_measured = bool(projects) and all(p is not None for p in projects)

    missing = []
    if not users_measured:
        missing.append("distinct_users")
    if not projects_measured:
        missing.append("distinct_projects")
    if missing:
        return {
            "state": "unverifiable",
            "independence": None,
            "distinct_projects": (
                len(set(p for p in projects if p is not None)) if projects_measured else None
            ),
            "distinct_users": (
                len(set(u for u in users if u is not None)) if users_measured else None
            ),
            "cluster_scan": scan,
            "reason": "unmeasured: " + ", ".join(missing),
        }

    n_projects = len(set(projects))
    n_users = len(set(users))
    independence = n_projects + max(0, n_users - 1)
    state = "eligible" if independence >= ORG_INDEPENDENCE_NEED else "ineligible"
    return {
        "state": state,
        "independence": independence,
        "distinct_projects": n_projects,
        "distinct_users": n_users,
        "cluster_scan": scan,
        "reason": (
            f"{n_projects} project(s) × {n_users} user(s) → independence {independence}"
            + (f" ≥ {ORG_INDEPENDENCE_NEED}" if state == "eligible"
               else f" < {ORG_INDEPENDENCE_NEED}")
        ),
    }


def transferability(
    shard: MemoryShard,
    cluster: list[MemoryShard],
    *,
    scan: str,
    overridden: bool = False,
) -> str:
    """Recurrence evidence from published_cluster, not an LLM guess.

    Override stamps overridden, never evidenced. A missing scan is unverifiable.
    """
    if overridden:
        return "overridden"
    if scan != "scanned":
        return "unverifiable"
    if shard.reach == "org":
        return "evidenced"
    if any(
        (s.origin or "").startswith("ingest:") and s.attributed_project_id is None
        for s in cluster
    ):
        return "unverifiable"
    origin = shard.project_id
    if any(
        s.attributed_project_id is not None and s.attributed_project_id != origin
        for s in cluster
    ):
        return "evidenced"
    return "unverified"


def lesson_enums() -> dict:
    return {
        "reaches": list(REACHES),
        "lesson_classes": list(LESSON_CLASSES),
        "unclassified_filter": UNCLASSIFIED_FILTER,
        "caught_states": list(CAUGHT_STATES),
        "eligibilities": list(ELIGIBILITIES),
        "trends": list(TRENDS),
        "transferability_states": list(TRANSFERABILITY_STATES),
    }


def _outcomes_for(db: Session, shard_ids: list[str]) -> dict[str, list[LessonOutcome]]:
    by: dict[str, list[LessonOutcome]] = {sid: [] for sid in shard_ids}
    if not shard_ids:
        return by
    rows = list(db.scalars(
        select(LessonOutcome)
        .where(LessonOutcome.shard_id.in_(shard_ids))
        .order_by(LessonOutcome.created_at.asc())
    ).all())
    for o in rows:
        by.setdefault(o.shard_id, []).append(o)
    return by


def _promote_overrides(db: Session, shard_ids: list[str]) -> set[str]:
    """Shard ids whose promote Event carried a written override_reason.

    Transferability is computed on read; override must not look like evidenced
    just because reach is already org.
    """
    if not shard_ids:
        return set()
    rows = list(db.scalars(
        select(Event).where(
            Event.action == "promote_org_lesson",
            Event.target_type == "shard",
            Event.target_id.in_(shard_ids),
        )
    ).all())
    return {e.target_id for e in rows if (e.meta or {}).get("override_reason")}


def _history_wire(history: list[dict]) -> list[dict]:
    out = []
    for h in history:
        at = h.get("at")
        out.append({
            "at": at.isoformat() if isinstance(at, datetime) else at,
            "score": h.get("score"),
            "caught_state": h.get("caught_state"),
            "outcome_id": h.get("outcome_id"),
        })
    return out


def _lesson_row(
    shard: MemoryShard,
    outcomes: list[LessonOutcome],
    cluster: dict,
    *,
    now: datetime | None = None,
    origin_path: str | None = None,
    include_history: bool = False,
    overridden: bool = False,
    expiry_days: int | None = None,
    eff: dict | None = None,
) -> dict:
    # Empty outcomes still go through the scorer; unknown is a result, not a skip.
    path = "unknown" if origin_path is None else origin_path
    if eff is None:
        eff = lesson_effectiveness(shard, outcomes, origin_path=path, now=now)
    elig = org_eligibility(shard, cluster["members"], scan=cluster["scan"])
    xfer = transferability(
        shard, cluster["members"], scan=cluster["scan"], overridden=overridden,
    )
    effectiveness = {
        "score": eff["score"],
        "trend": eff["trend"],
        "drop_reasons": eff["drop_reasons"],
    }
    if include_history:
        effectiveness["history"] = _history_wire(eff["history"])
    row = {
        "id": shard.id,
        "text": shard.text,
        "scope": shard.scope,
        "source": shard.source,
        "status": shard.status,
        "origin": shard.origin,
        "item_id": shard.item_key,
        "project_id": shard.project_id,
        "fresh": shard.fresh,
        "scoring_source": shard.scoring_source,
        "auto_confidence": shard.auto_confidence,
        "created_at": shard.created_at,
        "reach": shard.reach or "project",
        "lesson_class": shard.lesson_class or "",
        "suggested_class": "correction" if _is_correction(shard) else None,
        "age_state": age_state(shard, now=now, expiry_days=expiry_days),
        "caught_state": eff["caught_state"],
        "effectiveness": effectiveness,
        "eligibility": elig,
        "transferability": xfer,
    }
    if include_history:
        row["origin_path"] = path
    return row


def published_lessons_where(db: Session, project_id: str):
    """The Lessons catalog, before optional filters and per-row judgements.

    `list_lessons` (what the Lessons view calls with no filters) and
    `count_published_lessons` both use this. Published rows are never expired —
    `age_state` only expires candidates, and flags a published shard `stale`
    without hiding it — so a COUNT of this predicate is the view's unfiltered
    `total`.
    """
    return and_(
        MemoryShard.status == "published",
        _project_match_where(
            project_id,
            sibling_project_ids(db, project_id),
            _includes_global(db, project_id),
        ),
    )


def count_published_lessons(db: Session, project_id: str) -> int:
    """How many lessons the Lessons view's header would show. One COUNT."""
    n = db.scalar(
        select(func.count()).select_from(MemoryShard).where(
            published_lessons_where(db, project_id)
        )
    )
    return int(n or 0)


def list_lessons(
    db: Session,
    project_id: str,
    *,
    readable_project_ids: set[str],
    filters: dict | None = None,
    limit: int = 50,
    offset: int = 0,
    now: datetime | None = None,
) -> dict:
    """Published catalog. Reach-aware. Computes judgements after fetch, before limit.

    Skips origin_path_state (a code-graph walk per originating item). Empty
    outcomes still go through lesson_effectiveness. The population is
    `published_lessons_where` — the same predicate the shell count uses, so the
    two cannot drift by one of them growing a private filter.
    """
    filters = filters or {}
    stmt = (
        select(MemoryShard)
        .where(published_lessons_where(db, project_id))
        .order_by(MemoryShard.created_at.desc())
    )
    all_rows = db.scalars(stmt).all()
    expiry = candidate_expiry_map(db, all_rows)
    rows = [r for r in all_rows
            if age_state(r, now=now, expiry_days=expiry.get(r.project_id)) != "expired"]

    wanted_class = filters.get("lesson_class")
    if wanted_class is not None:
        stored = "" if wanted_class in (UNCLASSIFIED_FILTER, "") else wanted_class
        rows = [r for r in rows if (r.lesson_class or "") == stored]

    outcomes_by = _outcomes_for(db, [r.id for r in rows])
    overridden_ids = _promote_overrides(db, [r.id for r in rows])
    hold_items(db, rows)  # each row renders `item_key` (GRPH-2212)
    # Trend and caught state are effectiveness, which needs no cluster; eligibility and
    # transferability do. The cluster is a cosine scan of the sibling pool per row, so it
    # is computed for the rows the reply carries — every row only when the eligibility
    # filter has to read it (GRPH-2212: 1,333 scans per call was the lessons read's cost).
    effs = [(shard, lesson_effectiveness(shard, outcomes_by.get(shard.id, []),
                                         origin_path="unknown", now=now))
            for shard in rows]
    if trend := filters.get("trend"):
        effs = [(s, e) for s, e in effs if e["trend"] == trend]
    if caught := filters.get("caught_state"):
        effs = [(s, e) for s, e in effs if e["caught_state"] == caught]

    cluster_cache: dict = {}  # one sibling lookup and pool per sibling set, not per row

    def full_row(shard: MemoryShard, eff: dict) -> dict:
        cluster = published_cluster(
            db, shard,
            readable_project_ids=readable_project_ids,
            viewer_project_id=project_id,
            cache=cluster_cache,
        )
        return _lesson_row(
            shard, outcomes_by.get(shard.id, []), cluster, now=now,
            overridden=shard.id in overridden_ids,
            expiry_days=expiry.get(shard.project_id), eff=eff,
        )

    offset = max(0, offset)
    limit = max(0, limit)
    if elig := filters.get("eligibility"):
        computed = [r for r in (full_row(s, e) for s, e in effs)
                    if r["eligibility"]["state"] == elig]
        total = len(computed)
        page = computed[offset:offset + limit] if limit else computed[offset:]
    else:
        total = len(effs)
        window = effs[offset:offset + limit] if limit else effs[offset:]
        page = [full_row(s, e) for s, e in window]
    return {
        "enums": lesson_enums(),
        "results": page,
        "total": total,
        "limit": limit,
        "offset": offset,
        "has_more": offset + len(page) < total,
    }


class PromoteRefused(Exception):
    """Typed refusal from promote_org. Router maps payload to HTTP 422.

    Unverifiable is never overridable. A 200 that leaves reach=project is the defect.
    """

    def __init__(self, payload: dict):
        self.payload = payload
        super().__init__(payload.get("reason") or payload.get("blocked_by") or "promote refused")


def stamp_publish_attribution(shard: MemoryShard, *, actor_user_id: str | None) -> None:
    """On human (or agent) publish. Never overwrite a non-NULL column.

    Ingest collapse must not become a trusted count of 1 at the moment a human
    stands behind the row.
    """
    if shard.actor_user_id is None and actor_user_id:
        shard.actor_user_id = actor_user_id
    if (
        shard.attributed_project_id is None
        and not (shard.origin or "").startswith("ingest:")
    ):
        shard.attributed_project_id = shard.project_id


def record_outcome(
    db: Session,
    shard_id: str,
    *,
    kind: str,
    source: str,
    related_item_id: str | None = None,
    related_shard_id: str | None = None,
    detail: str = "",
) -> LessonOutcome:
    """Append-only. Effectiveness reads this list; an empty list is unknown."""
    from app import errors as app_errors

    if kind not in OUTCOME_KINDS:
        raise ValueError(f"invalid outcome kind: {kind}")
    if source not in OUTCOME_SOURCES:
        raise ValueError(f"invalid outcome source: {source}")
    shard = db.get(MemoryShard, shard_id)
    if shard is None or shard.status != "published":
        raise app_errors.NotFound(f"lesson not found: {shard_id}")
    row = LessonOutcome(
        shard_id=shard_id,
        kind=kind,
        source=source,
        related_item_id=related_item_id,
        related_shard_id=related_shard_id,
        detail=detail or "",
    )
    db.add(row)
    db.commit()
    db.refresh(row)
    return row


def maybe_record_recurrence_miss(db: Session, newly_published: MemoryShard) -> None:
    """A human or agent-judge stood behind a second similar row instead of merging.

    No-op unless scoring_source is human (`""`) or `agent`. Trusted / similarity / llm
    auto-publish is corroboration-absorption, not a miss. ≥ _SIM_DUP is a merge.
    Same-session restatement is not independent.
    """
    if newly_published.scoring_source not in ("", "agent"):
        return
    if newly_published.status != "published" or newly_published.embedding is None:
        return
    new_vec = list(newly_published.embedding)
    new_origin = newly_published.item_id or _origin_of(newly_published)
    new_at = _aware(newly_published.created_at)
    pool = [
        s for s in list_shards(db, project_id=newly_published.project_id, status="published")
        if s.id != newly_published.id and s.embedding is not None
    ]
    for older in pool:
        older_at = _aware(older.created_at)
        if new_at is not None and older_at is not None and older_at >= new_at:
            continue
        sim = cosine_similarity(new_vec, list(older.embedding))
        if sim >= _SIM_DUP or sim < _SIM_STRONG:
            continue
        older_origin = older.item_id or _origin_of(older)
        if new_origin and older_origin and new_origin == older_origin:
            continue
        record_outcome(
            db, older.id,
            kind="missed", source="recurrence",
            related_shard_id=newly_published.id,
            detail="similar candidate published as its own row",
        )


def lesson_visible_from(db: Session, shard: MemoryShard, project_id: str) -> bool:
    """Would this published shard already surface in search_memory for project_id?"""
    if not project_id or shard.status != "published":
        return False
    if shard.project_id == project_id:
        return True
    if shard.reach == "org" and shard.project_id in sibling_project_ids(db, project_id):
        return True
    if shard.project_id is None and _includes_global(db, project_id):
        return True
    return False


def lesson_reload_viewer(
    db: Session, shard: MemoryShard, readable_project_ids: set[str],
) -> str | None:
    """A real project from which this shard is visible. Never '' — empty is not a project."""
    if shard.project_id:
        return shard.project_id
    for pid in readable_project_ids:
        if pid and lesson_visible_from(db, shard, pid):
            return pid
    return next((p for p in readable_project_ids if p), None)


def _shard_public(shard: MemoryShard) -> dict:
    return {
        "id": shard.id,
        "text": shard.text,
        "scope": shard.scope,
        "source": shard.source,
        "status": shard.status,
        "origin": shard.origin,
        "item_id": shard.item_key,
        "project_id": shard.project_id,
        "fresh": shard.fresh,
        "scoring_source": shard.scoring_source,
        "auto_confidence": shard.auto_confidence,
        "created_at": shard.created_at,
    }


def _outcome_public(db: Session, o: LessonOutcome) -> dict:
    related = o.related_item_id
    if related:
        item = db.get(Item, related)
        # Rendered key on the wire. Stored id stays frozen for the log (PRD-13).
        related = item.key if item is not None else related
    return {
        "id": o.id,
        "shard_id": o.shard_id,
        "kind": o.kind,
        "source": o.source,
        "related_item_id": related,
        "related_shard_id": o.related_shard_id,
        "detail": o.detail or "",
        "created_at": o.created_at,
    }


def _display_cluster(
    db: Session,
    shard: MemoryShard,
    cluster: dict,
    *,
    readable_project_ids: set[str],
    viewer_project_id: str | None,
) -> tuple[list[dict], list[str]]:
    """Readable members (with text) plus same-project candidates. Unreadable: chips only."""
    readable = [
        _shard_public(m) for m in cluster["members"]
        if m.id in cluster["readable_ids"]
    ]
    if shard.embedding is not None and viewer_project_id:
        seed = list(shard.embedding)
        seen = {m["id"] for m in readable}
        for cand in list_shards(db, project_id=viewer_project_id, status="candidate"):
            if cand.id in seen or cand.embedding is None:
                continue
            if cosine_similarity(seed, list(cand.embedding)) >= _SIM_STRONG:
                readable.append(_shard_public(cand))
                seen.add(cand.id)
    unread_projects = [
        pid for pid in cluster["counted_project_ids"]
        if pid and pid not in readable_project_ids
    ]
    unread_chips = ["unread project"] * len(unread_projects)
    return readable, unread_chips


def get_lesson(
    db: Session,
    shard_id: str,
    *,
    readable_project_ids: set[str],
    viewer_project_id: str | None,
    now: datetime | None = None,
    overridden: bool | None = None,
    skip_visibility: bool = False,
) -> dict | None:
    """Detail. None if not visible (project-local of another project). Org-reach sibling is.

    `skip_visibility` is the post-write reload: the caller already authorized the
    mutation, and a 404 after commit would hide a write that happened (or 500 an
    override Event). Never pass "" as viewer_project_id.
    """
    shard = db.get(MemoryShard, shard_id)
    if shard is None or shard.status != "published":
        return None
    if not skip_visibility:
        if not viewer_project_id or not lesson_visible_from(db, shard, viewer_project_id):
            return None
    cluster = published_cluster(
        db, shard,
        readable_project_ids=readable_project_ids,
        viewer_project_id=viewer_project_id,
    )
    outcomes = _outcomes_for(db, [shard.id]).get(shard.id, [])
    path = origin_path_state(db, shard)
    if overridden is None:
        overridden = shard.id in _promote_overrides(db, [shard.id])
    row = _lesson_row(
        shard, outcomes, cluster, now=now,
        origin_path=path, include_history=True, overridden=overridden,
        expiry_days=candidate_expiry_map(db, [shard]).get(shard.project_id),
    )
    members, unread = _display_cluster(
        db, shard, cluster,
        readable_project_ids=readable_project_ids,
        viewer_project_id=viewer_project_id,
    )
    events = list(db.scalars(
        select(Event).where(
            Event.target_type == "shard",
            Event.target_id == shard.id,
        ).order_by(Event.ts.asc())
    ).all())
    item = db.get(Item, shard.item_id) if shard.item_id else None
    row.update({
        "cluster": members,
        "unread_cluster_tags": unread,
        "outcomes": [_outcome_public(db, o) for o in outcomes],
        "events": [
            {
                "action": e.action,
                "actor_type": e.actor_type,
                "actor_label": e.actor_label,
                "ts": e.ts,
                "meta": e.meta,
            }
            for e in events
        ],
        "originating_item": (
            {"id": item.key, "title": item.title, "status": item.status}
            if item is not None else None
        ),
    })
    return row


def _effectiveness_blocks_promote(eff: dict, outcomes: list[LessonOutcome]) -> bool:
    """Unmeasured is score is None AND trend != dropping — gone+empty is blocked."""
    if eff["trend"] == "dropping":
        return True
    if eff["caught_state"] in ("missed", "mixed"):
        return True
    if any(o.kind == "contradicted" for o in outcomes):
        return True
    return False


def promote_org(
    db: Session,
    shard_id: str,
    *,
    override_reason: str | None,
    readable_project_ids: set[str],
) -> dict:
    """Principal-free. Router records the Event. Unverifiable cannot be overridden."""
    from app import errors as app_errors

    shard = db.get(MemoryShard, shard_id)
    if shard is None or shard.status != "published":
        raise app_errors.NotFound(f"lesson not found: {shard_id}")
    viewer = lesson_reload_viewer(db, shard, readable_project_ids)
    if shard.reach == "org":
        detail = get_lesson(
            db, shard_id,
            readable_project_ids=readable_project_ids,
            viewer_project_id=viewer,
            skip_visibility=True,
        )
        return {"wrote": False, "overridden": False, "eligibility": None, "lesson": detail}

    cluster = published_cluster(
        db, shard,
        readable_project_ids=readable_project_ids,
        viewer_project_id=viewer or shard.project_id,
    )
    elig = org_eligibility(shard, cluster["members"], scan=cluster["scan"])
    outcomes = _outcomes_for(db, [shard.id]).get(shard.id, [])
    path = origin_path_state(db, shard)
    eff = lesson_effectiveness(shard, outcomes, origin_path=path)
    reason = (override_reason or "").strip()
    failing = _effectiveness_blocks_promote(eff, outcomes)

    if elig["state"] == "unverifiable":
        logger.info("promote_org refused: %s %s", elig["state"], elig["reason"])
        raise PromoteRefused({**elig, "reach": shard.reach})
    if elig["state"] == "ineligible" and not reason:
        logger.info("promote_org refused: %s %s", elig["state"], elig["reason"])
        raise PromoteRefused({**elig, "reach": shard.reach})
    if elig["state"] == "eligible" and failing and not reason:
        logger.info("promote_org refused: effectiveness %s %s", eff["trend"], eff["caught_state"])
        raise PromoteRefused({
            "blocked_by": "effectiveness",
            "trend": eff["trend"],
            "caught_state": eff["caught_state"],
            "score": eff["score"],
            "drop_reasons": eff["drop_reasons"],
            "reach": shard.reach,
        })

    overridden = bool(reason) and (elig["state"] == "ineligible" or failing)
    shard.reach = "org"
    db.commit()
    db.refresh(shard)
    # Already-org returns above, so a second promote does not push again.
    from app.services import sync_storage
    sync_storage.publish_if_on(db)
    detail = get_lesson(
        db, shard_id,
        readable_project_ids=readable_project_ids,
        viewer_project_id=viewer,
        overridden=overridden,
        skip_visibility=True,
    )
    return {
        "wrote": True,
        "overridden": overridden,
        "eligibility": elig,
        "lesson": detail,
    }


# --- Memory triage queues (GRPH-1175) -------------------------------------------
RETIRE_RECOVERY_DAYS = 14
RECOMMENDATION_FLOOR = 0.85   # the console's "Apply N" default
STALE_JUDGE_MAX = REVIEW_JUDGE_MAX  # judge calls per stale listing, same bill as the review queue
RECOMMENDATION_ACTIONS = ("keep", "revise", "retire", "verify")
QUEUES = ("needs_decision", "conflicts", "duplicate_clusters", "stale_or_wrong",
          "published_unreviewed")


class RetireRefused(Exception):
    """The shard cannot be retired or restored; the message says why."""


def retire_shard(db: Session, shard_id: str, *, now: datetime | None = None) -> MemoryShard | None:
    """Published → retired. Out of retrieval at once, restorable for RETIRE_RECOVERY_DAYS."""
    shard = db.get(MemoryShard, shard_id)
    if shard is None:
        return None
    if shard.status != "published":
        raise RetireRefused(f"only a published shard can be retired; this one is {shard.status}")
    shard.status = "retired"
    shard.retired_at = now or datetime.now(timezone.utc)
    db.commit()
    db.refresh(shard)
    return shard


def keep_shard(db: Session, shard_id: str, *, now: datetime | None = None) -> MemoryShard | None:
    """A person confirmed a published shard is still right: it stays published and its
    staleness clock restarts, so it leaves the stale queue until PUBLISHED_STALE_DAYS pass again."""
    shard = db.get(MemoryShard, shard_id)
    if shard is None:
        return None
    if shard.status != "published":
        raise RetireRefused(f"only a published shard can be kept; this one is {shard.status}")
    shard.kept_at = now or datetime.now(timezone.utc)
    # A Keep stands behind the code as it is now, so `changed` is measured from here.
    snapshot_cited_code(db, shard)
    db.commit()
    db.refresh(shard)
    return shard


def restore_shard(db: Session, shard_id: str, *, now: datetime | None = None) -> MemoryShard | None:
    """Retired → published, refused once the recovery window has closed (final)."""
    shard = db.get(MemoryShard, shard_id)
    if shard is None:
        return None
    if shard.status != "retired" or shard.retired_at is None:
        raise RetireRefused(f"only a retired shard can be restored; this one is {shard.status}")
    now = now or datetime.now(timezone.utc)
    if (now - _aware(shard.retired_at)).days >= RETIRE_RECOVERY_DAYS:
        raise RetireRefused(
            f"retired more than {RETIRE_RECOVERY_DAYS} days ago — the retirement is final"
        )
    shard.status = "published"
    shard.retired_at = None
    db.commit()
    db.refresh(shard)
    return shard


def _wrong_reports(db: Session, shards: list[MemoryShard]) -> dict[str, int]:
    """Count of missed/contradicted outcomes per shard — someone said it was wrong.

    A Keep answers every report filed before it (GRPH-1180): only reports after `kept_at`
    count, so a kept shard leaves the queue until someone reports it wrong again."""
    kept = {s.id: _aware(s.kept_at) for s in shards if s.kept_at is not None}
    return {sid: sum(1 for o in outs if o.kind in _MISS_KINDS
                     and (sid not in kept or _aware(o.created_at) > kept[sid]))
            for sid, outs in _outcomes_for(db, [s.id for s in shards]).items()}


def stale_or_wrong(db: Session, project_id: str | None) -> list[tuple[MemoryShard, list[str]]]:
    """Published shards that are stale or reported wrong, each with WHY. Cheap: no judge."""
    shards = list_shards(db, project_id=project_id, status="published")
    wrong = _wrong_reports(db, shards)
    pids = {s.project_id for s in shards if s.project_id is not None}
    flag_changed: dict[str | None, bool] = {}
    if pids:
        flag_changed = {
            pid: bool(on) for pid, on in db.execute(
                select(Project.id, Project.memory_flag_on_code_change).where(Project.id.in_(pids))
            ).all()
        }
    out: list[tuple[MemoryShard, list[str]]] = []
    hold_items(db, shards)
    code = CodeIndex(db)
    for s in shards:
        why: list[str] = []
        if age_state(s) == "stale":
            why.append(f"nothing has corroborated it in {PUBLISHED_STALE_DAYS}+ days")
        if wrong.get(s.id):
            why.append(f"reported wrong or contradicted {wrong[s.id]}x")
        # A person who kept it already saw the origin was gone and stood behind it anyway.
        # `changed` is measured against the hashes taken at publish or Keep, so a Keep clears it.
        # Only worth the code-graph walk when it can flag: a kept shard skips `gone`, and
        # a project that turned the rule off skips `changed`.
        check_changed = flag_changed.get(s.project_id, True)
        if s.kept_at is None or check_changed:
            path = origin_path_state(db, s, code)
            if s.kept_at is None and path == "gone":
                why.append("the code it came from no longer exists")
            elif check_changed and path == "changed":
                why.append("cited code changed since publish")
        if why:
            out.append((s, why))
    return out


def _recommend(verdict: dict, *, reported_wrong: bool) -> dict:
    keep, quality = bool(verdict["keep"]), float(verdict["quality"])
    if not keep:
        action, conf = "retire", 1 - quality
        reason = verdict.get("reason") or "the judge would not keep it"
    elif quality >= DECIDER_QUALITY_MIN:
        # Reported wrong but the judge still likes it: a human should look, not a bulk apply.
        action, conf = ("verify" if reported_wrong else "keep"), quality
        reason = verdict.get("reason") or "the judge would keep it"
    else:
        action, conf = "revise", 1 - quality
        reason = verdict.get("reason") or "kept, but weakly written"
    return {"action": action, "confidence": round(conf, 3), "reason": reason}


def recommendations(
    db: Session, rows: list[tuple[MemoryShard, list[str]]], project_id: str | None,
    *, judge: bool = False,
) -> list[dict]:
    """Attach the project's judge recommendation to each row. A judge that is off, absent,
    capped or unsure yields `ungraded` with the cause — never an invented recommendation.

    `judge=False` (the default, and every GET) reads only the STORED verdict and never asks a
    model (GRPH-1242); a row without one is `not_judged`. `judge=True` — the background
    refresh and the apply action — asks for rows whose stored verdict is not current, at most
    STALE_JUDGE_MAX model calls."""
    _m, _r, judge_on = _triage_prefs(db, project_id)
    asked = 0
    out = []
    unjudged: str | None = None  # resolved once, only if some row needs it
    for shard, why in rows:
        row = {"shard": shard, "why": why, "ungraded": True, "recommendation": None,
               "ungraded_reason": JUDGE_CAUSES["off"]}
        out.append(row)
        if not judge_on:
            continue
        if judge:
            verdict, cause, called = _keep_judge(db, shard, allow_call=asked < STALE_JUDGE_MAX)
            if called:
                asked += 1
        else:
            verdict, cause = stored_keep_verdict(shard), "cached"
            if verdict is None and stored_keep_abstained(shard):
                cause = "undecided"
            elif verdict is None:
                unjudged = unjudged or _unjudged_cause(db, project_id)
                cause = unjudged
        if verdict is None:
            row["ungraded_reason"] = JUDGE_CAUSES.get(cause, cause)
            continue
        row["ungraded"] = False
        row["ungraded_reason"] = ""
        row["recommendation"] = _recommend(
            verdict, reported_wrong=any("wrong" in w for w in why))
    if asked:
        db.commit()  # keep what was paid for; a session closed without commit discards it
    return out


def stale_list(db: Session, project_id: str | None) -> list[dict]:
    """The stale-or-wrong queue with STORED recommendations. Never asks a model (GRPH-1242)."""
    return recommendations(db, stale_or_wrong(db, project_id), project_id)


# Postgres advisory-lock key for the judge refresh: one runner across every API worker.
_JUDGE_REFRESH_LOCK = 1242
#: What `pg_stat_activity` shows for the connection that holds that lock.
JUDGE_REFRESH_APPLICATION = "graphban:judge_refresh"


def refresh_judgements(db: Session, project_id: str | None = None) -> int:
    """Judge what the memory pages show, off the request path (GRPH-1242). For each project
    with the LLM judge on: stale rows get a keep/quality verdict (STALE_JUDGE_MAX calls) and
    candidates a review verdict (the queue's own budget). Both reuse current stored verdicts,
    so a pass over an already-judged queue costs no model calls. Returns projects visited.

    This is a background pass on its own session, and it commits before every model call."""
    stmt = select(Project.id).where(Project.memory_llm_judge.is_(True))
    if project_id:
        stmt = stmt.where(Project.id == project_id)
    pids = list(db.scalars(stmt).all())
    # The pass's session holds no transaction while a model answers (GRPH-2797): each judge
    # call commits first. Rows stay loaded across those commits; expiring them would read
    # every remaining shard back one statement at a time.
    expire, db.expire_on_commit = db.expire_on_commit, False
    db.info[_RELEASE_BEFORE_MODEL] = True
    try:
        for pid in pids:
            recommendations(db, stale_or_wrong(db, pid), pid, judge=True)
            score_candidates(db, project_id=pid, judge=True)
    finally:
        db.info.pop(_RELEASE_BEFORE_MODEL, None)
        db.expire_on_commit = expire
    return len(pids)


def run_judge_refresh(db: Session) -> int:
    """`refresh_judgements` behind a single-runner guard. On Postgres a SESSION-level
    advisory lock on its OWN connection: a second worker's pass finds it taken and does
    nothing, and the judges commit on the session's connection meanwhile.

    The lock is the session's, not a transaction's (GRPH-2797). The transaction-scoped one
    this replaced kept its connection `idle in transaction` for as long as the judge models
    took, which holds a snapshot open on the hottest tables and is exactly what
    `idle_in_transaction_session_timeout` exists to end. Here the try-lock is committed at
    once, so the connection sits plain `idle`, named `JUDGE_REFRESH_APPLICATION`, and the
    `finally` gives the lock back whether the pass returned or raised. A process that dies
    drops the connection, and Postgres drops the lock with it.
    SQLite is one process; nothing to arbitrate."""
    bind = db.get_bind()
    if bind.dialect.name != "postgresql":
        return refresh_judgements(db)
    with bind.connect() as lock_conn:
        got = False
        try:
            lock_conn.execute(text(f"SET application_name = '{JUDGE_REFRESH_APPLICATION}'"))
            got = bool(lock_conn.execute(
                text("SELECT pg_try_advisory_lock(:k)"), {"k": _JUDGE_REFRESH_LOCK}
            ).scalar())
            lock_conn.commit()  # no transaction stays open under the lock
            return refresh_judgements(db) if got else 0
        finally:
            _release_judge_lock(lock_conn, got)


def _release_judge_lock(lock_conn, got: bool) -> None:
    """Unlock and un-name the lock connection before the pool takes it back.

    Closing a pooled connection does not end its Postgres session, so a lock or a name left
    on it would outlive the pass: the next pass on another connection would find the lock
    taken for good. If the release itself fails the connection is invalidated, which closes
    the session and frees the lock that way. The release never replaces the pass's own error.
    """
    try:
        lock_conn.rollback()
        if got:
            lock_conn.execute(
                text("SELECT pg_advisory_unlock(:k)"), {"k": _JUDGE_REFRESH_LOCK})
        lock_conn.execute(text("RESET application_name"))
        lock_conn.commit()
    except Exception:  # noqa: BLE001 — see the docstring
        logger.warning("judge refresh lock release failed; dropping its connection",
                       exc_info=True)
        lock_conn.invalidate()


def queue_counts(db: Session, project_id: str | None) -> dict:
    """One call for the five queue cards. A queue whose source raised is `failed` with the
    error and `count: None`; 0 is only ever a measured zero.

    Counts come from the similarity pass plus the review-judge verdicts ALREADY STORED on
    candidates (`score_candidates(judge=False)`); counting never waits on a model (GRPH-1227)."""
    def counted(fn):
        try:
            return {"count": int(fn()), "state": "ok", "error": ""}
        except Exception as exc:  # noqa: BLE001 — one broken source must not hide the others
            logger.exception("memory queue count failed")
            return {"count": None, "state": "failed", "error": str(exc) or type(exc).__name__}

    scored: list[dict] | None = None

    def scored_rows() -> list[dict]:
        nonlocal scored
        if scored is None:
            scored = score_candidates(db, project_id=project_id, judge=False)
        return scored

    def unreviewed() -> int:
        stmt = select(func.count()).select_from(MemoryShard).where(
            MemoryShard.status == "published", MemoryShard.scoring_source != "")
        if project_id:
            stmt = stmt.where(MemoryShard.project_id == project_id)
        return db.scalar(stmt) or 0

    return {
        "needs_decision": counted(lambda: len(scored_rows())),
        "conflicts": counted(lambda: sum(1 for r in scored_rows() if r.get("conflicts"))),
        "duplicate_clusters": counted(lambda: len(cluster_candidates(db, project_id=project_id))),
        "stale_or_wrong": counted(lambda: len(stale_or_wrong(db, project_id))),
        "published_unreviewed": counted(unreviewed),
    }


def apply_recommendations(
    db: Session, shard_ids: list[str], *, floor: float = RECOMMENDATION_FLOOR,
) -> list[dict]:
    """Apply each shard's judge recommendation when it clears `floor`. Per-id result so the UI
    can undo: `undo` is `restore` for a retire. `retire` and `keep` mutate — `keep` restarts the
    staleness clock via `keep_shard`; `revise`/`verify` need a person's edit, so they are reported as left alone."""
    results = []
    for sid in shard_ids:
        shard = db.get(MemoryShard, sid)
        res = {"shard_id": sid, "action": None, "confidence": None, "applied": False,
               "reason": "", "undo": None}
        results.append(res)
        if shard is None:
            res["reason"] = "shard not found"
            continue
        if shard.status != "published":
            res["reason"] = f"not published ({shard.status})"
            continue
        # An explicit action, so it may ask — and a current stored verdict costs nothing.
        row = recommendations(db, [(shard, [])], shard.project_id, judge=True)[0]
        rec = row["recommendation"]
        if rec is None:
            res["reason"] = f"ungraded: {row['ungraded_reason']}"
            continue
        res.update(action=rec["action"], confidence=rec["confidence"])
        if rec["confidence"] < floor:
            res["reason"] = f"confidence {rec['confidence']} is below the floor {floor}"
        elif rec["action"] == "retire":
            retire_shard(db, sid)
            res.update(applied=True, undo="restore", reason=rec["reason"])
        elif rec["action"] == "keep":
            keep_shard(db, sid)
            res.update(applied=True, reason=rec["reason"])
        else:
            res["reason"] = f"{rec['action']} needs a person's edit; left alone"
    return results
