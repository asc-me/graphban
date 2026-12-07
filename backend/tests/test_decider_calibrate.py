"""Metric functions for the decider calibration script (GRPH-894).

These are pure functions — no database, no HTTP — so they test the math that
the calibration report rests on. A wrong AUC or a wrong threshold would make
the pass bar meaningless, which is the whole point of S0.
"""
from __future__ import annotations

import importlib.util
import json
import os
import sys
from pathlib import Path

import pytest

# Load the script as a module (it lives outside the package tree).
# Must register in sys.modules BEFORE exec_module so dataclass can resolve __module__.
_SCRIPT = Path(__file__).resolve().parent.parent.parent / "scripts" / "decider_calibrate.py"
spec = importlib.util.spec_from_file_location("decider_calibrate", _SCRIPT)
assert spec and spec.loader
cal = importlib.util.module_from_spec(spec)
sys.modules["decider_calibrate"] = cal
os.environ.setdefault("DATABASE_URL", "sqlite:///test.db")
spec.loader.exec_module(cal)


class TestRocAuc:
    def test_perfect_separator(self):
        labels = [True, True, True, False, False, False]
        scores = [0.9, 0.8, 0.7, 0.3, 0.2, 0.1]
        assert cal._roc_auc(labels, scores) == 1.0

    def test_random_is_half(self):
        # Interleaved scores → AUC ≈ 0.5
        labels = [True, False, True, False, True, False]
        scores = [0.6, 0.5, 0.4, 0.3, 0.2, 0.1]
        auc = cal._roc_auc(labels, scores)
        assert auc is not None
        assert 0.3 < auc < 0.8

    def test_inverted(self):
        labels = [True, True, False, False]
        scores = [0.1, 0.2, 0.8, 0.9]
        auc = cal._roc_auc(labels, scores)
        assert auc is not None
        assert auc < 0.5

    def test_all_one_class_returns_none(self):
        assert cal._roc_auc([True, True], [0.9, 0.8]) is None
        assert cal._roc_auc([False, False], [0.1, 0.2]) is None

    def test_too_few_returns_none(self):
        assert cal._roc_auc([True], [0.9]) is None


class TestCohensKappa:
    def test_perfect_agreement(self):
        a = [True, True, False, False]
        b = [True, True, False, False]
        assert cal._cohens_kappa(a, b) == 1.0

    def test_chance_agreement(self):
        # 50/50 split, independent → kappa ≈ 0
        a = [True, True, False, False]
        b = [False, False, True, True]
        kappa = cal._cohens_kappa(a, b)
        assert kappa is not None
        assert kappa < 0

    def test_constant_rater_returns_none(self):
        # Both raters always say True → pe = 1.0 → kappa undefined.
        assert cal._cohens_kappa([True, True], [True, True]) is None


class TestKeepThreshold:
    def test_basic_threshold(self):
        labels = [True] * 50 + [False] * 50
        scores = [0.8] * 50 + [0.2] * 50
        thr, low, high = cal._keep_threshold_at_fpr(labels, scores, 0.02)
        assert thr is not None
        # With 2% FA on 50 negatives (1 allowed), threshold sits just above the
        # negative cluster at 0.2 — the function finds where negatives stop.
        assert 0.19 < thr < 0.81

    def test_too_few_returns_none(self):
        thr, _, _ = cal._keep_threshold_at_fpr([True, False], [0.9, 0.1], 0.02)
        assert thr is None


class TestQualityAtPrecision:
    def test_high_quality_is_published(self):
        labels = [True, True, True, False, False]
        qualities = [0.9, 0.85, 0.8, 0.3, 0.2]
        result = cal._quality_at_precision(labels, qualities, 0.90)
        assert result is not None
        assert result >= 0.8

    def test_too_few_returns_none(self):
        assert cal._quality_at_precision([True], [0.9], 0.90) is None


class TestHoldoutIdFilter:
    """--shard-ids-file must not silently fall back to the full DB (S0 leak)."""

    def test_json_holdout_ids(self, tmp_path):
        p = tmp_path / "manifest.json"
        p.write_text(json.dumps({"holdout_ids": ["m_a", "m_b"], "seed": 1}))
        assert cal._load_id_set(str(p)) == {"m_a", "m_b"}

    def test_text_lines(self, tmp_path):
        p = tmp_path / "ids.txt"
        p.write_text("# comment\nm_a\n\nm_b\n")
        assert cal._load_id_set(str(p)) == {"m_a", "m_b"}

    def test_filter_keeps_only_named(self):
        samples = [
            cal.ShardSample("m_a", "t", True, None, None, True),
            cal.ShardSample("m_b", "t", False, None, None, False),
            cal.ShardSample("m_c", "t", True, None, None, True),
        ]
        out = cal._filter_samples(samples, {"m_b", "m_z"})
        assert [s.shard_id for s in out] == ["m_b"]

    def test_empty_id_set_does_not_return_all(self):
        samples = [cal.ShardSample("m_a", "t", True, None, None, True)]
        assert cal._filter_samples(samples, set()) == []


class TestShardLoading:
    """The loader functions need a database; test they handle empty gracefully."""

    def test_load_labelled_empty(self, db):
        samples = cal._load_labelled_shards(db)
        assert samples == []

    def test_load_scored_empty(self, db):
        samples = cal._load_scored_shards(db)
        assert samples == []

    def test_load_judged_empty(self, db):
        samples = cal._load_judged_shards(db)
        assert samples == []


@pytest.fixture()
def db(_clean_database):
    from app.db import SessionLocal

    s = SessionLocal()
    try:
        yield s
    finally:
        s.close()


class TestWire:
    """The request is TypeSafe's shape and the reply is read from `answers` (2026-09-23).

    The first run against laya was 1,626 × 400 Bad Request: the body was `state.answer_space`,
    a shape from no protocol, and the per-shard `except` turned that into a clean-looking
    report with `n_labelled=0` on every head. Sabotage: send `answer_space` again; the first
    test fails on the missing `questions`."""

    def test_the_body_declares_the_two_questions(self):
        body = cal._request_body("multilingual", "Always run pnpm install --frozen-lockfile")
        assert body["model"] == "multilingual"
        assert body["state"]["note"] == "Always run pnpm install --frozen-lockfile"
        q = body["questions"]
        assert q["keep"]["type"] == "noul" and set(q["keep"]["criteria"]) == {"true", "false"}
        assert q["quality"]["type"] == "score" and len(q["quality"]["criteria"]) == 5
        assert "answer_space" not in body["state"]

    def test_a_laya_reply_is_read_from_answers(self):
        keep, quality = cal._parse_answers({
            "model": "laya-rl-agent",
            "answers": {"keep": {"type": "noul", "noul": 0.708, "confidence": 0.5},
                        "quality": {"type": "score", "score": 2.63,
                                    "probabilities": {"0": 0.1, "1": 0.2, "2": 0.4, "3": 0.2, "4": 0.1}}},
            "usage": {"input_tokens": 223, "output_tokens": 0},
        })
        assert keep == 0.708
        assert abs(quality - 2.63 / 4) < 1e-9

    def test_a_reply_without_answers_is_an_error_not_a_coin_flip(self):
        with pytest.raises(ValueError):
            cal._parse_answers({"detail": "request body must be an object with a questions field"})
        with pytest.raises(ValueError):
            cal._parse_answers({"answers": {"keep": {"type": "noul"}, "quality": {"score": 1}}})


class TestReviewPass:
    def test_review_body_declares_the_three_questions(self):
        sample = cal.ReviewSample(
            shard_id="m_cand",
            candidate_text="Always heartbeat while you work",
            published=[("m_pub", "Claim before you start")],
            label_choice="none",
        )
        body = cal._review_request_body("typed-decisions", sample)
        assert body["model"] == "typed-decisions"
        assert "CANDIDATE:" in body["state"]
        assert "[m_pub]" in body["state"]
        q = body["questions"]
        assert q["grounded"]["type"] == "noul"
        assert q["ready"]["type"] == "noul"
        assert q["contradicts"]["type"] == "choice"
        assert set(q["contradicts"]["criteria"]) == {"none", "m_pub"}

    def test_a_laya_review_reply_is_parsed(self):
        decision = cal._parse_review_answers({
            "answers": {
                "grounded": {"type": "noul", "noul": 0.91},
                "ready": {"type": "noul", "noul": 0.88},
                "contradicts": {"type": "choice", "choice": "m_pub", "confidence": 0.82},
            },
        })
        assert decision.grounded_p == 0.91
        assert decision.contradicts == "m_pub"
        assert decision.contradicts_conf == 0.82

    def test_choice_min_suppresses_low_confidence_conflicts(self):
        low = cal.ReviewDecision(0.9, 0.9, "m_pub", 0.55, 1.0)
        high = cal.ReviewDecision(0.9, 0.9, "m_pub", 0.82, 1.0)
        assert cal._effective_choice(low, choice_min=0.70) == "none"
        assert cal._effective_choice(high, choice_min=0.70) == "m_pub"

    def test_choice_min_at_precision_finds_a_floor(self):
        labels = ["m_a", "m_a", "m_a", "m_b", "none"]
        choices = ["m_a", "m_a", "m_a", "m_b", "m_a"]
        confidences = [0.95, 0.92, 0.88, 0.85, 0.70]
        thr = cal._choice_min_at_precision(labels, choices, confidences, 0.90)
        assert thr is not None
        assert thr >= 0.85

    def test_review_loader_keeps_only_resolvable_labels(self, db):
        from app.models import MemoryShard

        db.add_all([
            MemoryShard(id="m_pub", project_id=None, text="published rule", status="published"),
            MemoryShard(
                id="m_ok", project_id=None, text="candidate", status="candidate",
                review_judge_verdict={"grounded": False, "ready": True,
                                      "conflicts": ["m_pub"]},
            ),
            MemoryShard(
                id="m_quote", project_id=None, text="other", status="candidate",
                review_judge_verdict={"grounded": False, "ready": True,
                                      "conflicts": ["published: no timeouts"]},
            ),
        ])
        db.commit()
        got = {s.shard_id for s in cal._load_review_samples(db)}
        assert got == {"m_ok"}


class TestLabelledCorpus:
    def test_a_human_decision_counts_and_a_scored_one_does_not(self, db):
        from app.models import MemoryShard
        db.add_all([
            MemoryShard(id="m_human_pub", project_id=None, text="a rule", status="published",
                        scoring_source=None, origin="agent:gb-cc"),
            MemoryShard(id="m_human_rej", project_id=None, text="noise", status="rejected",
                        scoring_source="", origin="ingest:claude-code:transient"),
            MemoryShard(id="m_llm", project_id=None, text="judged", status="published",
                        scoring_source="llm", origin="agent:auto-extract"),
            MemoryShard(id="m_cand", project_id=None, text="undecided", status="candidate",
                        scoring_source=None, origin="agent:gb-cc"),
        ])
        db.commit()
        got = {s.shard_id: s for s in cal._load_labelled_shards(db)}
        assert set(got) == {"m_human_pub", "m_human_rej"}, set(got)
        assert got["m_human_pub"].label_keep is True and got["m_human_pub"].human_published
        assert got["m_human_rej"].label_keep is False
        scored = {s.shard_id for s in cal._load_scored_shards(db)}
        assert scored == {"m_llm"}


# ---- GRPH-P105 S0: --job grill / --job tier ----------------------------------------------

import httpx  # noqa: E402


def _fake_head(handler):
    return httpx.Client(transport=httpx.MockTransport(handler))


def _seed_grill(db, n_prds=8):
    from app.models import GrillDimension, GrillTurn, Prd, Project

    db.add(Project(id="p_g", name="G", tag="GG"))
    db.flush()
    for i in range(n_prds):
        pid = f"prd_g{i}"
        db.add(Prd(id=pid, project_id="p_g", number=i + 1, title=f"T{i}", body=f"## body {i}"))
        db.flush()
        db.add_all([
            GrillTurn(prd_id=pid, seq=1, role="agent", text="q1"),
            GrillTurn(prd_id=pid, seq=2, role="user", text="We defer scope. More."),
            GrillTurn(prd_id=pid, seq=3, role="agent", text="q2"),
            GrillTurn(prd_id=pid, seq=4, role="user", text="Failures retry once."),
            GrillDimension(prd_id=pid, dimension="scope_edges", outcome="deferred",
                           graded_by="qwen", turn_seq=2),
            GrillDimension(prd_id=pid, dimension="failure_modes", outcome="resolved",
                           graded_by="qwen", turn_seq=4),
            # a stub verdict is not a label
            GrillDimension(prd_id=pid, dimension="contracts", outcome="resolved",
                           graded_by="stub", turn_seq=4),
        ])
    db.commit()


def _grill_handler(*, wrong=False):
    truth = {"scope_edges": ("deferred", 1), "failure_modes": ("resolved", 2),
             "contracts": ("unanswered", None), "open_decisions": ("unanswered", None)}

    def handler(request):
        body = json.loads(request.content)
        answers = {}
        for name, (oc, ans) in truth.items():
            if wrong and name == "failure_modes":
                oc, ans = "unanswered", None
            answers[f"outcome_{name}"] = {"type": "choice", "choice": oc, "confidence": 0.9}
            if oc != "unanswered":
                answers[f"answer_{name}"] = {"type": "choice", "choice": str(ans),
                                             "confidence": 0.9}
        assert set(body["questions"]) >= {f"outcome_{n}" for n in truth}
        return httpx.Response(200, json={"answers": answers, "routing": {"model": body["model"]}})
    return handler


def test_grill_corpus_reads_the_transcript_and_skips_stub_graded_dimensions(db):
    _seed_grill(db)
    rows = cal._load_grill_rows(db)
    assert len(rows) == 8
    label = rows[0].label
    assert label["outcomes"] == {"scope_edges": "deferred", "failure_modes": "resolved",
                                 "contracts": "unanswered", "open_decisions": "unanswered"}
    assert label["answers"]["scope_edges"] == 1 and label["answers"]["failure_modes"] == 2
    assert rows[0].state["author_answers"] == {"1": "We defer scope. More.",
                                               "2": "Failures retry once."}
    assert rows[0].state["prd_under_question"] == {"title": "T0", "body": "## body 0"}
    assert set(rows[0].questions["answer_scope_edges"]["criteria"]) == {"1", "2"}


def test_grill_job_reports_thresholds_band_pass_and_latency(db, monkeypatch):
    monkeypatch.setattr(cal, "_GRILL_MIN_ROWS", 10)
    _seed_grill(db, 8)
    rows = cal._load_grill_rows(db)
    rep = cal._run_grill_head("http://fake", "grill-v1", rows, _fake_head(_grill_handler()))
    assert rep.passed, rep.fail_reasons
    assert rep.metrics["outcome_agreement"] == 1.0 and rep.metrics["citation_agreement"] == 1.0
    assert rep.accept_threshold == 0.9 and rep.abstain_high == 0.9
    assert rep.latency_p95_ms >= rep.latency_p50_ms >= 0
    out = cal._job_report_dict(rep)
    assert out["pass"] is True and out["abstain_band"] == [0.0, 0.9]


def test_a_grill_head_below_the_bar_reports_fail(db, monkeypatch):
    monkeypatch.setattr(cal, "_GRILL_MIN_ROWS", 10)
    _seed_grill(db, 8)
    rows = cal._load_grill_rows(db)
    rep = cal._run_grill_head("http://fake", "bad", rows, _fake_head(_grill_handler(wrong=True)))
    assert not rep.passed
    assert rep.metrics["outcome_agreement"] < cal._GRILL_AGREEMENT_MIN
    assert cal._job_report_dict(rep)["wired"] is False


def _seed_tier(db, n=60):
    from datetime import datetime, timedelta, timezone

    from app.models import AttemptTelemetry, Item, Project

    db.add(Project(id="p_t", name="T", tag="TT"))
    db.flush()
    now = datetime.now(timezone.utc)
    for i in range(n):
        good = i % 2 == 0
        db.add(Item(id=f"it{i}", project_id="p_t", number=i + 1,
                    title=("easy" if good else "hard") + f" {i}", description="d",
                    touchpoints=["backend/app/x.py"], effort=1))
        db.flush()
        db.add(AttemptTelemetry(
            id=f"at{i}", project_id="p_t", item_id=f"it{i}", attempt_no=1,
            tier_requested="cheap", lane="backend",
            outcome="signed_off" if good else "bounced", wall_seconds=100,
            chosen_source="matrix", derived_at=now - timedelta(days=(n - i))))
    # routed to frontier by the decider outside the holdout: never a cheap label
    db.add(Item(id="it_f", project_id="p_t", number=900, title="routed", touchpoints=[]))
    db.flush()
    db.add(AttemptTelemetry(id="at_f", project_id="p_t", item_id="it_f", attempt_no=1,
                            tier_requested="frontier", outcome="bounced", chosen_source="decider",
                            derived_at=now))
    # a decider-asked cheap row is not a label either; a holdout row is
    db.add(Item(id="it_d", project_id="p_t", number=901, title="decider cheap", touchpoints=[]))
    db.flush()
    db.add(AttemptTelemetry(id="at_d", project_id="p_t", item_id="it_d", attempt_no=1,
                            tier_requested="cheap", outcome="signed_off", chosen_source="decider",
                            derived_at=now))
    db.add(Item(id="it_h", project_id="p_t", number=902, title="holdout", touchpoints=[]))
    db.flush()
    db.add(AttemptTelemetry(id="at_h", project_id="p_t", item_id="it_h", attempt_no=1,
                            tier_requested="cheap", outcome="bounced", chosen_source="holdout",
                            derived_at=now))
    # attempt 2 is not a first attempt
    db.add(AttemptTelemetry(id="at_2", project_id="p_t", item_id="it0", attempt_no=2,
                            tier_requested="cheap", outcome="signed_off", derived_at=now))
    db.commit()


def _tier_handler(*, inverted=False):
    def handler(request):
        body = json.loads(request.content)
        easy = body["state"]["title"].startswith("easy")
        p = 0.9 if easy != inverted else 0.1
        return httpx.Response(200, json={"answers": {"first_attempt": {"type": "noul", "noul": p}}})
    return handler


def test_tier_corpus_drops_decider_routed_rows_and_keeps_holdout(db):
    _seed_tier(db)
    keys = {r.key for r, _ in cal._load_tier_rows(db)}
    assert "at_f" not in keys and "at_d" not in keys and "at_2" not in keys
    assert "at_h" in keys and "at0" in keys
    row = next(r for r, _ in cal._load_tier_rows(db) if r.key == "at0")
    assert set(row.state) == {"title", "description", "touchpoints", "task_class", "lane",
                              "size_band", "effort"}


def test_tier_job_reports_thresholds_band_pass_cheap_model_and_latency(db, monkeypatch):
    monkeypatch.setattr(cal, "_TIER_MIN_ROWS", 20)
    _seed_tier(db)
    rows = cal._load_tier_rows(db)
    rep = cal._run_tier_head("http://fake", "tier-v1", rows, _fake_head(_tier_handler()),
                             cheap_adapter_model="claude:sonnet")
    assert rep.passed, rep.fail_reasons
    assert rep.metrics["auc"] >= cal._TIER_AUC_PASS
    assert rep.reject_threshold is not None and rep.accept_threshold >= rep.reject_threshold
    assert rep.cheap_adapter_model == "claude:sonnet"
    assert rep.metrics["wall_seconds_saved"] > 0
    assert rep.latency_p95_ms >= 0


def test_a_tier_head_below_the_bar_reports_fail(db, monkeypatch):
    monkeypatch.setattr(cal, "_TIER_MIN_ROWS", 20)
    _seed_tier(db)
    rows = cal._load_tier_rows(db)
    rep = cal._run_tier_head("http://fake", "bad", rows,
                             _fake_head(_tier_handler(inverted=True)),
                             cheap_adapter_model="claude:sonnet")
    assert not rep.passed
    assert rep.metrics["auc"] < cal._TIER_AUC_PASS


def test_export_writes_the_request_state_for_each_row(db, tmp_path):
    _seed_grill(db, 3)
    rows = cal._load_grill_rows(db)
    path = tmp_path / "grill.jsonl"
    assert cal._write_export(str(path), rows) == 3
    lines = [json.loads(ln) for ln in path.read_text().splitlines()]
    assert [ln["state"] for ln in lines] == [r.state for r in rows]
    assert all(set(ln) == {"key", "state", "questions", "label"} for ln in lines)
    assert [ln["key"] for ln in lines] == [r.key for r in rows]
    assert lines[0]["state"] == cal._grill_request_body("h", rows[0])["state"]


def test_tier_export_excludes_frontier_routed_rows_and_matches_request_state(db, tmp_path):
    _seed_tier(db)
    pairs = cal._load_tier_rows(db)
    path = tmp_path / "tier.jsonl"
    cal._write_export(str(path), [r for r, _ in pairs])
    lines = [json.loads(ln) for ln in path.read_text().splitlines()]
    titles = {ln["state"]["title"] for ln in lines}
    assert "routed" not in titles and "decider cheap" not in titles and "holdout" in titles
    assert lines[0]["state"] == cal._tier_request_body("h", pairs[0][0])["state"]
    assert {ln["label"] for ln in lines} == {True, False}
    assert all(set(ln) == {"key", "state", "questions", "label", "when"} for ln in lines)
    assert lines[0]["key"] == pairs[0][0].key
    assert lines[0]["when"] == pairs[0][0].when.isoformat()


# ---- GRPH-2026: the script asks exactly the request the job sends ---------------------------

def _recording(handler):
    seen: list[dict] = []

    def wrapped(request):
        seen.append(json.loads(request.content))
        return handler(request)
    return _fake_head(wrapped), seen


def _wire(questions):
    """The decider client's own serialisation of a `Question` list."""
    from app.providers import systemone

    return json.loads(json.dumps(systemone._build_body("h", None, questions)["questions"]))


def test_grill_posts_and_exports_the_request_answer_grill_sends(db, tmp_path):
    from app.models import Prd
    from app.services import prds as prds_svc

    _seed_grill(db, 1)
    rows = cal._load_grill_rows(db)
    prd = db.get(Prd, "prd_g0")
    answers = ["We defer scope. More.", "Failures retry once."]
    want_state = prds_svc._grill_decider_state(prd, answers)
    want_questions = _wire(prds_svc._grill_decider_questions(2))

    client, seen = _recording(_grill_handler())
    rep = cal._run_grill_head("http://fake", "h", rows, client)
    assert rep.n_rows == 1 and rep.n_failed == 0
    assert seen[0]["state"] == json.loads(json.dumps(want_state))
    assert seen[0]["questions"] == want_questions
    # the reply is read from the keys `_decider_grill_verdicts` reads
    assert rep.metrics["outcome_agreement"] == 1.0

    path = tmp_path / "g.jsonl"
    cal._write_export(str(path), rows)
    line = json.loads(path.read_text().splitlines()[0])
    assert line["state"] == json.loads(json.dumps(want_state))
    assert line["questions"] == want_questions
    assert line["key"] == "prd_g0"


def test_tier_posts_the_question_the_tier_job_asks(db):
    from app.services import delegation as delegation_svc

    _seed_tier(db, 4)
    rows = cal._load_tier_rows(db)
    client, seen = _recording(_tier_handler())
    cal._run_tier_head("http://fake", "h", rows, client, cheap_adapter_model="claude:sonnet")
    assert seen and all(b["questions"] == _wire(delegation_svc._tier_questions()) for b in seen)


def _seed_three_tier_rows(db):
    """`_seed_tier(db, 1)` labels at0 and the holdout at_h; one more cheap first attempt."""
    from datetime import datetime, timezone

    from app.models import AttemptTelemetry, Item

    _seed_tier(db, 1)
    db.add(Item(id="it_x", project_id="p_t", number=903, title="easy x", touchpoints=[]))
    db.flush()
    db.add(AttemptTelemetry(id="at_x", project_id="p_t", item_id="it_x", attempt_no=1,
                            tier_requested="cheap", outcome="signed_off",
                            chosen_source="matrix", derived_at=datetime.now(timezone.utc)))
    db.commit()


@pytest.mark.parametrize("job", ["grill", "tier"])
def test_shard_ids_file_restricts_the_job_corpus(db, tmp_path, monkeypatch, capsys, job):
    import argparse

    from app.db import SessionLocal

    if job == "grill":
        _seed_grill(db, 3)
        assert len(cal._load_grill_rows(db)) == 3
        keys, handler = ["prd_g0", "prd_g2"], _grill_handler()
        _fake_grader(monkeypatch)
    else:
        _seed_three_tier_rows(db)
        assert len(cal._load_tier_rows(db)) == 3
        keys, handler = ["at0", "at_x"], _tier_handler()
    ids = tmp_path / "ids.txt"
    ids.write_text("\n".join(keys) + "\n")

    monkeypatch.setattr(cal, "_get_session", SessionLocal)
    monkeypatch.setattr(cal, "_cheap_adapter_model", lambda db, p: "claude:sonnet")
    args = argparse.Namespace(job=job, project=None, max_shards=0, export=None,
                              shard_ids_file=str(ids), endpoint="http://fake", api_key="",
                              json=True)
    assert cal._run_job(args, ["h"], _fake_head(handler)) == 0
    out = json.loads(capsys.readouterr().out)
    assert out["corpus"] == 2
    assert out["heads"][0]["n_rows"] == 2


# ---- GRPH-2037: the grill bar is the current chat grader's re-grade ----------------------

def _fake_grader(monkeypatch, *, cite_wrong_every=0, none_for=()):
    """Stands in for `prds._classify_dimensions`: agrees with the stored verdicts, except it
    cites the wrong answer on failure_modes for every Nth PRD."""
    from app.services import prds as prds_svc

    calls = []

    def grader(db, prd, history):
        calls.append(prd.id)
        if prd.id in none_for:
            return None
        n = int(prd.id.removeprefix("prd_g"))
        fm = 1 if cite_wrong_every and n % cite_wrong_every == 0 else 2
        return {"scope_edges": {"outcome": "deferred", "answered_by": 1},
                "failure_modes": {"outcome": "resolved", "answered_by": fm},
                "contracts": {"outcome": "unanswered"},
                "open_decisions": {"outcome": "unanswered"}}
    monkeypatch.setattr(prds_svc, "_classify_dimensions", grader)
    return calls


def _bad_cite_handler(request):
    body = json.loads(request.content)
    answers = {
        "outcome_scope_edges": {"choice": "deferred", "confidence": 0.9},
        "answer_scope_edges": {"choice": "1", "confidence": 0.9},
        "outcome_failure_modes": {"choice": "resolved", "confidence": 0.9},
        "answer_failure_modes": {"choice": "1", "confidence": 0.9},  # stored cites 2
        "outcome_contracts": {"choice": "unanswered", "confidence": 0.9},
        "outcome_open_decisions": {"choice": "unanswered", "confidence": 0.9},
    }
    return httpx.Response(200, json={"answers": answers, "routing": {"model": body["model"]}})


def _like_the_regrade_handler(request):
    """Cites failure_modes wrong on PRDs T0 and T4 — exactly where the fake grader does."""
    title = json.loads(request.content)["state"]["prd_under_question"]["title"]
    if title in ("T0", "T4"):
        return _bad_cite_handler(request)
    return _grill_handler()(request)


def test_grill_regrade_is_reported_and_a_matching_head_passes(db, monkeypatch):
    monkeypatch.setattr(cal, "_GRILL_MIN_ROWS", 10)
    _seed_grill(db, 8)
    _fake_grader(monkeypatch, cite_wrong_every=4)  # PRDs 0 and 4 miscite: 14/16 = 0.875
    rows = cal._load_grill_rows(db)
    rg = cal._regrade_grill(db, rows)
    assert rg["outcome_agreement"] == 1.0 and rg["citation_agreement"] == 0.875
    rep = cal._run_grill_head("http://fake", "h", rows, _fake_head(_like_the_regrade_handler),
                              regrade=rg)
    # 0.875 citation agreement: under a fixed 0.9 bar this head would fail.
    assert rep.metrics["citation_agreement"] == 0.875
    assert rep.passed, rep.fail_reasons
    assert rep.metrics["regrade_citation_agreement"] == 0.875
    assert rep.metrics["regrade_outcome_agreement"] == 1.0


def test_a_head_citing_less_often_than_the_regrade_fails_naming_both_numbers(db, monkeypatch):
    monkeypatch.setattr(cal, "_GRILL_MIN_ROWS", 10)
    _seed_grill(db, 8)
    _fake_grader(monkeypatch)  # the re-grade cites perfectly: 1.0
    rows = cal._load_grill_rows(db)
    rg = cal._regrade_grill(db, rows)
    rep = cal._run_grill_head("http://fake", "h", rows, _fake_head(_bad_cite_handler), regrade=rg)
    assert not rep.passed
    reason = next(r for r in rep.fail_reasons if r.startswith("citation"))
    assert "0.5" in reason and "1.0" in reason


def test_a_fixed_point_nine_citation_bar_would_fail_the_passing_case(db, monkeypatch):
    # The re-grade itself only cites at 0.875; the bar is that, not 0.9.
    monkeypatch.setattr(cal, "_GRILL_MIN_ROWS", 10)
    _seed_grill(db, 8)
    _fake_grader(monkeypatch, cite_wrong_every=4)
    rows = cal._load_grill_rows(db)
    rg = cal._regrade_grill(db, rows)

    rep = cal._run_grill_head("http://fake", "h", rows, _fake_head(_bad_cite_handler), regrade=rg)
    # 0.5 < 0.875: fails
    assert not rep.passed
    assert cal._GRILL_AGREEMENT_MIN == 0.9
    ok = cal._run_grill_head("http://fake", "h", rows, _fake_head(_grill_handler()), regrade=rg)
    assert ok.passed


def test_regrade_writes_nothing_and_excludes_a_prd_with_no_verdict(db, monkeypatch):
    from app.models import GrillDimension, GrillTurn, Prd

    monkeypatch.setattr(cal, "_GRILL_MIN_ROWS", 10)
    _seed_grill(db, 8)
    _fake_grader(monkeypatch, none_for={"prd_g3"})

    def snapshot():
        db.expire_all()
        return (
            sorted((d.prd_id, d.dimension, d.outcome, d.turn_seq, d.graded_by)
                   for d in db.query(GrillDimension)),
            sorted((t.prd_id, t.seq, t.role, t.text) for t in db.query(GrillTurn)),
            sorted((p.id, p.status, p.body) for p in db.query(Prd)),
        )
    before = snapshot()
    rows = cal._load_grill_rows(db)
    rg = cal._regrade_grill(db, rows)
    assert snapshot() == before
    assert rg["not_regraded"] == ["prd_g3"] and "prd_g3" not in rg["keys"]
    rep = cal._run_grill_head("http://fake", "h", rows, _fake_head(_grill_handler()), regrade=rg)
    assert rep.n_rows == 7 and rep.metrics["not_regraded"] == 1


# ---- GRPH-2046: the export keeps the request builder's key order ----------------------------

def test_grill_export_keeps_the_job_state_key_order(db, tmp_path):
    from app.models import Prd
    from app.services import prds as prds_svc

    _seed_grill(db, 1)
    rows = cal._load_grill_rows(db)
    prd = db.get(Prd, "prd_g0")
    answers = ["We defer scope. More.", "Failures retry once."]
    path = tmp_path / "g.jsonl"
    cal._write_export(str(path), rows)
    line = json.loads(path.read_text().splitlines()[0])
    assert list(line["state"]) == list(prds_svc._grill_decider_state(prd, answers))
    assert list(line["state"]) != sorted(line["state"])
    # questions too: the same text the request carries, nested keys included
    assert json.dumps(line["questions"]) == json.dumps(rows[0].questions)


def test_tier_export_keeps_the_job_state_key_order(db, tmp_path):
    from app.models import Item
    from app.services import delegation as delegation_svc

    _seed_tier(db)
    pairs = cal._load_tier_rows(db)
    path = tmp_path / "t.jsonl"
    cal._write_export(str(path), [r for r, _ in pairs])
    line = json.loads(path.read_text().splitlines()[0])
    item = db.query(Item).filter(Item.title == line["state"]["title"]).one()
    assert list(line["state"]) == list(delegation_svc._tier_state(db, item))
    assert list(line["state"]) != sorted(line["state"])
    assert json.dumps(line["questions"]) == json.dumps(pairs[0][0].questions)


# ---- GRPH-P107 S2: --job tier --fit -------------------------------------------------------

def _seed_fit_corpus(db, *, linear: bool, n=500, seed=7):
    """`n` cheap first attempts over 100 days. Linear: signed_off iff effort beats the
    touchpoint count (plus a little noise); otherwise the label is a coin flip. Returns the
    ids of the newer half, which the test freezes as the holdout."""
    import random
    from datetime import datetime, timedelta, timezone

    from app.models import AttemptTelemetry, Item, Project

    rng = random.Random(seed)
    db.add(Project(id="p_f", name="F", tag="FF"))
    db.flush()
    now = datetime.now(timezone.utc)
    holdout = []
    for i in range(n):
        effort, tps = rng.randint(1, 6), rng.randint(1, 6)
        good = (effort - tps + rng.gauss(0, 0.4)) > 0 if linear else rng.random() < 0.5
        db.add(Item(id=f"fi{i}", project_id="p_f", number=i + 1, title=f"t{i}", description="d",
                    touchpoints=[f"backend/app/m{j}.py" for j in range(tps)], effort=effort,
                    tags=["x"] * rng.randint(0, 3)))
        db.flush()
        db.add(AttemptTelemetry(
            id=f"fa{i}", project_id="p_f", item_id=f"fi{i}", attempt_no=1, vendor="anthropic",
            model="sonnet", adapter_launched="claude", tier_requested="cheap", lane="backend",
            outcome="signed_off" if good else "bounced", wall_seconds=10,
            chosen_source="matrix", derived_at=now - timedelta(days=100 * (n - i) / n)))
        if i >= n // 2:
            holdout.append(f"fa{i}")
    # routed to frontier by the decider: bounced with the OPPOSITE of the linear rule, so a
    # leak into the fit would show; never a label
    db.add(Item(id="fi_f", project_id="p_f", number=n + 1, title="routed", touchpoints=["a/b"],
                effort=6))
    db.flush()
    db.add(AttemptTelemetry(id="fa_f", project_id="p_f", item_id="fi_f", attempt_no=1,
                            tier_requested="frontier", outcome="bounced",
                            chosen_source="decider", derived_at=now))
    db.commit()
    return set(holdout)


def test_fit_recovers_a_linear_label_and_stores_a_passing_scorer(db):
    ids = _seed_fit_corpus(db, linear=True)
    rep, name, scorer = cal._fit_tier(db, ids=ids, ids_hash="h", cheap_adapter_model="claude:sonnet")
    from app.models import TierScorer

    assert name and name.startswith("tier-scorer-")
    assert rep.metrics["auc"] > 0.9 and rep.passed, rep.fail_reasons
    top2 = sorted(scorer["coefficients"], key=lambda k: -abs(scorer["coefficients"][k]))[:2]
    assert set(top2) == {"effort", "touchpoint_count"}
    assert scorer["coefficients"]["effort"] > 0 > scorer["coefficients"]["touchpoint_count"]
    row = db.get(TierScorer, name)
    assert row is not None and row.s0["pass"] is True
    assert row.corpus["n_holdout"] == len(ids) and row.corpus["holdout_ids_hash"] == "h"
    # a stored scorer is the one the decider serves
    from app.providers import tier_scorer
    assert tier_scorer.score(
        {k: getattr(row, k) for k in ("feature_names", "means", "scales", "coefficients",
                                      "intercept")},
        {"effort": 6, "touchpoints": ["backend/a.py"]}) > 0.5


def test_fit_is_deterministic(db):
    ids = _seed_fit_corpus(db, linear=True)
    _, n1, _ = cal._fit_tier(db, ids=ids, ids_hash="h", cheap_adapter_model="c:m", store=False)
    _, n2, _ = cal._fit_tier(db, ids=ids, ids_hash="h", cheap_adapter_model="c:m", store=False)
    assert n1 == n2


def test_fit_on_random_labels_stores_a_scorer_marked_not_passed(db):
    ids = _seed_fit_corpus(db, linear=False)
    rep, name, scorer = cal._fit_tier(db, ids=ids, ids_hash="h", cheap_adapter_model="claude:sonnet")
    from app.models import TierScorer

    assert not rep.passed
    row = db.get(TierScorer, name)
    assert row is not None and row.s0["pass"] is False and row.s0["wired"] is False


def test_fit_keeps_the_holdout_and_frontier_routed_rows_out(db, monkeypatch):
    ids = _seed_fit_corpus(db, linear=True)
    seen = {}
    real = cal._fit_scorer

    def spy(rows, **kw):
        seen["keys"] = {r.key for r in rows}
        return real(rows, **kw)

    monkeypatch.setattr(cal, "_fit_scorer", spy)
    cal._fit_tier(db, ids=ids, ids_hash="h", cheap_adapter_model="c:m", store=False)
    assert seen["keys"] and not (seen["keys"] & ids)
    assert "fa_f" not in seen["keys"]


def test_fit_state_carries_the_cheap_model_from_the_attempt_row(db):
    _seed_fit_corpus(db, linear=True, n=4)
    row = cal._load_tier_rows(db, scorer=True)[0][0]
    assert row.state["cheap_model"] == "claude:sonnet" and row.state["project"] == "p_f"
    assert "cheap_model" not in cal._load_tier_rows(db)[0][0].state


def test_fit_keys_the_cheap_model_as_the_tier_map_cell_serving_sends(db):
    """GRPH-2085: launched by adapter `claude` with model `sonnet` (vendor `anthropic`) is the
    feature `cheap_model=claude:sonnet` — the key `delegation._tier_state` sends for the tier
    map cell harness `claude`, effective_model `sonnet` — not `anthropic:sonnet`."""
    from app.models import AttemptTelemetry
    from app.providers import tier_scorer

    _seed_fit_corpus(db, linear=True, n=4)
    row = cal._load_tier_rows(db, scorer=True)[0][0]
    assert row.state["cheap_model"] == "claude:sonnet"
    feats = tier_scorer.features(row.state)
    assert feats.get("cheap_model=claude:sonnet") == 1.0
    assert "cheap_model=anthropic:sonnet" not in feats

    # no launched adapter: no cheap-model one-hot at all, never the vendor:model
    t = db.get(AttemptTelemetry, row.key)
    t.adapter_launched = None
    db.commit()
    row = next(r for r, _ in cal._load_tier_rows(db, scorer=True) if r.key == t.id)
    assert row.state["cheap_model"] == ""
    assert not [k for k in tier_scorer.features(row.state) if k.startswith("cheap_model=")]


class _FitArgs:
    def __init__(self, path, cheap_model=None):
        self.shard_ids_file = str(path)
        self.project = None
        self.cheap_model = cheap_model
        self.json = True


def _holdout_file(tmp_path, ids):
    path = tmp_path / "holdout.json"
    path.write_text(json.dumps(sorted(ids)))
    return path


def _patch_session(db, monkeypatch):
    monkeypatch.setattr(cal, "_get_session", lambda: db)
    monkeypatch.setattr(db, "close", lambda: None)


def test_fit_pins_the_scorer_to_cheap_model(db, tmp_path, monkeypatch):
    from app.models import TierScorer

    ids = _seed_fit_corpus(db, linear=True)
    _patch_session(db, monkeypatch)
    monkeypatch.setattr(cal, "_cheap_adapter_models",
                        lambda db, p: ["claude:sonnet", "cursor-agent:composer-2.5"])
    assert cal._run_fit(_FitArgs(_holdout_file(tmp_path, ids), "cursor-agent:composer-2.5")) == 0
    (row,) = db.query(TierScorer).all()
    assert row.cheap_model == "cursor-agent:composer-2.5"


def test_fit_refuses_several_cheap_cells_without_cheap_model(db, tmp_path, monkeypatch, capsys):
    from app.models import TierScorer

    ids = _seed_fit_corpus(db, linear=True)
    _patch_session(db, monkeypatch)
    monkeypatch.setattr(cal, "_cheap_adapter_models",
                        lambda db, p: ["gbagent:qwen3.6", "claude:sonnet"])
    assert cal._run_fit(_FitArgs(_holdout_file(tmp_path, ids))) == 2
    out = capsys.readouterr().out
    assert "gbagent:qwen3.6" in out and "claude:sonnet" in out and "--cheap-model" in out
    assert db.query(TierScorer).count() == 0


def test_fit_uses_the_one_cheap_cell_without_cheap_model(db, tmp_path, monkeypatch):
    from app.models import TierScorer

    ids = _seed_fit_corpus(db, linear=True)
    _patch_session(db, monkeypatch)
    monkeypatch.setattr(cal, "_cheap_adapter_models", lambda db, p: ["claude:sonnet"])
    assert cal._run_fit(_FitArgs(_holdout_file(tmp_path, ids))) == 0
    (row,) = db.query(TierScorer).all()
    assert row.cheap_model == "claude:sonnet"


def test_fit_refuses_a_cheap_model_that_is_not_adapter_model(db, tmp_path, monkeypatch):
    from app.models import TierScorer

    ids = _seed_fit_corpus(db, linear=True)
    _patch_session(db, monkeypatch)
    assert cal._run_fit(_FitArgs(_holdout_file(tmp_path, ids), "sonnet")) == 2
    assert db.query(TierScorer).count() == 0


def test_fit_needs_a_holdout_file(capsys):
    class A:
        shard_ids_file = None
    assert cal._run_fit(A()) == 2
