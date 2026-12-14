#!/usr/bin/env python3
"""Calibrate a decider credential against Graphban's own labelled shards (GRPH-894).

S0 — the gate that must pass before any decider threshold moves a shard.

Two corpora, both already in the database:

1. **Labelled shards** — every MemoryShard whose `origin` is the eval-sample origin
   (human-labelled keep/reject via Memory review), plus every shard whose
   `scoring_source` is ``llm`` or ``agent`` (the chat judge already decided keep/reject
   and recorded the outcome as the shard's status).

2. **Judged shards** — every shard with a stored ``review_judge_verdict`` (the chat
   judge's groundedness/readiness pass), to measure agreement with the incumbent.

For each head the decider exposes, the script reports:

- ROC-AUC on ``keep`` against the human label
- Cohen's kappa agreement with the chat judge on the judged corpus
- The ``keep`` threshold pair that yields ≤ 2 % false-accept on the labelled set,
  and the abstain band that implies
- The ``quality`` level at which precision on "human published" crosses 90 %
- p50 / p95 latency per call

Pass bar: AUC ≥ 0.85 on ≥ 60 labelled shards, on at least one head. Below that the
decider is not wired to adjudication and S3 does not ship.

Usage::

    # Auto-discover heads from /health, use the default laya endpoint:
    cd backend && python ../scripts/decider_calibrate.py

    # Explicit endpoint and heads:
    cd backend && python ../scripts/decider_calibrate.py \\
        --endpoint http://ms-s1-ubt:8090 \\
        --heads english typed-decisions multilingual

    # JSON output for piping:
    cd backend && python ../scripts/decider_calibrate.py --json

    # Fit a tier scorer (no endpoint needed):
    cd backend && python ../scripts/decider_calibrate.py --job tier --fit \\
        --shard-ids-file tier-holdout.json --cheap-model claude:sonnet

    # Review-pass `contradicts` calibration (needs conflict-labelled shards):
    cd backend && python ../scripts/decider_calibrate.py --review-pass --json
"""
from __future__ import annotations

import argparse
import json
import logging
import os
import statistics
from datetime import timedelta
import sys
import time
from dataclasses import dataclass, field
from pathlib import Path

# Ensure the backend package is importable when running from the repo root.
_BACKEND = Path(__file__).resolve().parent.parent / "backend"
if str(_BACKEND) not in sys.path:
    sys.path.insert(0, str(_BACKEND))

import httpx

logger = logging.getLogger("graphban.calibrate")

# The memory judge's own instructions — the same prompt the chat judge answers, so the
# decider is measured against the same question. Imported from the service so the two
# cannot drift apart.
from app.services.memory import _JUDGE_SYSTEM, _JUDGE_QUESTION  # noqa: E402

# Eval-sample origin, matching evals.SAMPLE_ORIGIN so a rename in one place breaks this.
_SAMPLE_ORIGIN = "agent:eval-sample"

# Known heads from the PRD's measurement. The script auto-disovers from /health when
# possible; this list is the fallback for endpoints that do not implement /health.
_DEFAULT_HEADS = ("english", "typed-decisions", "multilingual")

# The pass bar from the PRD. A head that does not clear this is not a judge.
_AUC_PASS = 0.85
_MIN_LABELLED = 60
_FALSE_ACCEPT_MAX = 0.02
_QUALITY_PRECISION_MIN = 0.90


@dataclass
class ShardSample:
    """One shard presented to the decider."""
    shard_id: str
    text: str
    label_keep: bool | None  # None = no human label available
    chat_judge_keep: bool | None  # None = no stored review verdict
    chat_judge_quality: float | None
    human_published: bool  # True when a person published this (status=published, no scorer)


@dataclass
class HeadDecision:
    """What one head said about one shard."""
    keep_prob: float
    quality: float
    latency_ms: float


@dataclass
class HeadReport:
    """Calibration metrics for one head."""
    head: str
    n_labelled: int = 0
    n_judged: int = 0
    auc: float | None = None
    kappa: float | None = None
    keep_threshold: float | None = None
    abstain_low: float | None = None
    abstain_high: float | None = None
    quality_at_90_precision: float | None = None
    latency_p50_ms: float = 0.0
    latency_p95_ms: float = 0.0
    pass_keep: bool = False
    pass_quality: bool = False
    decisions: list[HeadDecision] = field(default_factory=list)


@dataclass
class ReviewSample:
    """One candidate shard for the review-pass `contradicts` calibration."""
    shard_id: str
    candidate_text: str
    published: list[tuple[str, str]]  # (id, text), top-k by project
    label_choice: str  # published shard id, or "none"


@dataclass
class ReviewDecision:
    """What one head said on the review pass."""
    grounded_p: float
    ready_p: float
    contradicts: str
    contradicts_conf: float | None
    latency_ms: float


@dataclass
class ReviewReport:
    """Calibration metrics for the review-pass `contradicts` question."""
    head: str
    n_labelled: int = 0
    choice_accuracy: float | None = None
    choice_min_at_90_precision: float | None = None
    latency_p50_ms: float = 0.0
    latency_p95_ms: float = 0.0
    measured: bool = False
    decisions: list[ReviewDecision] = field(default_factory=list)


def _discover_heads(endpoint: str, client: httpx.Client) -> list[str]:
    """Read loaded models from /health. Returns [] when the endpoint does not answer."""
    try:
        r = client.get(f"{endpoint}/health", timeout=5.0)
        r.raise_for_status()
        data = r.json()
        loaded = data.get("loaded") or []
        if isinstance(loaded, list) and loaded:
            return [str(m) for m in loaded]
    except Exception:
        pass
    return []


#: PRD-45 D6, verbatim: the write-path judge's two questions. The decider is measured on
#: the same question the chat judge answers (`_JUDGE_SYSTEM` is carried in the state so the
#: instruction it was written for travels with the text), but the ANSWER SPACE is declared
#: here, which is the whole difference between a decider and a chat model.
_QUALITY_LEVELS = ("useless", "weak", "fair", "good", "excellent")
_QUESTIONS = {
    "keep": {
        "type": "noul",
        "instructions": "The note is a durable, specific, actionable fact, decision or "
                        "convention a future agent working on this project can act on.",
        "criteria": {
            "true": "a rule, gotcha or decision with enough detail to act on",
            "false": "vague, transient, obvious, redundant, or a status update",
        },
    },
    "quality": {
        "type": "score",
        "instructions": "How useful this note is to a future agent on this project.",
        "criteria": list(_QUALITY_LEVELS),
    },
}


def _request_body(head: str, text: str) -> dict:
    """The System One request for one shard: TypeSafe's `{model, state, questions}`.

    The first version of this script sent `state.answer_space` — a shape that exists in no
    protocol — and every one of 1,626 calls on the first real run was a 400, which the
    per-shard `except` turned into an empty report with `n_labelled=0` on every head. The
    body is a function so a test can assert its shape without an endpoint.
    """
    return {
        "model": head,
        "state": {"instructions": _JUDGE_SYSTEM, "note": text, "question": _JUDGE_QUESTION},
        "questions": _QUESTIONS,
    }


def _parse_answers(data: dict) -> tuple[float, float]:
    """`(keep_prob, quality)` from a System One reply.

    `answers.keep.noul` is P(keep). `answers.quality.score` lands on the 0..4 level scale
    (fractional between levels) and is normalised to 0..1 here so the rest of the report
    can compare it with the chat judge's 0..1 quality. Missing or malformed answers raise:
    a shard the endpoint did not actually judge must not be counted at 0.5.
    """
    answers = data.get("answers")
    if not isinstance(answers, dict):
        raise ValueError(f"no answers in reply: {str(data)[:120]}")
    keep = answers.get("keep") or {}
    quality = answers.get("quality") or {}
    if not isinstance(keep.get("noul"), (int, float)):
        raise ValueError(f"keep is not a noul: {keep}")
    if not isinstance(quality.get("score"), (int, float)):
        raise ValueError(f"quality is not a score: {quality}")
    top = len(_QUALITY_LEVELS) - 1
    q = min(max(float(quality["score"]) / top, 0.0), 1.0)
    return float(keep["noul"]), q


def _review_state(sample: ReviewSample) -> str:
    """PRD-45 D6 review-pass state — mirrors `memory._decider_review_state`."""
    parts = [f"CANDIDATE:\n{sample.candidate_text.strip() or '(empty)'}"]
    if sample.published:
        numbered = "\n".join(
            f"{i}. [{sid}] {text}" for i, (sid, text) in enumerate(sample.published, 1)
        )
        parts.append("PUBLISHED MEMORY (trusted):\n" + numbered)
    else:
        parts.append("PUBLISHED MEMORY: none — there is no trusted memory to contradict.")
    return "\n\n".join(parts)


def _review_questions(published: list[tuple[str, str]]) -> dict:
    """PRD-45 D6 review-pass questions — mirrors `memory._decider_review_questions`."""
    opts: dict[str, str] = {"none": "does not contradict any published note"}
    for sid, _text in published:
        opts[sid] = f"published shard {sid}"
    return {
        "grounded": {
            "type": "noul",
            "instructions": (
                "The candidate is consistent with the numbered published memory; "
                "it does not contradict any of it."
            ),
            "criteria": {
                "true": "consistent with the published notes",
                "false": "contradicts a published note",
            },
        },
        "ready": {
            "type": "noul",
            "instructions": "Specific, durable and non-trivial enough to publish as-is.",
            "criteria": {
                "true": "specific, durable and non-trivial enough to publish as-is",
                "false": "vague, transient, or not ready to publish",
            },
        },
        "contradicts": {
            "type": "choice",
            "instructions": "Which published note, if any, the candidate contradicts.",
            "criteria": opts,
        },
    }


def _review_request_body(head: str, sample: ReviewSample) -> dict:
    return {
        "model": head,
        "state": _review_state(sample),
        "questions": _review_questions(sample.published),
    }


def _parse_review_answers(data: dict) -> ReviewDecision:
    """`grounded`, `ready`, and `contradicts` from a System One reply."""
    answers = data.get("answers")
    if not isinstance(answers, dict):
        raise ValueError(f"no answers in reply: {str(data)[:120]}")
    grounded = answers.get("grounded") or {}
    ready = answers.get("ready") or {}
    contra = answers.get("contradicts") or {}
    if not isinstance(grounded.get("noul"), (int, float)):
        raise ValueError(f"grounded is not a noul: {grounded}")
    if not isinstance(ready.get("noul"), (int, float)):
        raise ValueError(f"ready is not a noul: {ready}")
    choice_val = contra.get("choice")
    if not isinstance(choice_val, str) or not choice_val:
        raise ValueError(f"contradicts is not a choice: {contra}")
    conf = contra.get("confidence")
    confidence = float(conf) if isinstance(conf, (int, float)) and not isinstance(conf, bool) else None
    return ReviewDecision(
        grounded_p=float(grounded["noul"]),
        ready_p=float(ready["noul"]),
        contradicts=choice_val,
        contradicts_conf=confidence,
        latency_ms=0.0,
    )


def _effective_choice(decision: ReviewDecision, *, choice_min: float) -> str:
    """Apply `DECIDER_CHOICE_MIN` the way `memory._decider_review_judge` does."""
    if not decision.contradicts or decision.contradicts == "none":
        return "none"
    conf = decision.contradicts_conf
    if conf is None or conf >= choice_min:
        return decision.contradicts
    return "none"


def _choice_min_at_precision(labels: list[str], choices: list[str], confidences: list[float | None],
                             min_precision: float) -> float | None:
    """Confidence floor where precision on non-`none` predictions crosses `min_precision`."""
    scored = [(c, l, ch) for c, l, ch in zip(confidences, labels, choices)
              if c is not None and ch != "none"]
    if len(scored) < 3:
        return None
    thresholds = sorted({c for c, _, _ in scored}, reverse=True)
    for thr in thresholds:
        preds = [ch for c, _, ch in scored if c >= thr]
        truths = [l for c, l, _ in scored if c >= thr]
        if len(preds) < 3:
            continue
        correct = sum(1 for p, t in zip(preds, truths) if p == t)
        if correct / len(preds) >= min_precision:
            return round(thr, 4)
    return None


def _load_review_samples(db) -> list[ReviewSample]:
    """Shards with a resolvable `contradicts` label against published ids in the project."""
    from sqlalchemy import select
    from app.models import MemoryShard

    pubs_by_project: dict[str | None, list[tuple[str, str]]] = {}
    pub_stmt = select(MemoryShard).where(
        MemoryShard.status == "published",
        MemoryShard.text.isnot(None),
    )
    for row in db.scalars(pub_stmt):
        pubs_by_project.setdefault(row.project_id, []).append((row.id, row.text or ""))

    stmt = select(MemoryShard).where(
        MemoryShard.review_judge_verdict.isnot(None),
        MemoryShard.text.isnot(None),
    )
    samples: list[ReviewSample] = []
    for row in db.scalars(stmt):
        verdict = row.review_judge_verdict or {}
        if not isinstance(verdict, dict):
            continue
        published = pubs_by_project.get(row.project_id, [])[:5]
        pub_ids = {sid for sid, _ in published}
        conflicts = verdict.get("conflicts") or []
        label = "none"
        if conflicts:
            for raw in conflicts:
                token = str(raw).strip()
                if token in pub_ids:
                    label = token
                    break
            if label == "none":
                # Chat-judge labels are often quotes, not ids — skip until a corpus exists.
                continue
        samples.append(ReviewSample(
            shard_id=row.id,
            candidate_text=row.text or "",
            published=published,
            label_choice=label,
        ))
    return samples


def _decide_review(endpoint: str, head: str, sample: ReviewSample, client: httpx.Client,
                   *, api_key: str = "") -> ReviewDecision:
    headers: dict[str, str] = {"Content-Type": "application/json"}
    if api_key:
        headers["Authorization"] = f"Bearer {api_key}"
    t0 = time.perf_counter()
    r = client.post(
        f"{endpoint}/v1/systemone",
        json=_review_request_body(head, sample),
        headers=headers,
        timeout=30.0,
    )
    latency_ms = (time.perf_counter() - t0) * 1000.0
    r.raise_for_status()
    data = r.json()
    routed = (data.get("routing") or {}).get("model") if isinstance(data.get("routing"), dict) else None
    if routed and routed != head:
        logger.warning("head %s was answered by %s — the endpoint routed the name", head, routed)
    decision = _parse_review_answers(data)
    decision.latency_ms = latency_ms
    return decision


def _run_review_head(endpoint: str, head: str, samples: list[ReviewSample],
                     client: httpx.Client, *, api_key: str = "",
                     choice_min: float = 0.70) -> ReviewReport:
    report = ReviewReport(head=head)
    latencies: list[float] = []
    labels: list[str] = []
    preds: list[str] = []
    confidences: list[float | None] = []

    for sample in samples:
        if not sample.candidate_text.strip():
            continue
        try:
            decision = _decide_review(endpoint, head, sample, client, api_key=api_key)
        except Exception as e:
            logger.warning("head %s: review call failed on shard %s: %s", head, sample.shard_id, e)
            continue
        report.decisions.append(decision)
        latencies.append(decision.latency_ms)
        report.n_labelled += 1
        labels.append(sample.label_choice)
        preds.append(_effective_choice(decision, choice_min=choice_min))
        confidences.append(decision.contradicts_conf)

    if report.n_labelled >= 2:
        report.choice_accuracy = round(
            sum(1 for p, l in zip(preds, labels) if p == l) / report.n_labelled, 4)
        report.choice_min_at_90_precision = _choice_min_at_precision(
            labels, preds, confidences, _QUALITY_PRECISION_MIN)
        report.measured = report.choice_min_at_90_precision is not None

    if latencies:
        report.latency_p50_ms = round(statistics.median(latencies), 1)
        sorted_lat = sorted(latencies)
        p95_idx = max(0, int(len(sorted_lat) * 0.95) - 1)
        report.latency_p95_ms = round(sorted_lat[p95_idx], 1)
    return report


def _decide(endpoint: str, head: str, text: str, client: httpx.Client,
            *, api_key: str = "") -> HeadDecision:
    """Call the decider for one shard. Returns keep probability, quality, and latency."""
    headers: dict[str, str] = {"Content-Type": "application/json"}
    if api_key:
        headers["Authorization"] = f"Bearer {api_key}"

    t0 = time.perf_counter()
    r = client.post(f"{endpoint}/v1/systemone", json=_request_body(head, text),
                    headers=headers, timeout=30.0)
    latency_ms = (time.perf_counter() - t0) * 1000.0
    r.raise_for_status()
    data = r.json()
    routed = (data.get("routing") or {}).get("model") if isinstance(data.get("routing"), dict) else None
    if routed and routed != head:
        # laya routes unknown names to a default head and says so; a report that names a
        # head nothing answered for is the substitution PRD-45 §12 warns about.
        logger.warning("head %s was answered by %s — the endpoint routed the name", head, routed)
    keep_prob, quality = _parse_answers(data)
    return HeadDecision(keep_prob=keep_prob, quality=quality, latency_ms=latency_ms)


def _load_labelled_shards(db) -> list[ShardSample]:
    """Human-labelled shards: a published or rejected shard that no scorer decided.

    `scoring_source` is set by `triage_candidate` (`similarity` / `llm` / `trusted`) and by
    agent adjudication (`agent`); a decided shard with no source was decided by a person in
    the review queue. That is the label PRD-45 §6 asks for — "every shard whose outcome is a
    human action". The first version accepted only `origin=agent:eval-sample`, a corpus the
    deployed store does not have (0 rows on 2026-09-23, beside 147 human-decided shards).
    """
    from sqlalchemy import or_, select
    from app.models import MemoryShard

    stmt = select(MemoryShard).where(
        MemoryShard.status.in_(("published", "rejected")),
        or_(MemoryShard.scoring_source.is_(None), MemoryShard.scoring_source == ""),
        MemoryShard.text.isnot(None),
    )
    rows = list(db.scalars(stmt))
    samples = []
    for r in rows:
        samples.append(ShardSample(
            shard_id=r.id,
            text=r.text or "",
            label_keep=(r.status == "published"),
            chat_judge_keep=None,
            chat_judge_quality=None,
            human_published=(r.status == "published"),
        ))
    return samples


def _load_scored_shards(db) -> list[ShardSample]:
    """Shards the chat judge already decided (scoring_source = llm/agent).

    The stored outcome (status) is the label: published = keep, rejected = reject.
    ``auto_confidence`` is the quality the chat judge assigned.
    """
    from sqlalchemy import select
    from app.models import MemoryShard

    stmt = select(MemoryShard).where(
        MemoryShard.scoring_source.in_(("llm", "agent")),
        MemoryShard.status.in_(("published", "rejected")),
        # Exclude eval-samples — those are the human-labelled corpus, not the judge's.
        MemoryShard.origin != _SAMPLE_ORIGIN,
    )
    rows = list(db.scalars(stmt))
    samples = []
    for r in rows:
        samples.append(ShardSample(
            shard_id=r.id,
            text=r.text or "",
            label_keep=(r.status == "published"),
            chat_judge_keep=None,
            chat_judge_quality=float(r.auto_confidence) if r.auto_confidence is not None else None,
            human_published=False,
        ))
    return samples


def _load_judged_shards(db) -> list[ShardSample]:
    """Shards with a stored review_judge_verdict (the chat judge's groundedness pass)."""
    from sqlalchemy import select
    from app.models import MemoryShard

    stmt = select(MemoryShard).where(
        MemoryShard.review_judge_verdict.isnot(None),
        MemoryShard.text.isnot(None),
    )
    rows = list(db.scalars(stmt))
    samples = []
    for r in rows:
        verdict = r.review_judge_verdict or {}
        # The review judge answers {grounded, ready}, not {keep, quality}.
        # For agreement, we use `ready` as the keep analogue — a shard the review
        # judge says is ready to publish is the same direction as keep.
        chat_keep = verdict.get("ready") if isinstance(verdict, dict) else None
        samples.append(ShardSample(
            shard_id=r.id,
            text=r.text or "",
            label_keep=None,
            chat_judge_keep=bool(chat_keep) if chat_keep is not None else None,
            chat_judge_quality=None,
            human_published=False,
        ))
    return samples


def _roc_auc(labels: list[bool], scores: list[float]) -> float | None:
    """Trapezoidal ROC-AUC. None when the corpus is degenerate (all one class)."""
    if len(labels) < 2:
        return None
    pos = sum(1 for l in labels if l)
    neg = len(labels) - pos
    if pos == 0 or neg == 0:
        return None
    paired = sorted(zip(scores, labels), key=lambda x: -x[0])
    tp = 0
    fp = 0
    auc = 0.0
    prev_fpr = 0.0
    prev_tpr = 0.0
    for _score, label in paired:
        if label:
            tp += 1
        else:
            fp += 1
        tpr = tp / pos
        fpr = fp / neg
        auc += (fpr - prev_fpr) * (tpr + prev_tpr) / 2.0
        prev_fpr = fpr
        prev_tpr = tpr
    return round(auc, 4)


def _cohens_kappa(a: list[bool], b: list[bool]) -> float | None:
    """Agreement corrected for chance. None when either rater is constant."""
    if len(a) != len(b) or len(a) < 2:
        return None
    n = len(a)
    agree = sum(1 for x, y in zip(a, b) if x == y) / n
    p1 = sum(a) / n
    p2 = sum(b) / n
    pe = p1 * p2 + (1 - p1) * (1 - p2)
    if pe >= 1.0:
        return None
    return round((agree - pe) / (1.0 - pe), 4)


def _keep_threshold_at_fpr(labels: list[bool], scores: list[float],
                           max_fpr: float) -> tuple[float | None, float | None, float | None]:
    """Find the keep threshold where false-accept rate ≤ max_fpr.

    Returns (threshold, abstain_low, abstain_high) or (None, None, None) when the
    corpus is too small. The abstain band is the gap between the keep threshold and
    the reject threshold (where false-reject rate ≤ max_fpr).
    """
    if len(labels) < 10:
        return None, None, None
    pos_scores = sorted(s for s, l in zip(scores, labels) if l)
    neg_scores = sorted(s for s, l in zip(scores, labels) if not l)
    if not pos_scores or not neg_scores:
        return None, None, None

    # Keep threshold: the lowest score where ≤ max_fpr of negatives score above it.
    max_false_accepts = max(1, int(max_fpr * len(neg_scores)))
    # Sort negatives descending; the threshold is at position max_false_accepts.
    neg_desc = sorted(neg_scores, reverse=True)
    if max_false_accepts >= len(neg_desc):
        threshold = min(neg_scores) - 0.001
    else:
        threshold = neg_desc[max_false_accepts]

    # Reject threshold: the highest score where ≤ max_fpr of positives score below it.
    max_false_rejects = max(1, int(max_fpr * len(pos_scores)))
    pos_asc = sorted(pos_scores)
    if max_false_rejects >= len(pos_asc):
        reject_thr = max(pos_scores) + 0.001
    else:
        reject_thr = pos_asc[max_false_rejects]

    abstain_low = min(threshold, reject_thr)
    abstain_high = max(threshold, reject_thr)
    return round(threshold, 4), round(abstain_low, 4), round(abstain_high, 4)


def _quality_at_precision(labels_keep: list[bool], qualities: list[float],
                          min_precision: float) -> float | None:
    """The quality level at which precision on 'human published' crosses min_precision.

    Scans quality thresholds from high to low; returns the first where precision
    (fraction of kept shards among those above the threshold) ≥ min_precision.
    """
    if not labels_keep or len(labels_keep) < 5:
        return None
    thresholds = sorted(set(qualities), reverse=True)
    for thr in thresholds:
        above = [l for l, q in zip(labels_keep, qualities) if q >= thr]
        if len(above) < 3:
            continue
        precision = sum(above) / len(above)
        if precision >= min_precision:
            return round(thr, 4)
    return None


def _run_head(endpoint: str, head: str, samples: list[ShardSample],
              client: httpx.Client, *, api_key: str = "") -> HeadReport:
    """Run one head over every sample and compute metrics."""
    report = HeadReport(head=head)
    latencies: list[float] = []

    labelled_labels: list[bool] = []
    labelled_scores: list[float] = []
    human_pub_labels: list[bool] = []
    human_pub_qualities: list[float] = []
    judged_decider: list[bool] = []
    judged_chat: list[bool] = []

    for s in samples:
        if not s.text.strip():
            continue
        try:
            decision = _decide(endpoint, head, s.text, client, api_key=api_key)
        except Exception as e:
            logger.warning("head %s: decider call failed on shard %s: %s", head, s.shard_id, e)
            continue

        report.decisions.append(decision)
        latencies.append(decision.latency_ms)

        # Labelled corpus (human keep/reject).
        if s.label_keep is not None:
            report.n_labelled += 1
            labelled_labels.append(s.label_keep)
            labelled_scores.append(decision.keep_prob)
            if s.human_published:
                human_pub_labels.append(True)
                human_pub_qualities.append(decision.quality)
            else:
                human_pub_labels.append(False)
                human_pub_qualities.append(decision.quality)

        # Judged corpus (chat judge verdict).
        if s.chat_judge_keep is not None:
            report.n_judged += 1
            judged_decider.append(decision.keep_prob >= 0.5)
            judged_chat.append(s.chat_judge_keep)

    # ROC-AUC on labelled corpus.
    if report.n_labelled >= 2:
        report.auc = _roc_auc(labelled_labels, labelled_scores)

    # Cohen's kappa on judged corpus.
    if judged_decider and judged_chat:
        report.kappa = _cohens_kappa(judged_decider, judged_chat)

    # Keep threshold at ≤ 2% false-accept.
    if report.n_labelled >= 10:
        thr, low, high = _keep_threshold_at_fpr(
            labelled_labels, labelled_scores, _FALSE_ACCEPT_MAX)
        report.keep_threshold = thr
        report.abstain_low = low
        report.abstain_high = high

    # Quality at 90% precision on human-published.
    if human_pub_labels:
        report.quality_at_90_precision = _quality_at_precision(
            human_pub_labels, human_pub_qualities, _QUALITY_PRECISION_MIN)

    # Latency.
    if latencies:
        report.latency_p50_ms = round(statistics.median(latencies), 1)
        sorted_lat = sorted(latencies)
        p95_idx = max(0, int(len(sorted_lat) * 0.95) - 1)
        report.latency_p95_ms = round(sorted_lat[p95_idx], 1)

    # Pass bars.
    if report.auc is not None and report.auc >= _AUC_PASS and report.n_labelled >= _MIN_LABELLED:
        report.pass_keep = True
    if report.quality_at_90_precision is not None:
        report.pass_quality = True

    return report


def _load_id_set(path: str) -> set[str]:
    """Shard ids from a text file (one per line) or JSON list / {holdout_ids: [...]}."""
    raw = Path(path).read_text().strip()
    if not raw:
        return set()
    if raw[0] in "[{":
        data = json.loads(raw)
        if isinstance(data, dict):
            data = data.get("holdout_ids") or data.get("ids") or []
        return {str(x) for x in data}
    return {ln.strip() for ln in raw.splitlines() if ln.strip() and not ln.startswith("#")}


def _filter_samples(samples: list[ShardSample], ids: set[str]) -> list[ShardSample]:
    """Keep only samples whose shard_id is in `ids`. Empty ids → empty result, not the full set."""
    return [s for s in samples if s.shard_id in ids]


def _get_session():
    """Bootstrap a DB session the same way the CLI does."""
    from app.db import SessionLocal
    return SessionLocal()


def _format_report(reports: list[HeadReport], *, n_labelled: int, n_scored: int,
                   n_judged: int) -> str:
    """Human-readable calibration report."""
    lines = []
    lines.append(f"# Decider Calibration Report")
    lines.append(f"")
    lines.append(f"Corpus: {n_labelled} labelled, {n_scored} auto-scored, {n_judged} judged shards")
    lines.append(f"Pass bar: AUC ≥ {_AUC_PASS} on ≥ {_MIN_LABELLED} labelled shards")
    lines.append(f"")

    any_pass = False
    for r in reports:
        status = "PASS" if r.pass_keep else "FAIL"
        if r.pass_keep:
            any_pass = True
        lines.append(f"## Head: {r.head} [{status}]")
        lines.append(f"")
        lines.append(f"| Metric | Value |")
        lines.append(f"|---|---|")
        lines.append(f"| Labelled shards | {r.n_labelled} |")
        lines.append(f"| Judged shards | {r.n_judged} |")
        lines.append(f"| ROC-AUC (keep) | {r.auc if r.auc is not None else '—'} |")
        lines.append(f"| Cohen's κ (vs chat judge) | {r.kappa if r.kappa is not None else '—'} |")
        lines.append(f"| Keep threshold (≤2% FA) | {r.keep_threshold if r.keep_threshold is not None else '—'} |")
        lines.append(f"| Abstain band | [{r.abstain_low}, {r.abstain_high}] |" if r.abstain_low is not None else "| Abstain band | — |")
        lines.append(f"| Quality @ 90% precision | {r.quality_at_90_precision if r.quality_at_90_precision is not None else '—'} |")
        lines.append(f"| Latency p50 | {r.latency_p50_ms} ms |")
        lines.append(f"| Latency p95 | {r.latency_p95_ms} ms |")
        lines.append(f"| Pass keep | {'✓' if r.pass_keep else '✗'} |")
        lines.append(f"| Pass quality | {'✓' if r.pass_quality else '✗'} |")
        lines.append(f"")

    if not any_pass:
        lines.append("**No head clears the pass bar.** The decider is not wired to adjudication.")
        lines.append("S3 does not ship; S1, S2 and S4 still do (a decider type with no calibrated")
        lines.append("consumer is still the right shape).")
    else:
        best = max((r for r in reports if r.pass_keep), key=lambda r: r.auc or 0)
        lines.append(f"**Best head: `{best.head}`** (AUC {best.auc}, {best.n_labelled} labelled shards)")

    return "\n".join(lines)


def _report_dict(reports: list[HeadReport], *, n_labelled: int, n_scored: int,
                 n_judged: int) -> dict:
    """Machine-readable calibration report."""
    return {
        "corpus": {
            "labelled": n_labelled,
            "auto_scored": n_scored,
            "judged": n_judged,
        },
        "pass_bar": {
            "auc_min": _AUC_PASS,
            "min_labelled": _MIN_LABELLED,
            "false_accept_max": _FALSE_ACCEPT_MAX,
            "quality_precision_min": _QUALITY_PRECISION_MIN,
        },
        "heads": [
            {
                "head": r.head,
                "n_labelled": r.n_labelled,
                "n_judged": r.n_judged,
                "auc": r.auc,
                "kappa": r.kappa,
                "keep_threshold": r.keep_threshold,
                "abstain_low": r.abstain_low,
                "abstain_high": r.abstain_high,
                "quality_at_90_precision": r.quality_at_90_precision,
                "latency_p50_ms": r.latency_p50_ms,
                "latency_p95_ms": r.latency_p95_ms,
                "pass_keep": r.pass_keep,
                "pass_quality": r.pass_quality,
            }
            for r in reports
        ],
        "any_pass": any(r.pass_keep for r in reports),
    }


def _format_review_report(reports: list[ReviewReport], *, n_samples: int,
                          choice_min: float) -> str:
    lines = [
        "# Decider Review-Pass Calibration Report",
        "",
        f"Corpus: {n_samples} shards with resolvable `contradicts` labels",
        f"Applied floor while scoring: DECIDER_CHOICE_MIN = {choice_min}",
        "",
    ]
    for r in reports:
        status = "MEASURED" if r.measured else "UNMEASURED"
        lines.append(f"## Head: {r.head} [{status}]")
        lines.append("")
        lines.append("| Metric | Value |")
        lines.append("|---|---|")
        lines.append(f"| Labelled shards | {r.n_labelled} |")
        lines.append(f"| Choice accuracy @ {choice_min} | {r.choice_accuracy if r.choice_accuracy is not None else '—'} |")
        lines.append(
            f"| Suggested CHOICE_MIN @ 90% precision | "
            f"{r.choice_min_at_90_precision if r.choice_min_at_90_precision is not None else '—'} |"
        )
        lines.append(f"| Latency p50 | {r.latency_p50_ms} ms |")
        lines.append(f"| Latency p95 | {r.latency_p95_ms} ms |")
        lines.append("")
    if not any(r.measured for r in reports):
        lines.append(
            "**No head produced a measured `DECIDER_CHOICE_MIN`.** "
            "Either the corpus is too small, labels are missing, or the endpoint was unreachable."
        )
    return "\n".join(lines)


def _review_report_dict(reports: list[ReviewReport], *, n_samples: int,
                        choice_min: float) -> dict:
    return {
        "mode": "review-pass",
        "corpus": {"conflict_labelled": n_samples},
        "choice_min_applied": choice_min,
        "heads": [
            {
                "head": r.head,
                "n_labelled": r.n_labelled,
                "choice_accuracy": r.choice_accuracy,
                "choice_min_at_90_precision": r.choice_min_at_90_precision,
                "latency_p50_ms": r.latency_p50_ms,
                "latency_p95_ms": r.latency_p95_ms,
                "measured": r.measured,
            }
            for r in reports
        ],
        "any_measured": any(r.measured for r in reports),
    }


# ---- GRPH-P105 S0: per-job calibration (grill grading, delegation tier) ---------------------

#: The bar for each job. P105 D6 names the measure, not the number, so the numbers live here
#: where a person reads them and a test pins them. Grill: agreement with the incumbent chat
#: grader on the outcome and on the citation, over decided (non-abstained) dimensions, and the
#: G1 latency (p95 under one second). Tier: ROC-AUC on the cheap first attempt's sign-off.
_GRILL_AGREEMENT_MIN = 0.90
_GRILL_MIN_ROWS = 60
_GRILL_P95_MAX_MS = 1000.0
_TIER_AUC_PASS = 0.70
_TIER_MIN_ROWS = 200
_TIER_ERROR_MAX = 0.10
_TIER_HOLDOUT_DAYS = 30
#: Incumbent graders that are not a model's judgement: a stub-graded dimension means "an answer
#: was recorded", and "author" is an explicit deferral. Neither is a label for a head to match.
_NOT_A_GRADER = {"", "stub", "author", "unknown"}
_OUTCOMES = ("resolved", "deferred", "unanswered")


@dataclass
class JobRow:
    """One labelled row of a job's corpus, in the request shape the job sends."""
    key: str
    state: dict  # exactly the request's `state`, built by the job's own state builder
    questions: dict  # exactly the request's `questions`, serialised as the decider client does
    label: object
    when: object = None  # tier only: the attempt's derived_at (naive UTC)
    history: list | None = None  # grill only: the transcript the verdicts were graded from


def _wire_questions(questions: list) -> dict:
    """The job's `Question` list as the System One client puts it on the wire — the same
    function, so the script cannot serialise a question differently from production."""
    from app.providers import systemone

    return systemone._build_body("", None, questions)["questions"]


def _job_request_body(head: str, row: JobRow) -> dict:
    return {"model": head, "state": row.state, "questions": row.questions}


@dataclass
class JobReport:
    """Calibration result for one head on one job."""
    job: str
    head: str
    n_rows: int = 0
    n_failed: int = 0
    metrics: dict = field(default_factory=dict)
    accept_threshold: float | None = None
    reject_threshold: float | None = None
    abstain_low: float | None = None
    abstain_high: float | None = None
    latency_p50_ms: float = 0.0
    latency_p95_ms: float = 0.0
    passed: bool = False
    cheap_adapter_model: str | None = None  # tier only (D4)
    fail_reasons: list[str] = field(default_factory=list)


def _naive_utc(dt):
    from datetime import timezone
    if dt is None:
        return None
    return dt.astimezone(timezone.utc).replace(tzinfo=None) if dt.tzinfo else dt


def _latency_stats(latencies: list[float]) -> tuple[float, float]:
    if not latencies:
        return 0.0, 0.0
    ordered = sorted(latencies)
    p95 = ordered[max(0, int(len(ordered) * 0.95) - 1)]
    return round(statistics.median(ordered), 1), round(p95, 1)


def _floor_at_agreement(correct: list[bool], confs: list[float], min_agreement: float,
                        min_n: int = 10) -> float | None:
    """The lowest confidence floor at which agreement among answers at or above it holds."""
    best = None
    for thr in sorted(set(confs), reverse=True):
        hit = [c for c, f in zip(correct, confs) if f >= thr]
        if len(hit) >= min_n and sum(hit) / len(hit) >= min_agreement:
            best = thr
    return round(best, 4) if best is not None else None


# -- grill ----------------------------------------------------------------------------------

def _grill_request_body(head: str, row: JobRow) -> dict:
    return _job_request_body(head, row)


def _grill_note(answers: list[str], idx: int) -> str:
    """D2: the verdict's note is not generated — "settled by answer N" + the first sentence."""
    first = answers[idx - 1].strip().split(". ")[0].strip()
    return f"settled by answer {idx}: {first}"


def _load_grill_rows(db, *, project_id: str | None = None) -> list[JobRow]:
    """One row per PRD graded by a model: the transcript its verdicts were graded from, and
    each dimension's stored outcome and cited answer as the label."""
    from sqlalchemy import select
    from app.models import GrillDimension, GrillTurn, Prd
    from app.services import prds as prds_svc

    dims_by_prd: dict[str, list] = {}
    for d in db.scalars(select(GrillDimension)):
        if (d.graded_by or "") in _NOT_A_GRADER:
            continue
        dims_by_prd.setdefault(d.prd_id, []).append(d)
    rows: list[JobRow] = []
    for prd_id, dims in sorted(dims_by_prd.items()):
        prd = db.get(Prd, prd_id)
        if prd is None or (project_id and prd.project_id != project_id):
            continue
        graded_at = max((_naive_utc(d.updated_at) for d in dims if d.updated_at), default=None)
        turns = sorted(db.scalars(select(GrillTurn).where(GrillTurn.prd_id == prd_id)),
                       key=lambda t: t.seq)
        if graded_at is not None:
            # A minute of slack: the answer turn and the verdict it triggers are written in
            # the same request, so their timestamps are not ordered to the microsecond.
            cutoff = graded_at + timedelta(seconds=60)
            turns = [t for t in turns if _naive_utc(t.created_at) is None
                     or _naive_utc(t.created_at) <= cutoff]
        history = [{"role": t.role, "text": t.text} for t in turns]
        answer_seqs = [t.seq for t in turns if t.role == "user" and (t.text or "").strip()]
        answers = prds_svc._numbered_answers(history)
        if not answer_seqs:
            continue  # the incumbent returns None with nothing citable
        by_dim = {d.dimension: d for d in dims}
        outcomes, cited = {}, {}
        for name in prds_svc.DIMENSIONS:
            d = by_dim.get(name)
            outcomes[name] = d.outcome if d is not None and d.outcome in _OUTCOMES else "unanswered"
            cited[name] = (answer_seqs.index(d.turn_seq) + 1
                           if d is not None and d.turn_seq in answer_seqs
                           and outcomes[name] != "unanswered" else None)
        rows.append(JobRow(
            key=prd_id,
            # The job's own builders (`_decider_grill_verdicts`), so the measured request is
            # the request `answer_grill` sends.
            state=prds_svc._grill_decider_state(prd, answers),
            questions=_wire_questions(prds_svc._grill_decider_questions(len(answers))),
            label={"outcomes": outcomes, "answers": cited},
            history=history,
        ))
    return rows


def _regrade_grill(db, rows: list[JobRow]) -> dict:
    """D6: re-grade each corpus PRD with the current chat grader on the transcript cut at the
    stored verdicts, and score it against the stored verdicts exactly as a head is scored.
    Nothing is written: the PRD and its grill are only read, and the session is rolled back.
    A PRD the grader returns no verdict for is listed in `not_regraded` and is out of both
    sides of the comparison."""
    from app.models import Prd
    from app.services import prds as prds_svc

    labels: dict[str, dict] = {}
    not_regraded: list[str] = []
    outcome_ok: list[bool] = []
    cite_ok: list[bool] = []
    for row in rows:
        prd = db.get(Prd, row.key)
        verdicts = None
        if prd is not None:
            try:
                verdicts = prds_svc._classify_dimensions(db, prd, row.history or [])
            except Exception as e:  # noqa: BLE001 — an unusable grader is counted, not hidden
                logger.warning("grill re-grade failed on %s: %s", row.key, e)
        if not verdicts:
            not_regraded.append(row.key)
            continue
        outcomes, cited = {}, {}
        for name in prds_svc.DIMENSIONS:
            v = verdicts.get(name) or {}
            oc = v.get("outcome") if v.get("outcome") in _OUTCOMES else "unanswered"
            outcomes[name] = oc
            cited[name] = v.get("answered_by") if oc != "unanswered" else None
            l_out = row.label["outcomes"][name]
            l_ans = row.label["answers"][name]
            ok_out = oc == l_out
            outcome_ok.append(ok_out)
            if l_out != "unanswered" and l_ans is not None:
                cite_ok.append(ok_out and cited[name] == l_ans)
        labels[row.key] = {"outcomes": outcomes, "answers": cited}
    db.rollback()  # the re-grade reads; whatever a grader left pending is not kept
    return {
        "keys": set(labels), "not_regraded": not_regraded,
        "outcome_agreement": round(sum(outcome_ok) / len(outcome_ok), 4) if outcome_ok else None,
        "citation_agreement": round(sum(cite_ok) / len(cite_ok), 4) if cite_ok else None,
    }


def _parse_grill_answers(data: dict, n_answers: int) -> dict:
    """`{dimension: (outcome, answer|None, confidence)}`. A dimension the reply did not answer
    raises: a verdict nobody gave must not be counted as agreement."""
    from app.services import prds as prds_svc

    answers = data.get("answers")
    if not isinstance(answers, dict):
        raise ValueError(f"no answers in reply: {str(data)[:120]}")
    out = {}
    for name in prds_svc.DIMENSIONS:
        # The keys `_grill_decider_questions` asks and `_decider_grill_verdicts` reads.
        oc = answers.get(f"outcome_{name}") or {}
        outcome = oc.get("choice")
        if outcome not in _OUTCOMES:
            raise ValueError(f"outcome_{name} is not an outcome choice: {oc}")
        confs = [oc.get("confidence")]
        cited = None
        if n_answers and outcome != "unanswered":
            ac = answers.get(f"answer_{name}") or {}
            try:
                cited = int(ac.get("choice"))
            except (TypeError, ValueError):
                raise ValueError(f"answer_{name} is not a choice: {ac}") from None
            confs.append(ac.get("confidence"))
        nums = [float(c) for c in confs if isinstance(c, (int, float)) and not isinstance(c, bool)]
        out[name] = (outcome, cited, min(nums) if nums else 1.0)
    return out


def _post_job(endpoint: str, body: dict, client: httpx.Client, api_key: str) -> tuple[dict, float]:
    headers: dict[str, str] = {"Content-Type": "application/json"}
    if api_key:
        headers["Authorization"] = f"Bearer {api_key}"
    t0 = time.perf_counter()
    r = client.post(f"{endpoint}/v1/systemone", json=body, headers=headers, timeout=30.0)
    latency_ms = (time.perf_counter() - t0) * 1000.0
    r.raise_for_status()
    data = r.json()
    routed = (data.get("routing") or {}).get("model") if isinstance(data.get("routing"), dict) else None
    if routed and routed != body["model"]:
        logger.warning("head %s was answered by %s — the endpoint routed the name",
                       body["model"], routed)
    return data, latency_ms


def _run_grill_head(endpoint: str, head: str, rows: list[JobRow], client: httpx.Client,
                    *, api_key: str = "", regrade: dict | None = None) -> JobReport:
    rep = JobReport(job="grill", head=head)
    if regrade is not None:
        # Both sides are compared over the PRDs the chat grader could re-grade.
        rows = [r for r in rows if r.key in regrade["keys"]]
    latencies: list[float] = []
    correct: list[bool] = []       # outcome AND (when a citation applies) the citation
    confs: list[float] = []
    outcome_ok: list[bool] = []
    cite_ok: list[bool] = []
    for row in rows:
        n_answers = len(row.state.get("author_answers") or {})
        try:
            data, ms = _post_job(endpoint, _grill_request_body(head, row), client, api_key)
            pred = _parse_grill_answers(data, n_answers)
        except Exception as e:  # noqa: BLE001 — a failed row is counted, not hidden
            logger.warning("head %s: grill call failed on %s: %s", head, row.key, e)
            rep.n_failed += 1
            continue
        latencies.append(ms)
        rep.n_rows += 1
        for name, (p_out, p_ans, conf) in pred.items():
            l_out = row.label["outcomes"][name]
            l_ans = row.label["answers"][name]
            ok_out = p_out == l_out
            ok = ok_out
            outcome_ok.append(ok_out)
            if l_out != "unanswered" and l_ans is not None:
                ok_cite = ok_out and p_ans == l_ans
                cite_ok.append(ok_cite)
                ok = ok_cite
            correct.append(ok)
            confs.append(conf)

    rep.latency_p50_ms, rep.latency_p95_ms = _latency_stats(latencies)
    n_items = len(correct)
    rep.metrics = {
        "dimension_verdicts": n_items,
        "outcome_agreement": round(sum(outcome_ok) / len(outcome_ok), 4) if outcome_ok else None,
        "citation_agreement": round(sum(cite_ok) / len(cite_ok), 4) if cite_ok else None,
    }
    bar_out = bar_cite = _GRILL_AGREEMENT_MIN
    if regrade is not None:
        rep.metrics["regrade_outcome_agreement"] = regrade["outcome_agreement"]
        rep.metrics["regrade_citation_agreement"] = regrade["citation_agreement"]
        rep.metrics["regrade_rows"] = len(regrade["keys"])
        rep.metrics["not_regraded"] = len(regrade["not_regraded"])
        bar_out = regrade["outcome_agreement"] if regrade["outcome_agreement"] is not None else 1.0
        bar_cite = regrade["citation_agreement"] if regrade["citation_agreement"] is not None else 1.0
    thr = _floor_at_agreement(correct, confs, min(bar_out, bar_cite))
    rep.accept_threshold = thr
    rep.reject_threshold = None  # a choice answer has no "reject" side: below accept it abstains
    if thr is not None:
        rep.abstain_low, rep.abstain_high = 0.0, thr
        decided = [c for c, f in zip(correct, confs) if f >= thr]
        rep.metrics["coverage"] = round(len(decided) / n_items, 4)
        rep.metrics["agreement_at_accept"] = round(sum(decided) / len(decided), 4)
    why = rep.fail_reasons
    if n_items < _GRILL_MIN_ROWS:
        why.append(f"only {n_items} dimension verdicts (< {_GRILL_MIN_ROWS})")
    got_out, got_cite = rep.metrics["outcome_agreement"], rep.metrics["citation_agreement"]
    if got_out is None or got_out < bar_out:
        why.append(f"outcome agreement {got_out} below the re-grade's {bar_out}"
                   if regrade is not None else f"outcome agreement below {_GRILL_AGREEMENT_MIN}")
    if got_cite is not None and got_cite < bar_cite:
        why.append(f"citation agreement {got_cite} below the re-grade's {bar_cite}"
                   if regrade is not None else f"citation agreement below {_GRILL_AGREEMENT_MIN}")
    if thr is None:
        why.append("no confidence floor reaches the agreement bar")
    if rep.latency_p95_ms >= _GRILL_P95_MAX_MS:
        why.append(f"p95 latency {rep.latency_p95_ms} ms (>= {_GRILL_P95_MAX_MS})")
    rep.passed = not why
    return rep


# -- tier -----------------------------------------------------------------------------------

def _tier_questions() -> dict:
    """`delegation._tier_questions()` on the wire — the question the tier job asks."""
    from app.services import delegation as delegation_svc

    return _wire_questions(delegation_svc._tier_questions())


def _tier_state(item, db=None, *, lane: str | None = None) -> dict:
    """D3's state: the item as stored — title, description, touchpoints, task class, lane,
    size band and effort. Nothing averaged, nothing from an earlier estimate."""
    from app.services import delegation as delegation_svc
    from app.services import harness

    return {
        "title": item.title or "",
        "description": item.description or "",
        "touchpoints": list(item.touchpoints or []),
        "task_class": harness.task_class(item, db),
        "lane": lane or delegation_svc.lane_for(item.touchpoints)["value"],
        "size_band": harness.size_band(item),
        "effort": int(item.effort or 0),
    }


def _tier_request_body(head: str, row: JobRow) -> dict:
    return _job_request_body(head, row)


def _tier_label_eligible(source: str | None, tier_requested: str | None) -> bool:
    """D3's bias rule. A cheap outcome is a label only from a holdout row or a row delegated
    before the decider was wired; a first delegation the decider decided never is one."""
    if tier_requested != "cheap":
        return False
    return (source or "") != "decider"


def _load_tier_rows(db, *, project_id: str | None = None,
                    scorer: bool = False) -> list[tuple[JobRow, dict]]:
    """First-attempt cheap rows with a finished outcome, labelled signed_off vs the rest.
    Returns `(row, meta)` so the report can split a held-out month and sum wall clock.

    `scorer=True` builds the tier scorer's state (GRPH-P107 D3): the head state plus kind,
    fidelity, tags, PRD and line membership, project, and the cheap model recorded on the
    attempt's own telemetry row — never the tier map's current entry. The cheap model is keyed
    `adapter_launched:model`, the way the tier map keys a cell (`harness:effective_model`) and
    so the way serving sends it (GRPH-2085); a row with no `adapter_launched` carries none."""
    from sqlalchemy import select
    from app.models import AttemptTelemetry, Item

    stmt = select(AttemptTelemetry).where(AttemptTelemetry.attempt_no == 1,
                                          AttemptTelemetry.outcome.is_not(None),
                                          AttemptTelemetry.item_id.is_not(None))
    if project_id:
        stmt = stmt.where(AttemptTelemetry.project_id == project_id)
    out: list[tuple[JobRow, dict]] = []
    questions = _tier_questions()
    for t in db.scalars(stmt.order_by(AttemptTelemetry.derived_at)):
        # The tier decider's basis lives in `tier_source` (GRPH-2016); `chosen_source` is the
        # model-resolution source and is read only as a fallback for a hand-labelled row.
        if not _tier_label_eligible(t.tier_source or t.chosen_source, t.tier_requested):
            continue
        item = db.get(Item, t.item_id)
        if item is None:
            continue
        state = _tier_state(item, db, lane=t.lane)
        if scorer:
            state.update({
                "kind": item.kind or "", "fidelity": item.fidelity or "",
                "tags": list(item.tags or []), "prd": bool(item.prd_id),
                "line": bool(item.line_id), "project": item.project_id or "",
                "cheap_model": _fit_cheap_model(t),
            })
        out.append((
            JobRow(key=t.id, state=state,
                   questions=questions, label=(t.outcome == "signed_off"),
                   when=_naive_utc(t.derived_at)),
            {"when": _naive_utc(t.derived_at), "wall_s": t.wall_seconds or 0},
        ))
    return out


def _fit_cheap_model(t) -> str:
    """A telemetry row's cheap model as the tier map keys a cell: `adapter:model`. The vendor
    is not the key — serving sends `harness:effective_model` (`delegation._cheap_models`), so a
    `vendor:model` feature would never fire. No launched adapter, no key."""
    adapter = (t.adapter_launched or "").strip()
    model = (t.model or "").strip()
    return f"{adapter}:{model}" if adapter and model else ""


def _cheap_adapter_models(db, project_id: str | None) -> list[str]:
    """Every `cheap` adapter:model cell of the fleet tier map, in the map's order."""
    from app.services import fleet_matrix

    out: list[str] = []
    for cell in fleet_matrix.payload(db, project_id).get("cells", []):
        if cell.get("tier") == "cheap" and cell.get("effective_model"):
            key = f"{cell['harness']}:{cell['effective_model']}"
            if key not in out:
                out.append(key)
    return out


def _cheap_adapter_model(db, project_id: str | None) -> str | None:
    """The fleet tier map's `cheap` adapter:model the run was measured against (D4)."""
    cells = _cheap_adapter_models(db, project_id)
    return cells[0] if cells else None


def _fit_cheap_pin(db, project_id: str | None, requested: str | None) -> tuple[str | None, str | None]:
    """The cheap adapter:model a fitted scorer is pinned to, or `(None, refusal)`.

    `--cheap-model` wins. Without it, a tier map with exactly one cheap cell pins that cell;
    with several the fit refuses and names them, because the scorer scores every item as if
    that one model builds it and must be the model the drain's `--tier cheap=` launches."""
    if requested:
        adapter, sep, model = requested.strip().partition(":")
        if not sep or not adapter or not model:
            return None, f"--cheap-model must be adapter:model, got {requested!r}"
        return requested.strip(), None
    cells = _cheap_adapter_models(db, project_id)
    if len(cells) > 1:
        return None, ("the tier map holds more than one cheap cell (" + ", ".join(cells)
                      + "); pass --cheap-model <adapter:model> naming the one the drain's "
                      "--tier cheap= launches")
    return (cells[0] if cells else None), None


def _run_tier_head(endpoint: str, head: str, rows: list[tuple[JobRow, dict]],
                   client: httpx.Client, *, api_key: str = "",
                   cheap_adapter_model: str | None = None) -> JobReport:
    rep = JobReport(job="tier", head=head, cheap_adapter_model=cheap_adapter_model)
    scored: list[tuple[float, bool, dict]] = []
    latencies: list[float] = []
    for row, meta in rows:
        try:
            data, ms = _post_job(endpoint, _tier_request_body(head, row), client, api_key)
            p = ((data.get("answers") or {}).get("first_attempt") or {}).get("noul")
            if not isinstance(p, (int, float)) or isinstance(p, bool):
                raise ValueError(f"first_attempt is not a noul: {str(data)[:120]}")
        except Exception as e:  # noqa: BLE001
            logger.warning("head %s: tier call failed on %s: %s", head, row.key, e)
            rep.n_failed += 1
            continue
        latencies.append(ms)
        scored.append((float(p), bool(row.label), meta))
    rep.n_rows = len(scored)
    rep.latency_p50_ms, rep.latency_p95_ms = _latency_stats(latencies)
    return _measure_tier(rep, scored, cheap_adapter_model)


def _measure_tier(rep: JobReport, scored: list[tuple[float, bool, dict]],
                  cheap_adapter_model: str | None) -> JobReport:
    """P105 D6's tier measure over `(score, label, meta)` triples, shared by a head run and a
    scorer fit."""
    # Held-out month: the newest 30 days are measured, the rest set the thresholds. With no
    # dated split possible the whole corpus does both, and the report says so.
    dated = [s for s in scored if s[2]["when"] is not None]
    cut = max((s[2]["when"] for s in dated), default=None)
    cut = cut - timedelta(days=_TIER_HOLDOUT_DAYS) if cut else None
    train = [s for s in scored if cut is not None and s[2]["when"] is not None and s[2]["when"] <= cut]
    test = [s for s in scored if cut is not None and s[2]["when"] is not None and s[2]["when"] > cut]
    held_out = bool(train) and bool(test)
    if not held_out:
        train = test = scored

    auc = _roc_auc([s[1] for s in test], [s[0] for s in test])
    _thr, low, high = _keep_threshold_at_fpr([s[1] for s in train], [s[0] for s in train],
                                             _TIER_ERROR_MAX)
    rep.accept_threshold, rep.reject_threshold = high, low
    rep.abstain_low, rep.abstain_high = low, high
    metrics: dict = {"n_labelled": len(scored), "held_out": held_out, "n_test": len(test),
                     "auc": auc,
                     "signed_off_rate": round(sum(1 for s in scored if s[1]) / len(scored), 4)
                     if scored else None}
    if low is not None:
        routed = [s for s in test if s[0] <= low]  # would ask `frontier` instead
        failed = [s for s in routed if not s[1]]
        metrics.update({
            "routed_to_frontier": len(routed),
            "cheap_failures_avoided": len(failed),
            "cheap_signed_off_forgone": len(routed) - len(failed),
            "wall_seconds_saved": sum(s[2]["wall_s"] for s in failed),
        })
    rep.metrics = metrics
    why = rep.fail_reasons
    if len(scored) < _TIER_MIN_ROWS:
        why.append(f"only {len(scored)} labelled first attempts (< {_TIER_MIN_ROWS})")
    if auc is None or auc < _TIER_AUC_PASS:
        why.append(f"AUC {auc} below {_TIER_AUC_PASS}")
    if low is None:
        why.append("no threshold pair could be measured")
    elif not (metrics["cheap_failures_avoided"] > metrics["cheap_signed_off_forgone"]):
        why.append("the reject threshold saves no more failed attempts than it forgoes sign-offs")
    if not cheap_adapter_model:
        why.append("the tier map has no cheap adapter:model to pin the measurement to")
    rep.passed = not why
    return rep


# -- tier scorer fit (GRPH-P107 S2, D4) -----------------------------------------------------

_SCORER_L2 = 1.0
_SCORER_ITERS = 100


def _fit_logistic(X, y, l2: float = _SCORER_L2):
    """L2-regularised logistic regression on standardised columns, by Newton steps. The
    intercept is not penalised. No random seed anywhere, so the same corpus gives the same
    numbers. Returns `(coefficients, intercept)` over the columns of `X`."""
    import numpy as np

    n, d = X.shape
    A = np.hstack([X, np.ones((n, 1))])
    w = np.zeros(d + 1)
    reg = np.eye(d + 1) * l2
    reg[d, d] = 0.0
    for _ in range(_SCORER_ITERS):
        z = np.clip(A @ w, -30, 30)
        p = 1.0 / (1.0 + np.exp(-z))
        grad = A.T @ (p - y) + reg @ w
        hess = (A * (p * (1 - p))[:, None]).T @ A + reg + np.eye(d + 1) * 1e-9
        step = np.linalg.solve(hess, grad)
        w = w - step
        if float(np.max(np.abs(step))) < 1e-8:
            break
    return w[:d], float(w[d])


def _fit_scorer(rows: list[JobRow], *, l2: float = _SCORER_L2) -> dict:
    """Fit a scorer over labelled rows, in the stored shape `providers.tier_scorer.score`
    reads. A feature with no variance in the fit set carries no signal and is left out."""
    import numpy as np
    from app.providers import tier_scorer

    feats = [tier_scorer.features(r.state) for r in rows]
    names = sorted({k for f in feats for k in f})
    X = np.array([[f.get(k, 0.0) for k in names] for f in feats], dtype=float)
    y = np.array([1.0 if r.label else 0.0 for r in rows])
    means = X.mean(axis=0)
    scales = X.std(axis=0)
    keep = [i for i in range(len(names)) if scales[i] > 1e-12]
    names = [names[i] for i in keep]
    Z = (X[:, keep] - means[keep]) / scales[keep]
    coefs, intercept = _fit_logistic(Z, y, l2)
    return {
        "feature_names": names,
        "means": {k: float(means[i]) for k, i in zip(names, keep)},
        "scales": {k: float(scales[i]) for k, i in zip(names, keep)},
        "coefficients": {k: float(c) for k, c in zip(names, coefs)},
        "intercept": float(intercept),
    }


def _fit_tier(db, *, ids: set[str], ids_hash: str, project_id: str | None = None,
              cheap_adapter_model: str | None = None, store: bool = True):
    """D4: fit on every labelled first attempt outside the frozen holdout (a first delegation
    the decider routed to `frontier` is never a label — `_tier_label_eligible`), measure on
    the holdout with P105 D6's tier measure, and store the scorer with its result. Returns
    `(report, scorer_name, scorer_dict)`. Never points a role at the scorer."""
    from datetime import datetime, timezone
    from app.models import TierScorer
    from app.providers import tier_scorer

    pairs = _load_tier_rows(db, project_id=project_id, scorer=True)
    fit_rows = [r for r, _ in pairs if r.key not in ids]
    held = [(r, m) for r, m in pairs if r.key in ids]
    rep = JobReport(job="tier", head="(unfitted)", cheap_adapter_model=cheap_adapter_model)
    if len({bool(r.label) for r in fit_rows}) < 2:
        rep.fail_reasons.append(f"{len(fit_rows)} fit rows do not hold both outcomes")
        return rep, None, None
    scorer = _fit_scorer(fit_rows)
    day = datetime.now(timezone.utc).strftime("%Y%m%d")
    name = tier_scorer.scorer_name(scorer["coefficients"], scorer["intercept"], day)
    rep.head = name
    scored = [(tier_scorer.score(scorer, r.state), bool(r.label), m) for r, m in held]
    rep.n_rows = len(scored)
    _measure_tier(rep, scored, cheap_adapter_model)
    when = [m["when"] for _, m in pairs if m["when"] is not None]
    scorer["name"] = name
    scorer["corpus"] = {
        "n_fit": len(fit_rows), "n_holdout": len(held), "holdout_ids_hash": ids_hash,
        "date_from": min(when).isoformat() if when else None,
        "date_to": max(when).isoformat() if when else None,
    }
    scorer["s0"] = _job_report_dict(rep)
    if store:
        db.merge(TierScorer(
            name=name, job=tier_scorer.JOB, feature_names=scorer["feature_names"],
            means=scorer["means"], scales=scorer["scales"],
            coefficients=scorer["coefficients"], intercept=scorer["intercept"],
            cheap_model=cheap_adapter_model or "", corpus=scorer["corpus"], s0=scorer["s0"]))
        db.commit()
    return rep, name, scorer


def _run_fit(args) -> int:
    """`--job tier --fit`: print the scorer name, held-out-month AUC, thresholds and abstain
    band, and store the scorer."""
    import hashlib

    if not args.shard_ids_file:
        print("--fit needs --shard-ids-file: the frozen tier holdout the fit must stay out of.")
        return 2
    ids = _load_id_set(args.shard_ids_file)
    ids_hash = hashlib.sha256(Path(args.shard_ids_file).read_bytes()).hexdigest()[:16]
    db = _get_session()
    try:
        cheap, refusal = _fit_cheap_pin(db, getattr(args, "project", None),
                                        getattr(args, "cheap_model", None))
        if refusal:
            print(f"Not fitted, nothing stored: {refusal}")
            return 2
        rep, name, scorer = _fit_tier(db, ids=ids, ids_hash=ids_hash, project_id=args.project,
                                      cheap_adapter_model=cheap)
    finally:
        db.close()
    if name is None:
        print(f"Not fitted: {'; '.join(rep.fail_reasons)}")
        return 1
    top = sorted(scorer["coefficients"].items(), key=lambda kv: -abs(kv[1]))[:5]
    if args.json:
        print(json.dumps({"scorer": name, "stored": True, "pass": rep.passed,
                          "auc": rep.metrics.get("auc"),
                          "accept_threshold": rep.accept_threshold,
                          "reject_threshold": rep.reject_threshold,
                          "abstain_band": [rep.abstain_low, rep.abstain_high],
                          "corpus": scorer["corpus"], "top_coefficients": dict(top),
                          "fail_reasons": rep.fail_reasons}, indent=2))
    else:
        print(f"Scorer: {name}\nStored in tier_scorers (not wired to any role).\n")
        print(_format_job_report(rep))
        print("\nLargest coefficients: " + ", ".join(f"{k}={v:+.3f}" for k, v in top))
    return 0


# -- shared output --------------------------------------------------------------------------

def _export_line(row: JobRow) -> dict:
    """`state` and `questions` are the request's own; `key` (PRD id or attempt id) and, for
    tier, `when` let a teacher keep a held-out set or month out of training."""
    line = {"key": row.key, "state": row.state, "questions": row.questions, "label": row.label}
    if row.when is not None:
        line["when"] = row.when.isoformat()
    return line


def _write_export(path: str, rows: list[JobRow]) -> int:
    """One line per labelled row — see `_export_line`.

    Never `sort_keys`: the System One server serialises `state` in the order its keys arrive
    and truncates from the end at the head's `max_len`, so a head must be taught on the key
    order the job's request builder produces, not an alphabetical one (GRPH-2046)."""
    with open(path, "w", encoding="utf-8") as fh:
        for row in rows:
            fh.write(json.dumps(_export_line(row)) + "\n")
    return len(rows)


def _job_report_dict(rep: JobReport) -> dict:
    return {
        "job": rep.job, "head": rep.head, "n_rows": rep.n_rows, "n_failed": rep.n_failed,
        "metrics": rep.metrics,
        "accept_threshold": rep.accept_threshold, "reject_threshold": rep.reject_threshold,
        "abstain_band": [rep.abstain_low, rep.abstain_high],
        "latency_p50_ms": rep.latency_p50_ms, "latency_p95_ms": rep.latency_p95_ms,
        "pass": rep.passed, "wired": rep.passed,
        "cheap_adapter_model": rep.cheap_adapter_model,
        "fail_reasons": rep.fail_reasons,
    }


def _format_job_report(rep: JobReport) -> str:
    lines = [f"## {rep.job} head: {rep.head} [{'PASS' if rep.passed else 'FAIL'}]", "",
             "| Metric | Value |", "|---|---|", f"| Rows | {rep.n_rows} ({rep.n_failed} failed) |"]
    for k, v in rep.metrics.items():
        lines.append(f"| {k} | {v} |")
    lines += [f"| Accept threshold | {rep.accept_threshold} |",
              f"| Reject threshold | {rep.reject_threshold} |",
              f"| Abstain band | [{rep.abstain_low}, {rep.abstain_high}] |"]
    if rep.job == "tier":
        lines.append(f"| Cheap adapter:model | {rep.cheap_adapter_model} |")
    lines += [f"| Latency p50 | {rep.latency_p50_ms} ms |", f"| Latency p95 | {rep.latency_p95_ms} ms |", ""]
    if rep.passed:
        lines.append(f"`{rep.head}` clears the {rep.job} bar.")
    else:
        lines.append(f"**Not wired:** {'; '.join(rep.fail_reasons)}")
    return "\n".join(lines)


def _run_job(args, heads: list[str], client: httpx.Client) -> int:
    """`--job grill|tier`: load the corpus, optionally export it, measure every head."""
    db = _get_session()
    try:
        cheap = None
        if args.job == "grill":
            rows = _load_grill_rows(db, project_id=args.project)
            plain = rows
        else:
            tier_rows = _load_tier_rows(db, project_id=args.project)
            plain = [r for r, _ in tier_rows]
            cheap = getattr(args, "cheap_model", None) or _cheap_adapter_model(db, args.project)
    finally:
        db.close()
    if getattr(args, "shard_ids_file", None):
        # A frozen holdout: only these PRD ids (grill) or attempt ids (tier) are measured.
        want = _load_id_set(args.shard_ids_file)
        if args.job == "grill":
            rows = plain = [r for r in rows if r.key in want]
        else:
            tier_rows = [(r, m) for r, m in tier_rows if r.key in want]
            plain = [r for r, _ in tier_rows]
        missing = want - {r.key for r in plain}
        logger.info("shard-ids-file: %d ids → %d %s rows", len(want), len(plain), args.job)
        if missing:
            logger.warning("shard-ids-file has %d ids not in the %s corpus, e.g. %s",
                           len(missing), args.job, sorted(missing)[:3])
    if args.max_shards:
        if args.job == "grill":
            rows = plain = rows[:args.max_shards]
        else:
            tier_rows = tier_rows[:args.max_shards]
            plain = [r for r, _ in tier_rows]
    if not plain:
        print(f"No {args.job} corpus found in the database.")
        return 1
    if args.export:
        n = _write_export(args.export, plain)
        logger.info("exported %d labelled %s rows to %s", n, args.job, args.export)
    regrade = None
    if args.job == "grill":
        db = _get_session()
        try:
            regrade = _regrade_grill(db, rows)
        finally:
            db.close()
        logger.info("grill re-grade: %d PRDs re-graded, %d not", len(regrade["keys"]),
                    len(regrade["not_regraded"]))
    reports = []
    for head in heads:
        if args.job == "grill":
            reports.append(_run_grill_head(args.endpoint.rstrip("/"), head, rows, client,
                                           api_key=args.api_key, regrade=regrade))
        else:
            reports.append(_run_tier_head(args.endpoint.rstrip("/"), head, tier_rows, client,
                                          api_key=args.api_key, cheap_adapter_model=cheap))
    if args.json:
        print(json.dumps({"job": args.job, "corpus": len(plain),
                          "heads": [_job_report_dict(r) for r in reports],
                          "any_pass": any(r.passed for r in reports)}, indent=2))
    else:
        print(f"# Decider Calibration Report — job: {args.job}\n\nCorpus: {len(plain)} labelled rows\n")
        print("\n\n".join(_format_job_report(r) for r in reports))
    return 0


def main() -> None:
    parser = argparse.ArgumentParser(description="Calibrate a decider against Graphban's labelled shards")
    parser.add_argument("--endpoint", default=os.environ.get("DECIDER_ENDPOINT", "http://localhost:8090"),
                        help="Decider endpoint URL (default: $DECIDER_ENDPOINT or http://localhost:8090)")
    parser.add_argument("--api-key", default=os.environ.get("DECIDER_API_KEY", ""),
                        help="API key for the decider endpoint (default: $DECIDER_API_KEY)")
    parser.add_argument("--heads", nargs="*", default=None,
                        help="Heads to test (default: auto-discover from /health, fallback to all known)")
    parser.add_argument("--json", action="store_true", help="Output JSON instead of markdown")
    parser.add_argument("--project", default=None, help="Project ID to scope shards (default: all)")
    parser.add_argument("--max-shards", type=int, default=0,
                        help="Cap on shards per corpus (0 = unlimited, useful for dry runs)")
    parser.add_argument(
        "--shard-ids-file",
        default=None,
        help=(
            "Restrict every corpus to these shard ids (one per line, or JSON list / "
            "object with holdout_ids). With --job grill the ids are PRD ids, with --job "
            "tier attempt ids. Use this for a frozen holdout; the default "
            "full-DB load includes train shards and is not an honest S0."
        ),
    )
    parser.add_argument(
        "--review-pass",
        action="store_true",
        help=(
            "Calibrate the review-pass `contradicts` choice (PRD-45 D6/D7) instead of "
            "write-path keep/quality. Reports choice accuracy and a suggested "
            "DECIDER_CHOICE_MIN when a conflict-labelled corpus exists."
        ),
    )
    parser.add_argument(
        "--choice-min",
        type=float,
        default=0.70,
        help="Confidence floor applied while scoring review-pass choice accuracy (default: 0.70)",
    )
    parser.add_argument(
        "--job", choices=("memory", "grill", "tier"), default="memory",
        help="Which decider job to calibrate (GRPH-P105 S0). `memory` is today's run.")
    parser.add_argument(
        "--export", default=None, metavar="PATH",
        help="With --job grill|tier, also write the job's labelled corpus as JSON Lines, one "
             "{key, state, questions, label} per row (tier adds `when`), `state` and "
             "`questions` being exactly what the job's request sends.")
    parser.add_argument(
        "--fit", action="store_true",
        help="With --job tier, fit a tier scorer (GRPH-P107 D4) on every labelled first attempt "
             "outside --shard-ids-file, measure it on that holdout and store it. Needs no "
             "endpoint and does not point any role at the scorer.")
    parser.add_argument(
        "--cheap-model", default=None, metavar="ADAPTER:MODEL",
        help="With --job tier, the cheap adapter:model (a tier map cell, e.g. claude:sonnet) "
             "the scorer is pinned to and measured against. It must be the model the drain's "
             "--tier cheap= launches. --fit refuses without it when the tier map holds more "
             "than one cheap cell.")
    args = parser.parse_args()
    if args.fit:
        if args.job != "tier":
            parser.error("--fit needs --job tier")
        logging.basicConfig(level=logging.INFO, format="%(levelname)s %(name)s: %(message)s")
        sys.exit(_run_fit(args))

    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(name)s: %(message)s")

    endpoint = args.endpoint.rstrip("/")
    client = httpx.Client()

    # Discover heads.
    heads = args.heads or _discover_heads(endpoint, client) or list(_DEFAULT_HEADS)
    logger.info("calibrating heads: %s", heads)
    logger.info("endpoint: %s", endpoint)

    if args.job != "memory":
        sys.exit(_run_job(args, heads, client))
    if args.export:
        parser.error("--export needs --job grill or --job tier")

    # Load corpora from the database.
    db = _get_session()
    try:
        if args.review_pass:
            review_samples = _load_review_samples(db)
        else:
            labelled = _load_labelled_shards(db)
            scored = _load_scored_shards(db)
            judged = _load_judged_shards(db)
    finally:
        db.close()

    if args.review_pass:
        if args.shard_ids_file:
            want = _load_id_set(args.shard_ids_file)
            review_samples = [s for s in review_samples if s.shard_id in want]
            logger.info("restricted review corpus to %d ids from %s", len(review_samples),
                        args.shard_ids_file)
        if args.max_shards:
            review_samples = review_samples[:args.max_shards]
        logger.info("review corpus: %d conflict-labelled shards", len(review_samples))
        if not review_samples:
            print("No conflict-labelled shards found. Seed a review corpus whose "
                  "`review_judge_verdict.conflicts` names published shard ids.")
            sys.exit(1)
        reports = [
            _run_review_head(endpoint, head, review_samples, client, api_key=args.api_key,
                             choice_min=args.choice_min)
            for head in heads
        ]
        if args.json:
            print(json.dumps(_review_report_dict(reports, n_samples=len(review_samples),
                                                 choice_min=args.choice_min), indent=2))
        else:
            print(_format_review_report(reports, n_samples=len(review_samples),
                                        choice_min=args.choice_min))
        return

    if args.shard_ids_file:
        want = _load_id_set(args.shard_ids_file)
        labelled = _filter_samples(labelled, want)
        scored = _filter_samples(scored, want)
        judged = _filter_samples(judged, want)
        logger.info("restricted to %d ids from %s (labelled %d, scored %d, judged %d)",
                    len(want), args.shard_ids_file, len(labelled), len(scored), len(judged))
        missing = want - {s.shard_id for s in labelled} - {s.shard_id for s in scored} - {s.shard_id for s in judged}
        if missing:
            logger.warning("shard-ids-file has %d ids not in any corpus, e.g. %s",
                           len(missing), sorted(missing)[:5])

    if args.max_shards:
        labelled = labelled[:args.max_shards]
        scored = scored[:args.max_shards]
        judged = judged[:args.max_shards]

    # The calibration corpus is the union: labelled + scored provide keep labels,
    # judged provides chat-judge agreement.
    all_samples = labelled + scored + judged
    # Deduplicate by shard_id (a shard could appear in both labelled and judged).
    seen: set[str] = set()
    deduped: list[ShardSample] = []
    for s in all_samples:
        if s.shard_id not in seen:
            seen.add(s.shard_id)
            deduped.append(s)
    all_samples = deduped

    logger.info("corpus: %d labelled, %d auto-scored, %d judged (%d unique)",
                len(labelled), len(scored), len(judged), len(all_samples))

    if not all_samples:
        print("No shards found in the database. Run the application and create some memory first.")
        sys.exit(1)

    # Run each head.
    reports: list[HeadReport] = []
    for head in heads:
        logger.info("running head: %s", head)
        report = _run_head(endpoint, head, all_samples, client, api_key=args.api_key)
        reports.append(report)
        logger.info("  %s: AUC=%s, labelled=%d, judged=%d, pass=%s",
                     head, report.auc, report.n_labelled, report.n_judged, report.pass_keep)

    # Output.
    if args.json:
        out = _report_dict(reports, n_labelled=len(labelled), n_scored=len(scored),
                           n_judged=len(judged))
        print(json.dumps(out, indent=2))
    else:
        print(_format_report(reports, n_labelled=len(labelled), n_scored=len(scored),
                             n_judged=len(judged)))


if __name__ == "__main__":
    main()
