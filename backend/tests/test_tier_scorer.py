"""GRPH-P107 S1 — the tier scorer provider and store."""
from __future__ import annotations

import math

import pytest

from app.models import Item, Project, TierScorer
from app.providers import tier_scorer
from app.providers.decide import noul
from app.services import delegation as dsvc
from app.services import platform as platform_svc

CHEAP = "claude:haiku"
NAME = "tier-scorer-20261130-deadbeef"


def _row(**over) -> TierScorer:
    base = dict(
        name=NAME, feature_names=["touchpoint_count", "kind=fix"],
        means={"touchpoint_count": 2.0, "kind=fix": 0.2},
        scales={"touchpoint_count": 2.0, "kind=fix": 0.4},
        coefficients={"touchpoint_count": 1.0, "kind=fix": 0.8}, intercept=0.5,
        cheap_model=CHEAP)
    base.update(over)
    return TierScorer(**base)


@pytest.fixture()
def db(client):
    from app.db import SessionLocal

    s = SessionLocal()
    try:
        s.add(Project(id="p1", name="P1", tag="P1"))
        s.add(_row())
        s.commit()
        yield s
    finally:
        s.close()


def _item(db) -> Item:
    it = Item(id="i1", project_id="p1", number=1, title="t", status="next",
              touchpoints=["a/b.py", "c/d.py", "e/f.py", "g/h.py"])
    db.add(it)
    db.commit()
    db.refresh(it)
    return it


def _decider(db):
    return tier_scorer.TierScorerDecider(
        NAME, lambda n: platform_svc._scorer_loader(db)(n))


def test_hand_computed_sigmoid_and_determinism(db):
    state = dsvc._tier_state(db, _item(db), scorer_cheap_model=CHEAP)
    # 4 touchpoints: z = 0.5 + 1.0 * (4 - 2) / 2; `kind=fix` absent -> zero contribution
    want = 1 / (1 + math.exp(-1.5))
    d = _decider(db)
    qs = [noul("q", "x")]
    first = d.decide(state=state, questions=qs).answers["q"].value
    assert first == pytest.approx(want)
    assert all(d.decide(state=state, questions=qs).answers["q"].value == first
               for _ in range(3))


def test_absent_and_extra_features_are_not_errors(db):
    scorer = {"feature_names": ["never_seen"], "means": {"never_seen": 3.0},
              "scales": {"never_seen": 0.0}, "coefficients": {"never_seen": 9.0},
              "intercept": 0.0}
    assert tier_scorer.score(scorer, {"touchpoints": ["a/b"]}) == 0.5


def _wire(db, monkeypatch):
    cred = platform_svc.create_credential(db, "", kind="tier_scorer", model=NAME)
    platform_svc.set_project_decider_roles(db, "p1", {"delegation.tier": {
        "credential_id": cred.id, "thresholds": {"accept": 0.7, "reject": 0.3},
        "abstain_band": [0.3, 0.7], "gate_passed": True, "calibrated_head": NAME,
        "cheap_model": CHEAP}})
    monkeypatch.setattr(dsvc, "_cheap_models", lambda d, pid: {CHEAP})
    return cred


def test_tier_for_uses_scorer_once(db, monkeypatch):
    _wire(db, monkeypatch)
    item = _item(db)
    # p = sigmoid(1.5) = 0.82 >= accept: cheap, unless the item is held out
    out = dsvc.tier_for(None, db=db, item=item)
    assert out["basis"] in ("decider", "holdout") and out["value"] == "cheap"
    assert out["head"] == NAME
    assert out["probability"] == pytest.approx(1 / (1 + math.exp(-1.5)))
    calls = []
    orig = tier_scorer.TierScorerDecider.decide
    monkeypatch.setattr(tier_scorer.TierScorerDecider, "decide",
                        lambda self, **kw: calls.append(1) or orig(self, **kw))
    assert dsvc.tier_for(None, db=db, item=item)["head"] == NAME
    assert calls == []  # the stored answer, not a second ask


@pytest.mark.parametrize("role", ["grill.classify", "memory.decide"])
def test_scorer_refused_on_other_roles(db, monkeypatch, role):
    cred = platform_svc.create_credential(db, "", kind="tier_scorer", model=NAME)
    with pytest.raises(ValueError, match="delegation.tier"):
        platform_svc.set_project_decider_roles(db, "p1", {role: {"credential_id": cred.id}})
    with pytest.raises(ValueError, match="delegation.tier"):
        platform_svc.set_project_roles(db, "p1", {role: {"credential_id": cred.id}})


# ---- GRPH-2306: switching a stored scorer on from Settings ---------------------------------

S0 = {"pass": True, "metrics": {"auc": 0.741}, "accept_threshold": 0.66,
      "reject_threshold": 0.21, "abstain_band": [0.21, 0.66], "cheap_adapter_model": CHEAP}


def test_use_scorer_writes_its_s0_numbers_and_creates_the_credential(db):
    db.get(TierScorer, NAME).s0 = dict(S0)
    db.commit()
    project = platform_svc.use_tier_scorer(db, "p1", NAME)
    spec = project.decider_roles["delegation.tier"]
    assert spec["head"] == NAME and spec["calibrated_head"] == NAME
    assert spec["thresholds"] == {"accept": 0.66, "reject": 0.21}
    assert spec["abstain_band"] == [0.21, 0.66]
    assert spec["gate_passed"] is True and spec["cheap_model"] == CHEAP
    cred = db.get(platform_svc.Credential, spec["credential_id"])
    assert cred.kind == "tier_scorer"
    resolved = platform_svc.resolve_decider(db, "p1", "delegation.tier")
    assert resolved.model == NAME and platform_svc.decider_gate_passed(resolved)
    # a second use reuses the credential rather than adding another
    again = platform_svc.use_tier_scorer(db, "p1", NAME)
    assert again.decider_roles["delegation.tier"]["credential_id"] == cred.id
    # turning it off clears the pointer and leaves other roles alone
    off = platform_svc.clear_tier_scorer(db, "p1")
    assert "delegation.tier" not in (off.decider_roles or {})


def test_use_scorer_refuses_a_failed_gate(db):
    db.get(TierScorer, NAME).s0 = dict(S0, **{"pass": False})
    db.commit()
    with pytest.raises(ValueError, match="gate"):
        platform_svc.use_tier_scorer(db, "p1", NAME)
    assert "delegation.tier" not in (db.get(Project, "p1").decider_roles or {})


def test_use_scorer_route(client, auth, db):
    db.get(TierScorer, NAME).s0 = dict(S0)
    db.commit()
    r = client.put("/api/platform/credentials/decider-roles/tier-scorer?project_id=core",
                   json={"name": NAME}, headers=auth)
    assert r.status_code == 200, r.text
    spec = r.json()["decider_roles"]["delegation.tier"]
    assert spec["thresholds"] == {"accept": 0.66, "reject": 0.21}
    view = client.get("/api/platform/credentials/decider-roles?project_id=core", headers=auth).json()
    tier = next(x for x in view["roles"] if x["role"] == "delegation.tier")
    assert tier["head"] == NAME and tier["gate_passed"] is True
    assert isinstance(view["tier_cheap_models"], list)
    r = client.delete("/api/platform/credentials/decider-roles/tier-scorer?project_id=core",
                      headers=auth)
    assert r.status_code == 200 and "delegation.tier" not in r.json()["decider_roles"]
    missing = client.put("/api/platform/credentials/decider-roles/tier-scorer?project_id=core",
                         json={"name": "nope"}, headers=auth)
    assert missing.status_code == 404
