"""GRPH-2827 — a late red CI run on a superseded head does not bounce a hold on the newer one.

Seen on GRPH-2800: reviewers held NOT YET on head B, waiting for its CI. A run started on the
older push A finished red. `attest_ci.post_head` wrote `head_commit = A`, the hold (matched by
the set of known heads, which did not change) then read as held on A, and `bounce_on_red_hold`
bounced the item for a head nobody was waiting on.
"""
from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

import pytest

from app.services import fleet as fleet_svc
from app.services import items as items_svc
from app.services.items import COMMITTED_MARKER
from tests.test_claim_review_not_yet import _park, _ready, _reviewer, _suite
from tests.test_delegation import (  # noqa: F401 — fixtures
    _agent, _mcp, _ok, _stored, db, key, proj)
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


def _poster(client, key) -> str:
    """The shared key has registered agents, so a gate write must name one (GRPH-3419)."""
    return _agent(client, key, "attest", role_hint="worker",
                  capabilities={"vendor": "test", "instance": "attest"})


def _red(client, key, item, commit: str) -> None:
    who = _poster(client, key)
    _ok(_mcp(client, key, "update_item",
             {"id": item, "head_commit": commit, "agent_id": who}))
    _ok(_mcp(client, key, "update_item", {"id": item, "agent_id": who, "evidence": [{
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

    _ok(_mcp(client, key, "update_item", {"id": item, "agent_id": _poster(client, key),
        "evidence": [{
        "kind": "attestation", "adapter": "github-actions", "commit": OLD,
        "run_ref": RUN, "branch": "gb/p95",
        "predicates": [{"name": items_svc.CI_PREDICATE, "passed": False, "detail": JOBS}]}]}))

    row = _stored(db, item)
    assert row.status == "review", (row.status, row.bounce_reason)
    assert not row.bounce_reason


def _red_with(client, key, item, commit: str, detail: str) -> None:
    who = _poster(client, key)
    _ok(_mcp(client, key, "update_item",
             {"id": item, "head_commit": commit, "agent_id": who}))
    _ok(_mcp(client, key, "update_item", {"id": item, "agent_id": who, "evidence": [{
        "kind": "attestation", "adapter": "github-actions", "commit": commit,
        "run_ref": RUN, "branch": "gb/p95",
        "predicates": [{"name": items_svc.CI_PREDICATE, "passed": False, "detail": detail}]}]}))


KILLED = ("CI failed on gb/p95 at dddddddddddd — failing jobs: backend; timed out: backend "
          "timed out after 40m — killed by its 40-minute timeout-minutes, not a test failure")


class _Box:
    """The drain's CI gate on the real server's rows. Only GitHub is faked: one job, stopped by
    its timeout, red on every read (GRPH-3211)."""

    LOG = ("2026-12-27T00:00:00.0Z ##[error]The job has exceeded the maximum execution time of "
           "40 minutes\n2026-12-27T00:00:00.0Z ##[error]The operation was canceled.\n")

    def __init__(self, client, key, monkeypatch, repo):
        src = Path(__file__).resolve().parents[2] / "fleet" / "src"
        if str(src) not in sys.path:
            sys.path.insert(0, str(src))
        from gbfleet import propose, until_merge, until_review
        self.review, self.merge = until_review, until_merge
        self.client, self.key, self.repo = client, key, repo
        self.reruns: list = []
        # Job ids are stable within an attempt; a rerun GitHub took opens a new attempt
        # that lists the job under a fresh id (GRPH-3333). new_attempt() models that
        # finished rerun, so its red is "red again", not the old attempt still listed.
        self.job_id = 7
        monkeypatch.setattr(propose, "_gh", self._gh)
        monkeypatch.setattr(propose, "_pr_view", self._pr_view)
        monkeypatch.setattr(until_merge, "ci_verdict", lambda *a: ("red", NEW, "backend"))

    def new_attempt(self):
        self.job_id += 1

    def _pr_view(self, *a, **k):
        return self._done(json.dumps({"statusCheckRollup": [{
            "name": "backend", "workflowName": "CI", "conclusion": "CANCELLED",
            "detailsUrl": f"https://github.com/o/r/actions/runs/9/job/{self.job_id}"}]}))

    @staticmethod
    def _done(out: str) -> subprocess.CompletedProcess:
        return subprocess.CompletedProcess([], 0, out, "")

    def _gh(self, repo, *args, **kw):
        if args[0] == "run":
            self.reruns.append(args)
        return self._done(self.LOG)

    def call(self, tool, /, **args):
        return _ok(_mcp(self.client, self.key, tool, args))

    def row(self, item) -> dict:
        row, = [r for r in self.call("search_items", status="review", fields="full")["results"]
                if r["id"] == item]
        return row

    def drain(self, item, agent_id) -> tuple[list, list, list]:
        """One pass of a drain that has just started: it remembers nothing of the last one."""
        return tuple([r["id"] for r in part] for part in self.merge._ci_attested(
            [self.row(item)], self.repo, set(), planner=self, agent_id=agent_id))


def test_a_held_head_whose_jobs_were_only_killed_gets_its_one_rerun_then_goes_back(
        client, key, proj, db, monkeypatch, tmp_path):
    """GRPH-3211. Sabotage: drop `_only_killed` in `bounce_on_red_hold` and the row bounces on
    the first red. Drop `killed` in the fleet's `review_hold` and the row reads as a person's."""
    planner, item = _pushed_a_then_b(client, key, db)
    r3 = _park(client, key, proj, db, planner, item)
    box = _Box(client, key, monkeypatch, tmp_path)
    assert box.review.review_hold_withheld(box.row(item))
    assert not box.review.review_held_for_rerun(box.row(item))

    _red_with(client, key, item, NEW, KILLED)

    # Left for the drain, which can see it is not a person's; no reviewer is handed it.
    row = box.row(item)
    assert box.review.review_held_for_rerun(row), row.get("review_needs_person")
    assert not box.review.review_needs_person(row)
    assert not _ok(_mcp(client, key, "claim_review", {"agent_id": r3}))["claimed"]

    assert box.drain(item, planner) == ([], [item], [])
    assert len(box.reruns) == 1
    assert _stored(db, item).status == "review"
    assert box.review.review_held_for_rerun(box.row(item))  # the rerun's note does not lose it
    assert not _ok(_mcp(client, key, "claim_review", {"agent_id": r3}))["claimed"]

    # GRPH-3333: a pass that still reads the old attempt's killed job (the same job id the
    # rerun asked for) waits — it is not a second red, and it does not rerun again.
    assert box.drain(item, planner) == ([], [item], [])
    assert len(box.reruns) == 1
    assert _stored(db, item).status == "review"

    # The rerun's own attempt finished red under a new job id: back to its author,
    # and not rerun a second time.
    box.new_attempt()
    _red_with(client, key, item, NEW, KILLED)
    assert box.drain(item, planner) == ([], [], [item])
    assert len(box.reruns) == 1
    stored = _stored(db, item)
    assert stored.status == "next"
    assert "already rerun once at this head" in stored.bounce_reason, stored.bounce_reason


def test_a_green_rerun_of_a_killed_head_releases_the_hold(
        client, key, proj, db, monkeypatch, tmp_path):
    planner, item = _pushed_a_then_b(client, key, db)
    r3 = _park(client, key, proj, db, planner, item)
    box = _Box(client, key, monkeypatch, tmp_path)
    _red_with(client, key, item, NEW, KILLED)
    assert box.drain(item, planner) == ([], [item], [])

    _ok(_mcp(client, key, "update_item",
             {"id": item, "evidence": [_suite(NEW)], "agent_id": r3}))

    assert not box.review.review_hold_withheld(box.row(item))
    assert _ok(_mcp(client, key, "claim_review", {"agent_id": r3}))["claimed"]


def test_a_saved_pass_whose_ci_was_only_killed_gets_its_one_rerun_then_goes_back(
        client, key, proj, db, monkeypatch, tmp_path):
    """The other hold: a reviewer passed the head and waits on its CI (`review_wait`)."""
    from app.config import settings
    planner, item = _pushed_a_then_b(client, key, db)
    row = _stored(db, item)
    row.evidence = items_svc.append_evidence(row.evidence, [
        {"kind": "note", "detail": f"{items_svc.CUT_FROM_MARKER}{'e' * 40}"}])
    db.commit()
    monkeypatch.setattr(settings, "pr_cooldown_seconds", 600)
    who = _reviewer(client, key, proj, db, planner, "passes")
    assert _ok(_mcp(client, key, "claim_review", {"agent_id": who}))["claimed"]
    _mcp(client, key, "sign_off", {"id": item, "agent_id": who, "commit": NEW, "evidence": [
        {"kind": "test", "detail": "test_real: a live check after the release"}]})
    assert fleet_svc.review_wait(_stored(db, item))["state"] == "waiting"
    box = _Box(client, key, monkeypatch, tmp_path)
    assert box.review.review_hold_withheld(box.row(item))

    _red_with(client, key, item, NEW, KILLED)

    assert not box.review.review_hold_withheld(box.row(item))
    assert box.drain(item, planner) == ([], [item], [])
    assert len(box.reruns) == 1

    # GRPH-3333: while the check list still shows the job id the rerun asked for, that is
    # the old attempt — the head waits, it is not a second red.
    assert box.drain(item, planner) == ([], [item], [])
    assert len(box.reruns) == 1

    # The rerun's own attempt finished red under a new job id.
    box.new_attempt()
    _red_with(client, key, item, NEW, KILLED)
    assert box.drain(item, planner) == ([], [], [item])
    assert len(box.reruns) == 1
    assert _stored(db, item).status == "next"


@pytest.mark.parametrize("real", [
    "first failing tests: tests/test_x.py::t",
    "no failing test named: frontend: Process completed with exit code 1."])
def test_a_killed_job_beside_a_real_failure_still_bounces(client, key, proj, db, real):
    """Sabotage: drop either mark in `_only_killed`. That case stays in review."""
    planner, item = _pushed_a_then_b(client, key, db)
    _park(client, key, proj, db, planner, item)

    _red_with(client, key, item, NEW, f"{KILLED}; {real}")

    assert _stored(db, item).status == "next"
