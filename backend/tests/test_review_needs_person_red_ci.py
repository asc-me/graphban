"""GRPH-2025 — a red `suite_green` on a head parked `not_yet_unchanged` bounces the row.

GRPH-2016 on P105: two reviewers said NOT YET on head 622eca03 because CI had not attested.
CI then finished RED at that head. Only a PASSED suite_green released the hold (GRPH-1959), so
the row sat in `review`, the drain exited `review-needs-person`, and nothing sent the work back
until a planner read the CI log. A red suite on the held head is CI's answer, not a question
for a person.
"""
from __future__ import annotations

import pytest

from app.services import fleet as fleet_svc
from app.services import items as items_svc
from tests.test_claim_review_not_yet import HEAD, _park, _ready
from tests.test_delegation import (  # noqa: F401 — fixtures
    _agent, _mcp, _ok, _stored, db, key, proj)

RUN = "https://github.com/o/r/actions/runs/46197397810"
JOBS = "backend-sqlite failed; backend-postgres (2) failed; backend-postgres (4) failed"


def _post(client, key, item, *, passed: bool, commit: str = HEAD,
          detail: str = JOBS) -> None:
    # The shared key has registered agents, so a gate write must name one (GRPH-3419).
    who = _agent(client, key, "attest", role_hint="worker",
                 capabilities={"vendor": "test", "instance": "attest"})
    _ok(_mcp(client, key, "update_item", {"id": item, "agent_id": who, "evidence": [{
        "kind": "attestation", "adapter": "github-actions", "commit": commit,
        "run_ref": RUN, "branch": "gb/p95",
        "predicates": [{"name": items_svc.CI_PREDICATE, "passed": passed,
                        "detail": detail if not passed else "CI passed"}]}]}))


def test_a_red_suite_green_on_the_held_head_bounces_it_to_next(client, key, proj, db):
    """Sabotage: make `bounce_on_red_hold` return False. The row stays in review, held."""
    planner, item = _ready(client, key, db)
    _park(client, key, proj, db, planner, item)
    assert fleet_svc.review_needs_person(_stored(db, item)) is not None

    _post(client, key, item, passed=False)

    row = _stored(db, item)
    assert row.status == "next", row.status
    assert row.bounce_reason.startswith(fleet_svc.CI_RED_BOUNCE_PREFIX), row.bounce_reason
    assert RUN in row.bounce_reason and JOBS in row.bounce_reason, row.bounce_reason
    assert HEAD[:12] in row.bounce_reason
    assert row.bounce_pinned_to == row.built_by
    assert row.review_claimed_by is None and not row.claimed_by
    # The hold is gone: the row is not in review, so nothing parks it on a person.
    assert fleet_svc.review_needs_person(row) is None
    assert any(str(e.get("detail") or "") == row.bounce_reason for e in row.evidence or [])


def test_a_green_suite_green_on_the_held_head_still_releases_to_review(client, key, proj, db):
    planner, item = _ready(client, key, db)
    r3 = _park(client, key, proj, db, planner, item)

    _post(client, key, item, passed=True)

    row = _stored(db, item)
    assert row.status == "review", row.status
    assert not row.bounce_reason
    assert fleet_svc.review_needs_person(row) is None
    got = _ok(_mcp(client, key, "claim_review", {"agent_id": r3}))
    assert got["claimed"] and got["item"]["id"] == item, got


def test_a_red_suite_green_without_the_hold_leaves_review_alone(client, key, proj, db):
    """No NOT YET hold: a red run on a review row is the fleet's to bounce, as before."""
    _planner, item = _ready(client, key, db)
    _post(client, key, item, passed=False)
    assert _stored(db, item).status == "review"


def test_a_red_suite_green_on_a_blocked_review_row_leaves_the_persons_hold(client, key, proj, db):
    planner, item = _ready(client, key, db)
    _park(client, key, proj, db, planner, item)
    row = _stored(db, item)
    row.blocker = "Needs a person: check the release"
    db.commit()
    _post(client, key, item, passed=False)
    row = _stored(db, item)
    assert row.status == "review" and row.blocker


_NO_CAUSE = "CI's receipt names no failing test and does not say why"
_NAMED = "CI failed on gb/p95 — failing jobs: backend-sqlite; first failing tests: tests/t.py::test_a"
_WHY = ("CI failed on gb/p95 — failing jobs: backend-sqlite; no failing test named: Backend "
        "tests (SQLite) (2/3) — its job log could not be read (HTTP 403)")


@pytest.mark.parametrize("detail,said,flagged", [
    (_NAMED, "tests/t.py::test_a", False),
    (_WHY, "its job log could not be read (HTTP 403)", False),
    # What run 51852527978 posted: a job name and nothing else.
    ("CI failed on gb/p95 — failing jobs: backend-sqlite", _NO_CAUSE, True),
    ("", "CI named no failing job and no failing test, and did not say why", False),
], ids=["named", "says_why", "job_only", "no_detail"])
def test_the_bounce_of_a_held_head_names_the_tests_or_says_why_not(
        client, key, proj, db, detail, said, flagged):
    """GRPH-3088. Sabotage: build the reason from `"; ".join(why)` alone. `job_only` fails."""
    planner, item = _ready(client, key, db)
    _park(client, key, proj, db, planner, item)
    _post(client, key, item, passed=False, detail=detail)
    row = _stored(db, item)
    assert row.status == "next"
    assert said in row.bounce_reason, row.bounce_reason
    assert (_NO_CAUSE in row.bounce_reason) is flagged
