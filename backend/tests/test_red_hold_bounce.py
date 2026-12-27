"""GRPH-2827 — a late red CI run on a superseded head does not bounce a hold on the newer one.

Seen on GRPH-2800: reviewers held NOT YET on head B, waiting for its CI. A run started on the
older push A finished red. `attest_ci.post_head` wrote `head_commit = A`, the hold (matched by
the set of known heads, which did not change) then read as held on A, and `bounce_on_red_hold`
bounced the item for a head nobody was waiting on.
"""
from __future__ import annotations

from app.services import fleet as fleet_svc
from app.services import items as items_svc
from app.services.items import COMMITTED_MARKER
from tests.test_claim_review_not_yet import _park, _ready
from tests.test_delegation import (  # noqa: F401 — fixtures
    _mcp, _ok, _stored, db, key, proj)
from tests.test_review_needs_person_red_ci import JOBS, RUN

OLD = "a" * 40  # push A
NEW = "d" * 40  # push B


def _pushed_a_then_b(client, key, db) -> tuple[str, str]:
    planner, item = _ready(client, key, db)
    row = _stored(db, item)
    who = row.built_by or "child"
    row.evidence = items_svc.append_evidence(row.evidence, [
        {"kind": "note", "detail": f"{COMMITTED_MARKER}{OLD} on `gb/p95` by {who}"},
        {"kind": "note", "detail": f"{COMMITTED_MARKER}{NEW} on `gb/p95` by {who}"},
    ])
    row.head_commit = NEW
    db.commit()
    return planner, item


def _red(client, key, item, commit: str) -> None:
    _ok(_mcp(client, key, "update_item", {"id": item, "head_commit": commit}))
    _ok(_mcp(client, key, "update_item", {"id": item, "evidence": [{
        "kind": "attestation", "adapter": "github-actions", "commit": commit,
        "run_ref": RUN, "branch": "gb/p95",
        "predicates": [{"name": items_svc.CI_PREDICATE, "passed": False, "detail": JOBS}]}]}))


def test_a_late_red_run_on_the_older_push_leaves_the_hold_on_the_newer_one(
        client, key, proj, db):
    """Sabotage: drop the newest-head checks (`superseded_head` in `update_item` and the
    `newest_pushed_head` guard in `bounce_on_red_hold`). The row is bounced for A."""
    planner, item = _pushed_a_then_b(client, key, db)
    _park(client, key, proj, db, planner, item)
    assert fleet_svc.held_for_ci(_stored(db, item)) == NEW

    _red(client, key, item, OLD)

    row = _stored(db, item)
    assert row.status == "review", (row.status, row.bounce_reason)
    assert not row.bounce_reason
    assert row.head_commit == NEW
    # Still held on B: its own CI is the answer the reviewers wait for.
    assert fleet_svc.held_for_ci(row) == NEW


def test_a_red_run_on_the_newest_push_still_bounces(client, key, proj, db):
    planner, item = _pushed_a_then_b(client, key, db)
    _park(client, key, proj, db, planner, item)

    _red(client, key, item, NEW)

    row = _stored(db, item)
    assert row.status == "next", row.status
    assert row.bounce_reason.startswith(fleet_svc.CI_RED_BOUNCE_PREFIX), row.bounce_reason
    assert NEW[:12] in row.bounce_reason


def test_superseded_head_names_only_an_older_recorded_push(client, key, db):
    _planner, item = _pushed_a_then_b(client, key, db)
    row = _stored(db, item)
    assert items_svc.superseded_head(row, OLD)
    assert items_svc.superseded_head(row, OLD[:12])
    assert not items_svc.superseded_head(row, NEW)
    # A commit no push note names (a merge CI made) still moves the head.
    assert not items_svc.superseded_head(row, "e" * 40)


def test_a_red_run_on_the_older_push_does_not_bounce_even_with_the_column_moved_back(
        client, key, proj, db):
    """The bounce guard on its own. `head_commit` was moved back by a writer that did not go
    through `update_item` (or before this fix shipped), so the hold reads as held on A.
    Sabotage: drop the `newest_pushed_head` guard in `bounce_on_red_hold`. The row bounces."""
    planner, item = _pushed_a_then_b(client, key, db)
    _park(client, key, proj, db, planner, item)
    row = _stored(db, item)
    row.head_commit = OLD
    db.commit()
    assert fleet_svc.held_for_ci(_stored(db, item)) == OLD

    _ok(_mcp(client, key, "update_item", {"id": item, "evidence": [{
        "kind": "attestation", "adapter": "github-actions", "commit": OLD,
        "run_ref": RUN, "branch": "gb/p95",
        "predicates": [{"name": items_svc.CI_PREDICATE, "passed": False, "detail": JOBS}]}]}))

    row = _stored(db, item)
    assert row.status == "review", (row.status, row.bounce_reason)
    assert not row.bounce_reason


def _red_with(client, key, item, commit: str, detail: str) -> None:
    _ok(_mcp(client, key, "update_item", {"id": item, "head_commit": commit}))
    _ok(_mcp(client, key, "update_item", {"id": item, "evidence": [{
        "kind": "attestation", "adapter": "github-actions", "commit": commit,
        "run_ref": RUN, "branch": "gb/p95",
        "predicates": [{"name": items_svc.CI_PREDICATE, "passed": False, "detail": detail}]}]}))


KILLED = ("CI failed on gb/p95 at dddddddddddd — failing jobs: backend; timed out: backend "
          "timed out after 40m — killed by its 40-minute timeout-minutes, not a test failure")


def test_a_held_head_whose_jobs_were_only_killed_is_not_bounced(client, key, proj, db):
    """Sabotage: drop the `_only_killed` check in `bounce_on_red_hold`. The row bounces."""
    planner, item = _pushed_a_then_b(client, key, db)
    _park(client, key, proj, db, planner, item)

    _red_with(client, key, item, NEW, KILLED)

    row = _stored(db, item)
    assert row.status == "review", (row.status, row.bounce_reason)
    assert not row.bounce_reason


def test_a_killed_job_beside_a_failing_test_still_bounces(client, key, proj, db):
    planner, item = _pushed_a_then_b(client, key, db)
    _park(client, key, proj, db, planner, item)

    _red_with(client, key, item, NEW, KILLED + "; first failing tests: tests/test_x.py::t")

    assert _stored(db, item).status == "next"
