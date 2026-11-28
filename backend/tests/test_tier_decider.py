"""GRPH-P105 S3 — the tier suggestion on the `delegation.tier` decider (D3, D4).

`tier_for` stays the authority: `needs_tier`, then the failure rule, then — only for an item
with no previous delegation — the decider, then today's cheap-first default. The decider is
faked at `resolve_decider`; the answer store, the gate, the holdout and the tier-map re-gate
are the real code.
"""
from __future__ import annotations

import pytest

from app.models import DeciderAnswer, Delegation, Item, Project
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
    for outcome in ("bounced", "blocked", "released"):
        prev = Delegation(requested_tier="cheap", outcome=outcome)
        assert dsvc.tier_for(prev, db=db, item=item)["basis"] == outcome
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


@pytest.mark.parametrize("reason", ["withdrawn", "superseded"])
def test_retry_after_a_closed_delegation_never_asks(db, wire, reason):
    fake = wire(FakeDecider(p=0.1))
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
