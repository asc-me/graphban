"""GRPH-P117 "Cross-install contribution" (GRPH-2304).

The box's nightly contribution carries a weekly savings rollup when, and only when, the
operator has opted in; the hosted platform pools the rollups and serves one savings figure
only when PRD-38 D13's floors hold. Attempt rows are seeded straight into `attempt_telemetry`.
"""
from __future__ import annotations

import hashlib
import uuid
from datetime import datetime, timedelta, timezone
from itertools import count

import pytest
from sqlalchemy import select

from app.models import AttemptTelemetry, Item, PlatformSavingsCell, SyncLink
from app.services import harness as hsvc

_n = count(1)
HEAD = "tier-scorer-20261201-abcdef01"


@pytest.fixture()
def db(_clean_database):
    from app.db import SessionLocal

    s = SessionLocal()
    try:
        yield s
    finally:
        s.close()


@pytest.fixture()
def project(client, auth):
    return client.post("/api/projects", json={"name": f"Con{uuid.uuid4().hex[:6]}"},
                       headers=auth).json()["id"]


@pytest.fixture()
def hosted(monkeypatch):
    from app.config import settings

    monkeypatch.setattr(settings, "hosted_mode", True)
    return True


def _attempt(s, project_id, *, source, tier, outcome, wall=100, tokens=1000,
             model="sonnet", version="1.0", when=None, head=HEAD, item=None):
    if item is None:
        num = next(_n)
        item = Item(id=f"cn{uuid.uuid4().hex[:10]}", project_id=project_id, number=num,
                    title=f"t{num}", status="review")
        s.add(item)
        s.flush()
    s.add(AttemptTelemetry(
        id=f"at_{uuid.uuid4().hex[:12]}", project_id=project_id, item_id=item.id,
        tier_source=source, tier_head=head, tier_requested=tier, outcome=outcome,
        vendor="anthropic", adapter_launched="claude", model=model, binary_version=version,
        wall_seconds=wall, tokens_in=tokens, tokens_out=0 if tokens is not None else None,
        derived_at=when or datetime.now(timezone.utc) - timedelta(days=1)))
    s.flush()
    return item


def _monday_noon() -> datetime:
    now = datetime.now(timezone.utc)
    monday = (now - timedelta(days=now.weekday() + 7)).replace(
        hour=12, minute=0, second=0, microsecond=0)
    return monday


def _row(**over) -> dict:
    row = {"week": "2026-W48", "scorer_hash": hsvc.scorer_hash(HEAD),
           "cheap_model": "claude:sonnet", "cheap_binary_version": "1.0",
           "frontier_model": "claude:opus", "frontier_binary_version": "1.0",
           "routed_n": 6, "routed_signed_off": 5, "routed_wall_seconds": 600,
           "routed_tokens": 6000, "holdout_n": 4, "holdout_signed_off": 2,
           "holdout_wall_seconds": 800, "holdout_tokens": 9000}
    row.update(over)
    return row


# ---- the box's rollup -----------------------------------------------------------------------

def test_rollup_carries_exactly_the_listed_fields(db, project):
    when = _monday_noon()
    _attempt(db, project, source="decider", tier="cheap", outcome="signed_off", when=when)
    _attempt(db, project, source="decider", tier="frontier", outcome="signed_off",
             model="opus", when=when + timedelta(hours=1))
    item = _attempt(db, project, source="holdout", tier="cheap", outcome="bounced",
                    when=when + timedelta(hours=2))
    _attempt(db, project, source=None, tier="frontier", outcome="signed_off", wall=300,
             tokens=3000, model="opus", item=item, when=when + timedelta(hours=3))
    db.commit()

    rows = hsvc.savings_contribution_rows(db)
    assert len(rows) == 1
    row = rows[0]
    assert set(row) == hsvc.SAVINGS_CONTRIBUTION_KEYS == {
        "week", "scorer_hash", "cheap_model", "cheap_binary_version", "frontier_model",
        "frontier_binary_version", "routed_n", "routed_signed_off", "routed_wall_seconds",
        "routed_tokens", "holdout_n", "holdout_signed_off", "holdout_wall_seconds",
        "holdout_tokens"}
    assert row["week"] == hsvc.week_of(when)
    # sha256 of the scorer name, never the name.
    assert row["scorer_hash"] == hashlib.sha256(HEAD.encode()).hexdigest()
    assert HEAD not in str(row) and project not in str(row)
    assert (row["cheap_model"], row["frontier_model"]) == ("claude:sonnet", "claude:opus")
    assert (row["routed_n"], row["routed_signed_off"]) == (2, 2)
    # The bounced holdout item signed off on its frontier retry: its retry's wall and tokens
    # land in the holdout's sums.
    assert (row["holdout_n"], row["holdout_signed_off"]) == (1, 1)
    assert (row["holdout_wall_seconds"], row["holdout_tokens"]) == (400, 4000)


def test_a_cheap_model_changed_mid_week_splits_the_week(db, project):
    when = _monday_noon()
    _attempt(db, project, source="decider", tier="cheap", outcome="signed_off", when=when)
    _attempt(db, project, source="decider", tier="frontier", outcome="signed_off",
             model="opus", when=when + timedelta(hours=1))
    _attempt(db, project, source="holdout", tier="cheap", outcome="signed_off",
             version="2.0", when=when + timedelta(days=2))
    db.commit()

    rows = sorted(hsvc.savings_contribution_rows(db), key=lambda r: r["cheap_binary_version"])
    assert [(r["cheap_binary_version"], r["frontier_model"]) for r in rows] == [
        ("1.0", "claude:opus"), ("2.0", "claude:opus")]
    assert {r["week"] for r in rows} == {hsvc.week_of(when)}


def test_attempts_with_no_scorer_head_are_not_contributed(db, project):
    _attempt(db, project, source="decider", tier="cheap", outcome="signed_off", head=None)
    db.commit()
    assert hsvc.savings_contribution_rows(db) == []


# ---- the nightly post -----------------------------------------------------------------------

class _Resp:
    def raise_for_status(self):
        return None

    def json(self):
        return {"accepted": 0, "savings_accepted": 1, "snapshot_at": "2026-12-08"}


def _capture(monkeypatch):
    import httpx

    from app.services import code_sync

    sent: list[dict] = []
    monkeypatch.setattr(code_sync, "cloud_credentials", lambda db: ("https://hub", "k"))
    monkeypatch.setattr(httpx, "post", lambda url, json, **kw: sent.append(json) or _Resp())
    return sent


def test_with_contribution_on_the_post_carries_the_rollup_and_the_page_shows_it(
        db, project, monkeypatch, client, auth):
    sent = _capture(monkeypatch)
    _attempt(db, project, source="decider", tier="cheap", outcome="signed_off")
    db.add(SyncLink(id="instance", cloud_url="https://hub", telemetry_share=True))
    db.commit()

    out = hsvc.post_contributions(db)
    db.commit()
    assert out["posted"] is True
    assert len(sent) == 1 and set(sent[0]) == {"rows", "savings", "opted_out",
                                               "snapshot_version_seen"}
    assert len(sent[0]["savings"]) == 1
    assert set(sent[0]["savings"][0]) == hsvc.SAVINGS_CONTRIBUTION_KEYS
    db.expire_all()
    assert db.get(SyncLink, "instance").last_savings_rows == sent[0]["savings"]
    status = client.get("/api/sync/status", headers=auth).json()
    assert status["last_savings_rows"] == sent[0]["savings"]


def test_with_contribution_off_nothing_is_sent(db, project, monkeypatch):
    sent = _capture(monkeypatch)
    _attempt(db, project, source="decider", tier="cheap", outcome="signed_off")
    db.add(SyncLink(id="instance", telemetry_share=False))
    db.commit()

    out = hsvc.post_contributions(db)
    assert out["posted"] is False
    assert sent == []


# ---- the hosted aggregate -------------------------------------------------------------------

def test_two_contributors_get_no_figure(db, hosted):
    hsvc.accept_contributions(db, "box_a", [], savings_rows=[_row()])
    hsvc.accept_contributions(db, "box_b", [], savings_rows=[_row()])
    out = hsvc.savings_aggregate(db)
    assert out["figure"] is None
    assert "fewer than three" in out["reason"]
    assert hsvc.served_snapshot(db)["savings"]["figure"] is None


def test_three_contributors_get_a_figure_banded_and_unidentified(db, hosted):
    for box in ("box_a", "box_b", "box_c"):
        hsvc.accept_contributions(db, box, [], savings_rows=[_row()])
    out = hsvc.savings_aggregate(db)
    fig = out["figure"]
    assert fig is not None and out["reason"] == ""
    assert fig["contributors"] == 3 and fig["n"] == "20–49"
    assert fig["routed"]["wall_seconds_per_sign_off"] == 120.0
    assert fig["holdout"]["wall_seconds_per_sign_off"] == 400.0
    assert fig["saved_per_sign_off"] == {"wall_seconds": 280.0, "tokens": 3300.0}
    assert "no cross-box dedup" in out["dedup"]
    assert "box_" not in str(out)
    assert hsvc.served_snapshot(db)["savings"]["figure"]["contributors"] == 3


def test_a_contributor_under_five_does_not_count_toward_three(db, hosted):
    hsvc.accept_contributions(db, "box_a", [], savings_rows=[_row()])
    hsvc.accept_contributions(db, "box_b", [], savings_rows=[_row()])
    hsvc.accept_contributions(db, "box_c", [], savings_rows=[_row(routed_n=2, holdout_n=2)])
    assert hsvc.savings_aggregate(db)["figure"] is None


def test_exactly_sixty_percent_passes_and_above_it_does_not(db, hosted):
    # 30 of 50 = 60%: passes.
    hsvc.accept_contributions(db, "box_a", [], savings_rows=[_row(routed_n=20, holdout_n=10)])
    hsvc.accept_contributions(db, "box_b", [], savings_rows=[_row()])
    hsvc.accept_contributions(db, "box_c", [], savings_rows=[_row()])
    assert hsvc.savings_aggregate(db)["figure"] is not None
    # 31 of 51: one contributor holds most of it.
    hsvc.accept_contributions(db, "box_a", [], savings_rows=[_row(routed_n=21, holdout_n=10)])
    out = hsvc.savings_aggregate(db)
    assert out["figure"] is None and "one contributor" in out["reason"]


def test_an_extra_key_is_refused_and_opt_out_drops_the_rows(db, hosted):
    bad = _row()
    bad["item_id"] = "GRPH-1"
    with pytest.raises(hsvc.AttemptRefused):
        hsvc.accept_contributions(db, "box_x", [], savings_rows=[bad])
    hsvc.accept_contributions(db, "box_x", [], savings_rows=[_row()])
    assert db.scalars(select(PlatformSavingsCell)).all()
    hsvc.accept_contributions(db, "box_x", [], opted_out=True)
    assert db.scalars(select(PlatformSavingsCell)).all() == []


def test_http_accept_takes_savings_over_the_sync_credential(client, auth, project):
    key = client.post("/api/api-keys",
                      json={"name": "spoke", "scopes": ["sync"], "project_id": project},
                      headers=auth).json()["plaintext"]
    r = client.post("/api/platform/contributions", json={"rows": [], "savings": [_row()]},
                    headers={"X-API-Key": key})
    assert r.status_code == 200, r.text
    assert r.json()["savings_accepted"] == 1
    bad = client.post("/api/platform/contributions",
                      json={"rows": [], "savings": [{**_row(), "path": "x.py"}]},
                      headers={"X-API-Key": key})
    assert bad.status_code == 422


def test_turning_contribution_off_posts_an_opt_out_with_no_savings(db, project, monkeypatch):
    sent = _capture(monkeypatch)
    _attempt(db, project, source="decider", tier="cheap", outcome="signed_off")
    db.add(SyncLink(id="instance", cloud_url="https://hub", telemetry_share=True))
    db.commit()

    hsvc.set_instance_share(db, False)
    assert len(sent) == 1
    assert sent[0]["opted_out"] is True
    assert sent[0]["savings"] == [] and sent[0]["rows"] == []


# ---- bounce fixes: unique row keys, per-week floors -----------------------------------------

def test_a_walk_back_to_an_earlier_pair_folds_into_that_row(db, project):
    when = _monday_noon()
    _attempt(db, project, source="decider", tier="cheap", outcome="signed_off", when=when)
    _attempt(db, project, source="decider", tier="cheap", outcome="signed_off",
             model="haiku", when=when + timedelta(hours=1))
    _attempt(db, project, source="decider", tier="cheap", outcome="bounced",
             when=when + timedelta(hours=2))
    db.commit()

    rows = hsvc.savings_contribution_rows(db)
    keys = [tuple(r[k] for k in hsvc.SAVINGS_ROW_KEY) for r in rows]
    assert len(keys) == len(set(keys)) == 2
    by_model = {r["cheap_model"]: r for r in rows}
    assert (by_model["claude:sonnet"]["routed_n"],
            by_model["claude:sonnet"]["routed_signed_off"]) == (2, 1)
    assert by_model["claude:haiku"]["routed_n"] == 1
    # And the hosted accept takes them without a key collision.
    out = hsvc.accept_contributions(db, "box_aba", [], savings_rows=rows)
    assert out["savings_accepted"] == 2


def test_duplicate_row_keys_are_refused_and_the_last_accept_stands(db, hosted):
    hsvc.accept_contributions(db, "box_d", [], savings_rows=[_row()])
    with pytest.raises(hsvc.AttemptRefused) as e:
        hsvc.accept_contributions(db, "box_d", [], savings_rows=[_row(), _row(routed_n=1)])
    assert e.value.status == 422
    cells = db.scalars(select(PlatformSavingsCell).where(
        PlatformSavingsCell.instance_id == "box_d")).all()
    assert [c.routed_n for c in cells] == [6]


def test_http_accept_refuses_duplicate_rows_with_422(client, auth, project):
    key = client.post("/api/api-keys",
                      json={"name": "spoke", "scopes": ["sync"], "project_id": project},
                      headers=auth).json()["plaintext"]
    r = client.post("/api/platform/contributions",
                    json={"rows": [], "savings": [_row(), _row()]},
                    headers={"X-API-Key": key})
    assert r.status_code == 422, r.text


def test_the_floors_are_per_week_not_pooled_across_weeks(db, hosted):
    # Each box has n=6 in total, but only 3 in each of two weeks: no week has three
    # contributors with five of their own, so there is no figure.
    for box in ("box_a", "box_b", "box_c", "box_d"):
        hsvc.accept_contributions(db, box, [], savings_rows=[
            _row(week="2026-W47", routed_n=2, holdout_n=1),
            _row(week="2026-W48", routed_n=2, holdout_n=1)])
    out = hsvc.savings_aggregate(db)
    assert out["figure"] is None and "no week clears" in out["reason"]


def test_only_weeks_that_clear_the_floors_enter_the_figure(db, hosted):
    for box in ("box_a", "box_b", "box_c"):
        rows = [_row(week="2026-W48")]
        if box == "box_a":
            # A week only box_a ran: withheld, and its sums stay out of the figure.
            rows.append(_row(week="2026-W47", routed_wall_seconds=999999))
        hsvc.accept_contributions(db, box, [], savings_rows=rows)
    fig = hsvc.savings_aggregate(db)["figure"]
    assert fig["weeks"] == ["2026-W48", "2026-W48"]
    assert (fig["weeks_published"], fig["weeks_withheld"]) == (1, 1)
    assert fig["routed"]["wall_seconds_per_sign_off"] == 120.0
