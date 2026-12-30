"""GRPH-1757: a third-party preview status does not bounce a green Actions rollup.

Sabotage: make `propose.is_actions_job` return True for every dict and
`test_external_status_red_does_not_bounce` fails — the Unkey status is then an
Actions failure, `ci_rollup` answers red, and the row is bounced.
"""
from __future__ import annotations

import json
import subprocess
from pathlib import Path

from gbfleet import propose, until
from gbfleet import until_merge
from gbfleet.until import _ci_attested

ROW = {"id": "GRPH-1", "branch": "gb/x"}
HEAD = "abcdef1234567890"
UNKEY = "Unkey / graphban-console/console - preview"

ACTIONS_OK = {
    "__typename": "CheckRun",
    "name": "CI",
    "workflowName": "CI",
    "status": "COMPLETED",
    "conclusion": "SUCCESS",
    "detailsUrl": "https://github.com/o/r/actions/runs/1/job/2",
}
UNKEY_STATUS = {
    "__typename": "StatusContext",
    "context": UNKEY,
    "state": "FAILURE",
    "targetUrl": "https://app.unkey.com/deployments/x",
}
UNKEY_CHECK_RUN = {
    "__typename": "CheckRun",
    "name": UNKEY,
    "workflowName": "",
    "status": "COMPLETED",
    "conclusion": "FAILURE",
    "detailsUrl": "https://app.unkey.com/deployments/x",
}
ACTIONS_FAIL = {
    "__typename": "CheckRun",
    "name": "fleet-tests",
    "workflowName": "CI",
    "status": "COMPLETED",
    "conclusion": "FAILURE",
    "detailsUrl": "https://github.com/o/r/actions/runs/1/job/9",
}


def _events(monkeypatch):
    seen = []
    monkeypatch.setattr(until.observe, "emit", lambda ev, **kw: seen.append((ev, kw)))
    return seen


class _Planner:
    def __init__(self):
        self.calls: list[tuple[str, dict]] = []

    def call(self, tool, /, **args):
        self.calls.append((tool, args))
        return {}


#: The sentence `github_pulls.view` writes when the status route is refused.
UNREAD = "commit statuses could not be read (Commit statuses: Read)"


def _gh(monkeypatch, rollup, *, rules=None, rules_rc=0, statuses_unread=""):
    """A fake `gh`: `pr view` returns the rollup; the rules endpoint returns `rules`.

    `rules is None` with `rules_rc == 0` is a successful read of no required checks.
    A non-zero `rules_rc` is an unreadable required set, which is not that.
    `statuses_unread` is the view's `statusesUnread` field (GRPH-3382).
    """
    def fake(repo, *args, **kw):
        if args[:2] == ("pr", "view"):
            body_obj = {
                "headRefOid": HEAD,
                "baseRefName": "main",
                "statusCheckRollup": rollup,
            }
            if statuses_unread:
                body_obj["statusesUnread"] = statuses_unread
            body = json.dumps(body_obj)
            return subprocess.CompletedProcess(args, 0, body, "")
        joined = " ".join(str(a) for a in args)
        if args and args[0] == "api" and "rules/branches" in joined:
            if rules_rc != 0:
                return subprocess.CompletedProcess(args, rules_rc, "", "rules unread")
            body = json.dumps([] if rules is None else rules)
            return subprocess.CompletedProcess(args, 0, body, "")
        return subprocess.CompletedProcess(args, 1, "", "unexpected " + joined)

    monkeypatch.setattr(propose, "find", lambda: "/usr/bin/gh")
    monkeypatch.setattr(propose, "_gh", fake)
    # The suite pins ci_verdict to unknown so no test shells out. This one is the reading.
    monkeypatch.setattr(until_merge, "ci_verdict",
                        lambda repo, branch: propose.ci_rollup(repo, branch))


def _rules(*contexts: str) -> list[dict]:
    return [{
        "type": "required_status_checks",
        "parameters": {"required_status_checks": [{"context": c} for c in contexts]},
    }]


def _attested(monkeypatch, rollup, **kw):
    _gh(monkeypatch, rollup, **kw)
    seen = _events(monkeypatch)
    planner = _Planner()
    got = _ci_attested([ROW], Path("."), set(), planner=planner, agent_id="GRPH-P1")
    return got, seen, planner


def test_a_slashed_base_is_percent_encoded_on_the_rules_path(monkeypatch):
    """The rules call is one path segment. A raw slash splits `release/…` into two.

    This is the call `ci_rollup` makes, not only `_branch_path`. Dropping the
    encoding and passing the branch through leaves this assertion red.
    """
    seen: list[tuple] = []

    def fake(repo, *args, **kw):
        seen.append(args)
        if args[:2] == ("pr", "view"):
            body = json.dumps({
                "headRefOid": HEAD,
                "baseRefName": "release/2026.11.30",
                "statusCheckRollup": [ACTIONS_OK, UNKEY_STATUS],
            })
            return subprocess.CompletedProcess(args, 0, body, "")
        return subprocess.CompletedProcess(args, 0, "[]", "")

    monkeypatch.setattr(propose, "find", lambda: "/usr/bin/gh")
    monkeypatch.setattr(propose, "_gh", fake)
    state, head, job = propose.ci_rollup(Path("."), "gb/x")
    assert (state, head, job) == ("external", HEAD, UNKEY)
    api = next(a for a in seen if a and a[0] == "api")
    assert api[-1] == "repos/{owner}/{repo}/rules/branches/release%2F2026.11.30"
    assert propose._branch_path("a b") == "a%20b"


def test_external_status_red_does_not_bounce(monkeypatch):
    for shape in (UNKEY_STATUS, UNKEY_CHECK_RUN):
        got, seen, planner = _attested(monkeypatch, [ACTIONS_OK, shape])
        assert got == ([ROW], [], []), shape
        assert not any(tool == "bounce" for tool, _ in planner.calls)
        logged = [(ev, kw) for ev, kw in seen if ev == "ci_red_external"]
        assert logged, seen
        assert UNKEY in logged[0][1]["job"]
        assert UNKEY in logged[0][1]["detail"]
        assert "review_ci_red_bounced" not in [ev for ev, _ in seen]
        assert propose.ci_green(Path("."), "gb/x", HEAD) is False


def test_a_failing_actions_job_still_bounces(monkeypatch):
    got, seen, planner = _attested(
        monkeypatch, [ACTIONS_FAIL, {**UNKEY_STATUS, "state": "SUCCESS"}])
    assert got == ([], [], [ROW])
    assert "review_ci_red_bounced" in [ev for ev, _ in seen]
    assert "ci_red_external" not in [ev for ev, _ in seen]
    (tool, args), = [c for c in planner.calls if c[0] == "bounce"]
    assert tool == "bounce"
    assert "fleet-tests" in args["reason"]
    assert args["reason"].startswith(until.CI_RED_BOUNCE)
    assert args.get("failure_class") == "delivery"


def test_a_required_external_check_still_bounces(monkeypatch):
    got, seen, planner = _attested(
        monkeypatch, [ACTIONS_OK, UNKEY_STATUS], rules=_rules(UNKEY))
    assert got == ([], [], [ROW])
    assert "ci_red_external" not in [ev for ev, _ in seen]
    (tool, args), = [c for c in planner.calls if c[0] == "bounce"]
    assert UNKEY in args["reason"]


def test_unreadable_required_checks_are_named_and_do_not_bounce(monkeypatch):
    got, seen, planner = _attested(
        monkeypatch, [ACTIONS_OK, UNKEY_STATUS], rules_rc=1)
    assert got == ([ROW], [], [])
    assert not any(tool == "bounce" for tool, _ in planner.calls)
    detail = next(kw["detail"] for ev, kw in seen if ev == "ci_red_external")
    assert "required checks unread" in detail
    assert UNKEY in detail


def test_actions_still_running_waits_on_the_external_status(monkeypatch):
    running = {**ACTIONS_OK, "status": "IN_PROGRESS", "conclusion": ""}
    got, seen, planner = _attested(monkeypatch, [running, UNKEY_STATUS])
    assert got == ([], [ROW], [])
    assert not any(tool == "bounce" for tool, _ in planner.calls)
    assert "review_waits_on_ci" in [ev for ev, _ in seen]
    assert "ci_red_external" not in [ev for ev, _ in seen]


def test_a_green_head_lifts_the_external_hold(monkeypatch):
    seen = _events(monkeypatch)
    planner = _Planner()
    monkeypatch.setattr(until_merge, "ci_verdict", lambda *a: ("green", HEAD, ""))
    row = {**ROW, "blocker": until.external_hold_text(UNKEY)}
    got = _ci_attested([row], Path("."), set(), planner=planner, agent_id="GRPH-P1")
    assert got == ([row], [], [])
    assert not any(tool == "bounce" for tool, _ in planner.calls)
    (tool, args), = planner.calls
    assert tool == "update_item" and args["blocker"] == ""
    assert "ci_red_external_lifted" in [ev for ev, _ in seen]


def test_persistent_external_red_is_a_named_hold_not_a_bounce(monkeypatch):
    _gh(monkeypatch, [ACTIONS_OK, UNKEY_STATUS])
    seen = _events(monkeypatch)
    planner = _Planner()
    logged: set = set()
    for _ in range(until.EXTERNAL_RED_HOLD_AFTER - 1):
        got = _ci_attested([ROW], Path("."), logged, planner=planner, agent_id="GRPH-P1")
        assert got == ([ROW], [], [])
        assert not any(tool == "bounce" for tool, _ in planner.calls)
    got = _ci_attested([ROW], Path("."), logged, planner=planner, agent_id="GRPH-P1")
    assert got == ([], [ROW], [])
    assert not any(tool == "bounce" for tool, _ in planner.calls)
    holds = [args for tool, args in planner.calls if tool == "update_item"]
    assert holds
    blocker = holds[-1]["blocker"]
    assert UNKEY in blocker
    assert until.EXTERNAL_HOLD_MARK in blocker
    assert not until.is_builder_ci_blocker(blocker)
    assert "ci_red_external_hold" in [ev for ev, _ in seen]
    # The same head does not bounce, and does not write the hold again.
    again = _ci_attested([ROW], Path("."), logged, planner=planner, agent_id="GRPH-P1")
    assert again == ([], [ROW], [])
    assert [tool for tool, _ in planner.calls].count("update_item") == 1
    assert not any(tool == "bounce" for tool, _ in planner.calls)


def test_unread_statuses_are_named_on_the_drain(monkeypatch):
    """GRPH-3382. The view's `statusesUnread` is a drain line, not a field nothing reads.

    Sabotage: drop the `statuses_unread` emit in `_ci_attested`. This assertion goes red.
    """
    got, seen, planner = _attested(
        monkeypatch, [ACTIONS_OK], statuses_unread=UNREAD)
    assert got == ([ROW], [], [])
    assert propose.ci_rollup(Path("."), "gb/x") == ("green", HEAD, "")
    assert propose.ci_green(Path("."), "gb/x", HEAD) is True
    assert propose.ci_rollup.statuses_note == UNREAD
    named = [kw["detail"] for ev, kw in seen if ev == "statuses_unread"]
    assert named and UNREAD in named[0]
    assert not any(tool == "bounce" for tool, _ in planner.calls)


def test_a_missing_required_status_is_not_merge_ready(monkeypatch):
    """A required context absent from an unread-statuses rollup holds the drain.

    The check-runs passed. Without this, `ci_rollup` is green and the row is ready.
    Sabotage: delete the `missing` return in `ci_rollup`. Both assertions go red.
    """
    got, seen, planner = _attested(
        monkeypatch, [ACTIONS_OK], rules=_rules("ci/circleci"),
        statuses_unread=UNREAD)
    assert got == ([], [ROW], [])
    assert propose.ci_rollup(Path("."), "gb/x") == ("pending", HEAD, "ci/circleci")
    assert propose.ci_green(Path("."), "gb/x", HEAD) is False
    waits = [kw["detail"] for ev, kw in seen if ev == "review_waits_on_ci"]
    assert waits and UNREAD in waits[0] and "ci/circleci" in waits[0]
    assert not any(tool == "bounce" for tool, _ in planner.calls)


def test_a_required_context_the_check_runs_covered_stays_green(monkeypatch):
    got, seen, _planner = _attested(
        monkeypatch, [ACTIONS_OK], rules=_rules("CI"), statuses_unread=UNREAD)
    assert propose.ci_rollup(Path("."), "gb/x") == ("green", HEAD, "")
    assert got == ([ROW], [], [])
    assert any(UNREAD in kw.get("detail", "") for ev, kw in seen if ev == "statuses_unread")


def test_unread_statuses_with_no_checks_and_nothing_required_stay_unknown(monkeypatch):
    _gh(monkeypatch, [], statuses_unread=UNREAD)
    assert propose.ci_rollup(Path("."), "gb/x") == ("unknown", HEAD, "")
    assert propose.ci_rollup.statuses_note == UNREAD


def test_an_unread_required_status_holds_even_with_no_check_runs(monkeypatch):
    got, _seen, planner = _attested(
        monkeypatch, [], rules=_rules("ci/circleci"), statuses_unread=UNREAD)
    assert propose.ci_rollup(Path("."), "gb/x") == ("pending", HEAD, "ci/circleci")
    assert propose.ci_green(Path("."), "gb/x", HEAD) is False
    assert got == ([], [ROW], [])
    assert not any(tool == "bounce" for tool, _ in planner.calls)


def test_a_failed_actions_job_stays_red_when_statuses_are_unread(monkeypatch):
    got, seen, planner = _attested(
        monkeypatch, [ACTIONS_FAIL], rules=_rules("ci/circleci"),
        statuses_unread=UNREAD)
    assert got == ([], [], [ROW])
    assert any(tool == "bounce" for tool, _ in planner.calls)
    assert any(ev == "statuses_unread" and UNREAD in kw["detail"] for ev, kw in seen)
