"""GRPH-P105 S3 — the tier suggestion on the `delegation.tier` decider (D3, D4).

`tier_for` stays the authority: `needs_tier`, then the failure rule, then — only for an item
with no previous delegation — the decider, then today's cheap-first default. The decider is
faked at `resolve_decider`; the answer store, the gate, the holdout and the tier-map re-gate
are the real code.
"""
from __future__ import annotations

import pytest

from datetime import datetime, timedelta, timezone

from app.models import Agent, AttemptTelemetry, DeciderAnswer, Delegation, Item, Project
from app.providers.decide import Answer, Decision
from app.services import delegation as dsvc
from app.services import platform as platform_svc
from app.services.platform import Resolved

CHEAP = "claude:haiku"
CONFIG = {"thresholds": {"accept": 0.7, "reject": 0.3}, "abstain_band": [0.3, 0.7],
          "gate_passed": True, "calibrated_head": "tier-head", "cheap_model": CHEAP}


class FakeDecider:
    def __init__(self, p=0.1, fail=False):
        self.p, self.fail, self.calls = p, fail, 0

    def decide(self, *, state, questions):
        self.calls += 1
        if self.fail:
            raise RuntimeError("unreachable")
        return Decision(answers={"first_attempt": Answer(value=self.p)}, model="tier-head")


@pytest.fixture()
def db(client):
    from app.db import SessionLocal

    s = SessionLocal()
    try:
        s.add(Project(id="p1", name="P1", tag="P1"))
        s.commit()
        yield s
    finally:
        s.close()


@pytest.fixture()
def wire(monkeypatch):
    def _wire(decider, config=None, cheap=(CHEAP,)):
        resolved = Resolved("systemone", None, source="project", decider=decider,
                            model="tier-head", role_config=CONFIG if config is None else config)
        monkeypatch.setattr(platform_svc, "resolve_decider", lambda db, pid, role="": resolved)
        monkeypatch.setattr(dsvc, "_cheap_models", lambda db, pid: set(cheap))
        return decider
    return _wire


_n = iter(range(1, 10_000))


def _item(db, held_out: bool | None = None) -> Item:
    """A persisted item; `held_out` picks a key that does / does not hash into the holdout."""
    while True:
        it = Item(id=f"i{next(_n)}", project_id="p1", number=next(_n), title=f"t{next(_n)}",
                  status="next")
        db.add(it)
        db.commit()
        db.refresh(it)
        if held_out is None or dsvc.in_holdout(it.key) == held_out:
            return it


def test_first_delegation_takes_the_tier_the_decider_implies(db, wire):
    fake = wire(FakeDecider(p=0.9))
    out = dsvc.tier_for(None, db=db, item=_item(db, held_out=False))
    assert (out["value"], out["basis"], out["head"]) == ("cheap", "decider", "tier-head")
    assert out["probability"] == 0.9
    fake.p = 0.1
    out = dsvc.tier_for(None, db=db, item=_item(db, held_out=False))
    assert (out["value"], out["basis"]) == ("frontier", "decider")


def test_needs_tier_and_previous_failure_outrank_the_decider(db, wire):
    fake = wire(FakeDecider(p=0.1))
    item = _item(db, held_out=False)
    assert dsvc.tier_for(None, "cheap", db=db, item=item)["basis"] == "needs_tier"
    for outcome in ("bounced", "blocked"):
        prev = Delegation(requested_tier="cheap", outcome=outcome)
        assert dsvc.tier_for(prev, db=db, item=item)["basis"] == outcome
    released = Delegation(requested_tier="cheap", outcome="released")
    assert dsvc.tier_for(released, db=db, item=item) == {
        "value": "cheap", "basis": "previous"}
    assert fake.calls == 0


@pytest.mark.parametrize("how", ["unreachable", "undecided", "cheap_model_changed",
                                 "gate_not_passed", "no_decider"])
def test_every_fallback_is_cheap_with_todays_basis(db, wire, how):
    item = _item(db, held_out=False)
    if how == "unreachable":
        wire(FakeDecider(fail=True))
    elif how == "undecided":
        wire(FakeDecider(p=0.5))
    elif how == "cheap_model_changed":
        wire(FakeDecider(p=0.1), cheap=("claude:sonnet",))
    elif how == "gate_not_passed":
        wire(FakeDecider(p=0.1), config={**CONFIG, "gate_passed": False})
    else:
        wire(None)
    assert dsvc.tier_for(None, db=db, item=item) == {"value": "cheap", "basis": "none"}


def test_holdout_asks_cheap_marked_holdout_and_is_stable(db, wire):
    wire(FakeDecider(p=0.1))
    item = _item(db, held_out=True)
    first = dsvc.tier_for(None, db=db, item=item)
    assert (first["value"], first["basis"]) == ("cheap", "holdout")
    assert dsvc.tier_for(None, db=db, item=item) == first


def test_holdout_is_about_ten_percent_of_keys():
    hits = sum(dsvc.in_holdout(f"P1-{n}") for n in range(2000))
    assert 140 <= hits <= 260


@pytest.mark.parametrize("reason", ["withdrawn", "superseded", "expired"])
def test_retry_after_a_closed_delegation_never_asks(db, wire, reason):
    fake = wire(FakeDecider(p=0.1))
    if reason == "expired":
        prev = Delegation(requested_tier="cheap", outcome=None, closed_reason=None,
                          created_at=datetime.now(timezone.utc) - timedelta(hours=2),
                          lease_seconds=60)
        assert dsvc.state(prev) == "expired"
    else:
        prev = Delegation(requested_tier="cheap", outcome=None, closed_reason=reason)
    out = dsvc.tier_for(prev, db=db, item=_item(db, held_out=False))
    assert (out["value"], out["basis"]) == ("cheap", "previous")
    assert fake.calls == 0


def test_an_answer_is_stored_and_not_asked_again(db, wire):
    fake = wire(FakeDecider(p=0.5))  # an abstention is stored too
    item = _item(db, held_out=False)
    dsvc.tier_for(None, db=db, item=item)
    dsvc.tier_for(None, db=db, item=item)
    assert fake.calls == 1
    assert db.query(DeciderAnswer).filter_by(job="delegation.tier").one().abstained is True


# ---- the basis reaches attempt telemetry (D3's bias rule) ---------------------------------

_a = iter(range(1, 10_000))


def _delegate_and_finish(db, item, tier, outcome="signed_off"):
    from app.services import harness as harness_svc

    n = next(_a)
    agent = Agent(id=f"planner-{n}", project_id="p1", number=5000 + n, label="planner")
    db.add(agent)
    db.commit()
    row, _, _ = dsvc.delegate(db, agent=agent, item=item, lane="backend", tier=tier,
                              lease_seconds=600)
    row.outcome = outcome
    row.claimed_at = row.finished_at = datetime.now(timezone.utc)
    db.flush()
    tel = harness_svc.derive(db, row)
    db.commit()
    return row, tel


@pytest.mark.parametrize("p,held_out,tier,basis", [
    (0.9, False, "cheap", "decider"),
    (0.1, False, "frontier", "decider"),
    (0.1, True, "cheap", "holdout"),
])
def test_first_delegation_records_the_tier_basis_on_telemetry(db, wire, p, held_out, tier, basis):
    wire(FakeDecider(p=p))
    row, tel = _delegate_and_finish(db, _item(db, held_out=held_out), tier)
    assert row.tier_basis == basis
    assert tel.tier_source == basis


def test_tier_source_does_not_touch_the_model_resolution_source(db, wire):
    """`chosen_source` stays the supervisor's (here `probe`, which drives `sampled`); the tier
    basis sits beside it and neither overwrites the other."""
    from app.services import harness as harness_svc

    wire(FakeDecider(p=0.9))
    item = _item(db, held_out=False)
    agent = Agent(id="planner-probe", project_id="p1", number=9001, label="planner")
    db.add(agent)
    db.commit()
    row, _, _ = dsvc.delegate(db, agent=agent, item=item, lane="backend", tier="cheap",
                              lease_seconds=600)
    db.add(AttemptTelemetry(id="at_probe", delegation_id=row.id, project_id="p1",
                            item_id=item.id, chosen_source="probe"))
    row.outcome = "signed_off"
    row.claimed_at = row.finished_at = datetime.now(timezone.utc)
    db.flush()
    tel = harness_svc.derive(db, row)
    db.commit()
    assert tel.id == "at_probe"
    assert (tel.chosen_source, tel.sampled, tel.tier_source) == ("probe", "probe", "decider")


def test_an_override_of_the_suggestion_records_no_basis(db, wire):
    wire(FakeDecider(p=0.1))  # decider says frontier, the planner asks cheap anyway
    row, tel = _delegate_and_finish(db, _item(db, held_out=False), "cheap")
    assert row.tier_basis is None and tel.tier_source is None


def test_no_decider_records_no_basis(db, wire):
    wire(None)
    row, tel = _delegate_and_finish(db, _item(db, held_out=False), "cheap")
    assert row.tier_basis is None and tel.tier_source is None


def test_a_second_delegation_records_no_basis_and_never_asks(db, wire):
    fake = wire(FakeDecider(p=0.9))
    item = _item(db, held_out=False)
    _delegate_and_finish(db, item, "cheap", outcome="bounced")
    calls = fake.calls
    item.status, item.claimed_by = "next", None
    db.commit()
    row, tel = _delegate_and_finish(db, item, "frontier")
    assert row.tier_basis is None and tel.tier_source is None
    assert fake.calls == calls


def test_calibration_drops_a_decider_routed_cheap_row(db, wire):
    """The S0 loader reads `tier_source`: a decider-chosen cheap first attempt is no label,
    a held-out one is."""
    import importlib.util
    from pathlib import Path

    path = Path(__file__).resolve().parents[2] / "scripts" / "decider_calibrate.py"
    import sys

    cal = sys.modules.get("decider_calibrate")
    if cal is None:
        spec = importlib.util.spec_from_file_location("decider_calibrate", path)
        cal = importlib.util.module_from_spec(spec)
        sys.modules["decider_calibrate"] = cal
        spec.loader.exec_module(cal)

    wire(FakeDecider(p=0.9))
    chosen = _item(db, held_out=False)
    _, t1 = _delegate_and_finish(db, chosen, "cheap")
    wire(FakeDecider(p=0.1))
    held = _item(db, held_out=True)
    _, t2 = _delegate_and_finish(db, held, "cheap")
    assert (t1.tier_source, t2.tier_source) == ("decider", "holdout")
    keys = {r.key for r, _ in cal._load_tier_rows(db, project_id="p1")}
    assert t1.id not in keys and t2.id in keys
