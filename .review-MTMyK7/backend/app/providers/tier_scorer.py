"""Tier scorer — a logistic regression served as a decider (GRPH-P107 S1, D1-D3).

A scorer is a stored row (`TierScorer`): feature names, per-feature mean and scale,
coefficients and an intercept. Evaluation is standardise, dot product, sigmoid, in pure
Python, with no network call. `features` is the ONE feature function: fitting and serving
both call it over the same state shape (the item as stored at its first delegation).

A feature the scorer names and the state does not yield reads as its mean, which is zero
after standardisation; a feature the state yields and the scorer does not name is ignored.
Neither is an error (D2).
"""
from __future__ import annotations

import hashlib
import json
import math
from typing import Callable

from app import errors
from app.providers.decide import NOUL, Answer, Decision, Question

KIND = "tier_scorer"
#: The one job a scorer serves (D1).
JOB = "delegation.tier"

#: Top-level path classes, one flag each (D3).
_PATH_CLASSES = {
    "backend": lambda p: p.startswith("backend/"),
    "web": lambda p: p.startswith("web/"),
    "fleet": lambda p: p.startswith("fleet/") or "gbfleet" in p,
    "cli": lambda p: p.startswith("cli/") or p.startswith("gban/"),
    "docs": lambda p: p.startswith("docs/") or p.endswith(".md"),
    "migration": lambda p: "alembic/versions" in p,
    "tests": lambda p: "/tests/" in f"/{p}" or "/test_" in f"/{p}",
}


def _paths(state: dict) -> list[str]:
    return [t.strip().lstrip("./") for t in (state.get("touchpoints") or [])
            if isinstance(t, str) and t.strip()]


def _acceptance_clauses(description: str) -> int:
    """Bulleted lines under an `Acceptance` heading; 0 when there is none."""
    n, inside = 0, False
    for line in (description or "").splitlines():
        s = line.strip()
        if s.startswith("#"):
            inside = "acceptance" in s.lower()
        elif inside and s[:2] in ("- ", "* "):
            n += 1
    return n


def features(state: dict) -> dict[str, float]:
    """The raw (unstandardised) features of one stored state. Pure and deterministic."""
    paths = _paths(state)
    out: dict[str, float] = {
        "touchpoint_count": float(len(paths)),
        "touchpoint_areas": float(len({"/".join(p.split("/")[:2]) for p in paths})),
        "description_len_log": math.log1p(len(state.get("description") or "")),
        "acceptance_clauses": float(_acceptance_clauses(state.get("description") or "")),
        "effort": float(state.get("effort") or 0),
        "high_fidelity": 1.0 if state.get("fidelity") == "high" else 0.0,
        "in_prd": 1.0 if state.get("prd") else 0.0,
        "in_line": 1.0 if state.get("line") else 0.0,
    }
    for name, test in _PATH_CLASSES.items():
        out[f"path_{name}"] = 1.0 if any(test(p) for p in paths) else 0.0
    tags = [t for t in (state.get("tags") or []) if isinstance(t, str)]
    out["tag_count"] = float(len(tags))
    out["tag_bug"] = 1.0 if any(t.lower() == "bug" for t in tags) else 0.0
    for key in ("kind", "project", "cheap_model"):
        if state.get(key):
            out[f"{key}={state[key]}"] = 1.0
    return out


def sigmoid(z: float) -> float:
    if z >= 0:
        return 1.0 / (1.0 + math.exp(-z))
    e = math.exp(z)
    return e / (1.0 + e)


def score(scorer: dict, state: dict) -> float:
    """P(true) for one state under a scorer's stored numbers."""
    raw = features(state)
    z = float(scorer.get("intercept") or 0.0)
    means, scales, coefs = scorer.get("means") or {}, scorer.get("scales") or {}, \
        scorer.get("coefficients") or {}
    for name in scorer.get("feature_names") or []:
        mean = float(means.get(name, 0.0))
        scale = float(scales.get(name) or 1.0)
        x = raw.get(name, mean)  # absent -> the mean -> zero after standardising
        z += float(coefs.get(name, 0.0)) * (x - mean) / scale
    return sigmoid(z)


def scorer_name(coefficients: dict, intercept: float, day: str) -> str:
    """`tier-scorer-<yyyymmdd>-<first 8 hex of the hash of its coefficients>` (D2)."""
    blob = json.dumps({"c": {k: coefficients[k] for k in sorted(coefficients)},
                       "i": intercept}, sort_keys=True, separators=(",", ":"))
    return f"tier-scorer-{day}-{hashlib.sha256(blob.encode()).hexdigest()[:8]}"


class TierScorerDecider:
    """A `Decider` over one named scorer. `loader(name)` returns the stored row as a dict
    (or None); it is read on every call so a replaced row is never served stale."""

    def __init__(self, model: str, loader: Callable[[str], dict | None]):
        self.model = model
        self._loader = loader

    def decide(self, *, state, questions: list[Question]) -> Decision:
        if not questions:
            raise ValueError("a decision needs at least one question")
        if not isinstance(state, dict):
            raise errors.Unavailable("a tier scorer reads a structured state")
        scorer = self._loader(self.model)
        if scorer is None:
            raise errors.Unavailable(
                f"no tier scorer named {self.model!r}",
                hint="fit one with decider_calibrate.py --job tier --fit")
        answers: dict[str, Answer] = {}
        for q in questions:
            if q.type != NOUL:
                raise errors.Unavailable("a tier scorer answers a noul only")
            answers[q.key] = Answer(value=score(scorer, state))
        return Decision(answers=answers, model=self.model)
