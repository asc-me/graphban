"""A review row whose PR never gets CI bounces instead of waiting (GRPH-2591).

GitHub runs no pull_request workflow on a conflicted PR, and a clean PR can sit
with no run registered at all. `sign_off` still wants `suite_green`, so the
drain used to log `review_waits_on_ci` on every pass.

Sabotage: make `pr_conflicts` return False — the DIRTY row waits, because the
merge state was not read. Make `no_ci_expired` return False — the clean row
past the window waits, because the no-run check was skipped. Each failure is
the row sitting in the CI wait, not a bounce. Pass `allow_no_run=True` from
`_ci_attested` for every row — the clean PR whose ledger is not waiting gets
bounced. Delete `if review_held(row): return False` — the DIRTY PR a live
reviewer holds gets bounced. Drop `kind` from `_bounce_review` — the bounce
calls no longer carry `defect`.
"""
from __future__ import annotations

from pathlib import Path

from gbfleet import propose
from gbfleet import until
from gbfleet import until_merge
from gbfleet.supervisor import Limits
from gbfleet.until import _ci_attested, run
from gbfleet.until_merge import CI_NEVER_RAN_AFTER, ci_never_ran_after
from tests.test_review_skipped_ci_wait import CI_WAIT, _row
from tests.test_supervisor import KEY, _factory
from tests.test_until import _clients

HEAD = "abcdef1234567890abcdef1234567890abcdef12"
OLD = "1111111111111111111111111111111111111111"
NOW = 1_700_000_000.0
WINDOW = 15 * 60


def _waiting_row() -> dict:
    """A head CI has attested before, and not this one, so the ledger waits."""
    return {
        "id": "GRPH-1",
        "branch": "gb/x",
        "head_commit": HEAD,
        "evidence": [{
            "kind": "attestation",
            "commit": OLD,
            "adapter": "github-actions",
            "predicates": [{"name": "suite_green", "passed": True}],
        }],
    }


def _pr(*, status: str = "CLEAN", mergeable: str = "MERGEABLE",
        runs: tuple[dict, ...] = (), age_s: float = 0,
        updated_age_s: float | None = None) -> propose.PrHead:
    updated = None if updated_age_s is None else NOW - updated_age_s
    return propose.PrHead(
        True, mergeable=mergeable, status=status, head=HEAD, base="main",
        runs=runs, pushed_at=NOW - age_s, updated_at=updated)


def _install(monkeypatch, pr: propose.PrHead, *, verdict: tuple[str, str, str] | None = None):
    monkeypatch.setattr(until_merge.time, "time", lambda: NOW)
    monkeypatch.setattr(propose, "pr_head_state", lambda *a, **k: pr)
    monkeypatch.setattr(propose, "rebase_conflicts", lambda *a, **k: ["web/src/App.tsx"])
    if verdict is None:
        verdict = ("unknown", HEAD, "")
    monkeypatch.setattr(until_merge, "ci_verdict", lambda *a: verdict)
    seen: list[tuple[str, dict]] = []
    monkeypatch.setattr(until.observe, "emit", lambda ev, **kw: seen.append((ev, kw)))
    return seen


class _Planner:
    def __init__(self):
        self.calls: list[tuple[str, dict]] = []

    def call(self, tool, /, **args):
        self.calls.append((tool, args))
        return {}


def _bounce(planner: _Planner) -> dict:
    bounces = [args for tool, args in planner.calls if tool == "bounce"]
    assert len(bounces) == 1
    # A bounce with no kind is left out of the review gate rows. Drop `kind`
    # from `_bounce_review` and this fails.
    assert bounces[0].get("kind") == "defect"
    return bounces[0]


def test_the_no_ci_window_defaults_to_fifteen_minutes(monkeypatch):
    monkeypatch.delenv(until_merge.CI_NEVER_RAN_AFTER_ENV, raising=False)
    assert CI_NEVER_RAN_AFTER == WINDOW
    assert ci_never_ran_after() == WINDOW
    monkeypatch.setenv(until_merge.CI_NEVER_RAN_AFTER_ENV, "120")
    assert ci_never_ran_after() == 120
    monkeypatch.setenv(until_merge.CI_NEVER_RAN_AFTER_ENV, "nope")
    assert ci_never_ran_after() == WINDOW


def test_a_dirty_pr_with_no_ci_bounces_on_the_first_pass(monkeypatch):
    """Inside the no-run window, so only the merge-state read can bounce it.

    Sabotage: `pr_conflicts` returns False. This row waits (`review_waits_on_ci`).
    """
    seen = _install(monkeypatch, _pr(status="DIRTY", mergeable="CONFLICTING", age_s=60))
    planner = _Planner()
    row = _waiting_row()
    assert _ci_attested([row], Path("."), set(), planner=planner, agent_id="GRPH-P1") == (
        [], [], [row])
    args = _bounce(planner)
    assert args["id"] == "GRPH-1" and args["agent_id"] == "GRPH-P1"
    assert "behind origin/main with conflicts; the child resolves them first" in args["reason"]
    assert "web/src/App.tsx" in args["reason"]
    assert [ev for ev, _ in seen] == ["review_pr_conflict"]
    assert seen[0][1]["detail"] == args["reason"]


def test_a_conflicting_mergeable_bounces_the_same_way(monkeypatch):
    """`mergeable=CONFLICTING` with a status other than DIRTY is the same conflict."""
    _install(monkeypatch, _pr(status="UNKNOWN", mergeable="CONFLICTING", age_s=60))
    planner = _Planner()
    row = _waiting_row()
    assert _ci_attested([row], Path("."), set(), planner=planner)[2] == [row]
    assert "the child resolves them first" in _bounce(planner)["reason"]


def test_a_clean_pr_with_no_run_after_the_window_bounces(monkeypatch):
    """Sabotage: `no_ci_expired` returns False. This row waits (`review_waits_on_ci`)."""
    seen = _install(monkeypatch, _pr(age_s=WINDOW + 1))
    planner = _Planner()
    row = _waiting_row()
    assert _ci_attested([row], Path("."), set(), planner=planner) == ([], [], [row])
    reason = _bounce(planner)["reason"]
    assert reason.startswith(f"no CI ran for {HEAD[:12]} since ")
    assert "Z (commit time, not push time)" in reason
    assert [ev for ev, _ in seen] == ["review_ci_never_ran"]
    assert "review_waits_on_ci" not in [ev for ev, _ in seen]


def test_no_ci_clock_floors_an_old_commit_on_a_recent_update():
    """committedDate is not push time. A later PR update keeps the window open.

    Sabotage: ignore `updated_at` in `no_ci_clock` and return the commit time.
    The old commit is already past the window, so this returns True.
    """
    recent = _pr(age_s=WINDOW + 3600, updated_age_s=30)
    assert propose.no_ci_expired(recent, now=NOW, window=WINDOW, run_open=False) is False
    quiet = _pr(age_s=WINDOW + 3600, updated_age_s=WINDOW + 10)
    assert propose.no_ci_expired(quiet, now=NOW, window=WINDOW, run_open=False) is True
    commit_only = _pr(age_s=WINDOW + 1)
    assert propose.no_ci_expired(commit_only, now=NOW, window=WINDOW, run_open=False) is True
    _started, source = propose.no_ci_clock(commit_only)
    assert source == "commit"
    _started, source = propose.no_ci_clock(recent)
    assert source == "updated"


def test_an_old_commit_on_a_recently_updated_pr_still_waits(monkeypatch):
    """The caller uses that floor. The row waits; it is not bounced as no CI."""
    seen = _install(monkeypatch, _pr(age_s=WINDOW + 3600, updated_age_s=30))
    planner = _Planner()
    row = _waiting_row()
    assert _ci_attested([row], Path("."), set(), planner=planner) == ([], [row], [])
    assert planner.calls == []
    assert [ev for ev, _ in seen] == ["review_waits_on_ci"]


def test_a_quiet_pr_update_bounces_without_calling_the_clock_commit_time(monkeypatch):
    """Both timestamps are past the window. The later one is the PR update."""
    seen = _install(monkeypatch, _pr(age_s=WINDOW + 3600, updated_age_s=WINDOW + 10))
    planner = _Planner()
    row = _waiting_row()
    assert _ci_attested([row], Path("."), set(), planner=planner) == ([], [], [row])
    reason = _bounce(planner)["reason"]
    assert reason.startswith(f"no CI ran for {HEAD[:12]} since ")
    assert reason.endswith("Z")
    assert "(commit time, not push time)" not in reason
    assert [ev for ev, _ in seen] == ["review_ci_never_ran"]


def test_a_clean_pr_inside_the_window_still_waits(monkeypatch):
    seen = _install(monkeypatch, _pr(age_s=60))
    planner = _Planner()
    row = _waiting_row()
    assert _ci_attested([row], Path("."), set(), planner=planner) == ([], [row], [])
    assert planner.calls == []
    assert [ev for ev, _ in seen] == ["review_waits_on_ci"]


def test_a_clean_pr_with_a_queued_run_is_not_bounced(monkeypatch):
    """Past the window, but a run is queued on this head, so the row still waits."""
    seen = _install(
        monkeypatch,
        _pr(age_s=WINDOW + 60, runs=({"name": "ci", "status": "QUEUED"},)),
    )
    planner = _Planner()
    row = _waiting_row()
    assert _ci_attested([row], Path("."), set(), planner=planner) == ([], [row], [])
    assert planner.calls == []
    assert [ev for ev, _ in seen] == ["review_waits_on_ci"]


def test_a_running_rollup_is_not_bounced_as_no_ci(monkeypatch):
    """The rollup already says the run is in progress, even if the second read is empty."""
    seen = _install(
        monkeypatch, _pr(age_s=WINDOW + 60), verdict=("pending", HEAD, ""))
    planner = _Planner()
    row = {"id": "GRPH-1", "branch": "gb/x", "head_commit": HEAD}
    assert _ci_attested([row], Path("."), set(), planner=planner) == ([], [row], [])
    assert planner.calls == []
    assert [ev for ev, _ in seen] == ["review_waits_on_ci"]


def test_a_clean_pr_with_no_ledger_ci_stays_reviewable(monkeypatch):
    """No CI attestation means the ledger is not waiting. The window does not bounce it.

    A repo with no CI stays reviewable: GitHub's unknown rollup is the whole
    answer, and a bounce here would send every such PR back 15 minutes after
    its head, again on every resubmit.

    Sabotage: in `_ci_attested`, pass `allow_no_run=True` instead of
    `ledger_state == "waiting" and not github_pending`. This row is bounced
    (`review_ci_never_ran`) and is not reviewable.
    """
    seen = _install(monkeypatch, _pr(age_s=WINDOW + 1))
    planner = _Planner()
    row = {"id": "GRPH-1", "branch": "gb/x", "head_commit": HEAD, "evidence": []}
    assert _ci_attested([row], Path("."), set(), planner=planner) == ([row], [], [])
    assert planner.calls == []
    assert [ev for ev, _ in seen] == []


def test_a_dirty_pr_a_live_reviewer_holds_is_not_bounced(monkeypatch):
    """A live `review_claimed_by` is left to that reviewer, even when the PR is DIRTY.

    Sabotage: delete `if review_held(row): return False` in
    `_release_if_ci_will_not_run`. This row is bounced (`review_pr_conflict`)
    on the first pass.
    """
    seen = _install(monkeypatch, _pr(status="DIRTY", mergeable="CONFLICTING", age_s=60))
    planner = _Planner()
    row = _waiting_row()
    row["review_claimed_by"] = "GRPH-R1"
    assert _ci_attested([row], Path("."), set(), planner=planner) == ([], [row], [])
    assert planner.calls == []
    assert [ev for ev, _ in seen] == ["review_waits_on_ci"]


def test_green_ci_does_not_read_the_merge_state(monkeypatch):
    """A green head is not a wait, so a DIRTY answer from the PR is never consulted."""
    calls: list[int] = []

    def _refuse(*_a, **_k):
        calls.append(1)
        return _pr(status="DIRTY", mergeable="CONFLICTING")

    monkeypatch.setattr(until_merge, "ci_verdict", lambda *a: ("green", HEAD, ""))
    monkeypatch.setattr(propose, "pr_head_state", _refuse)
    seen: list[str] = []
    monkeypatch.setattr(until.observe, "emit", lambda ev, **kw: seen.append(ev))
    planner = _Planner()
    row = {"id": "GRPH-1", "branch": "gb/x"}
    assert _ci_attested([row], Path("."), set(), planner=planner) == ([row], [], [])
    assert calls == [] and planner.calls == [] and seen == []


def test_an_unreadable_pr_keeps_waiting(monkeypatch):
    """Not seeing the merge state is not a conflict, and not seeing runs is not 'none'."""
    _install(monkeypatch, propose.PrHead(False))
    planner = _Planner()
    row = _waiting_row()
    got = _ci_attested([row], Path("."), set(), planner=planner)
    assert got == ([], [row], [])
    assert planner.calls == []


def test_a_ci_held_dirty_row_bounces_on_the_first_pass(
    git_repo: Path, tmp_path: Path, scripts, state: Path, monkeypatch,
):
    """The incident: reviewers already said NOT YET, and the drain held for CI.

    That row never reaches `_ci_attested`. The loop reads the PR before it
    records the wait. Sabotage: drop the `_release_if_ci_will_not_run` call in
    the ci-held pass. The drain exits `idle-with-waits` on `review_waits_on_ci`
    and never bounces.
    """
    monkeypatch.setattr(
        propose, "pr_head_state",
        lambda *a, **k: _pr(status="DIRTY", mergeable="CONFLICTING", age_s=60))
    monkeypatch.setattr(propose, "rebase_conflicts", lambda *a, **k: ["web/src/App.tsx"])
    seen: list[tuple[str, dict]] = []
    monkeypatch.setattr(until.observe, "emit", lambda ev, **kw: seen.append((ev, kw)))
    calls: list[str] = []
    workspace = tmp_path / "ws"
    planner, supervisor = _clients(
        workspace, review=[_row(CI_WAIT, CI_WAIT)], calls=calls)
    result = run(
        git_repo, _factory(scripts, "works_then_exits"),
        planner, supervisor, api_key=KEY, server="http://gb.invalid", adapter="fake",
        state=state, workspace=workspace, poll=0, sleep=lambda _: None, empty_ticks=3,
        limits=Limits(max_workers=1),
    )
    assert "bounce" in calls
    conflict = [kw for ev, kw in seen if ev == "review_pr_conflict"]
    assert conflict and "web/src/App.tsx" in conflict[0]["detail"]
    assert "the child resolves them first" in conflict[0]["detail"]
    assert not any("review_waits_on_ci" in w for w in result.wave.review_waits)
    assert result.reason != "idle-with-waits"
