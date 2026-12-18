"""Each until cycle logs its GitHub spend, and the repeated reads stop repeating (GRPH-2635).

Before, one 10-minute sample (16:54–17:04 UTC; not remeasured — this change is not
deployed): 32 GraphQL points (~190/hour); `gh auth status` 42 runs; `gh pr list
--state merged --limit 200` 17 runs; `gh pr list --state all` 9 runs.

After, what these tests pin: `gh auth status` at most once per process per host
until a credential failure; an unchanged merged or all-state listing is one
conditional REST GET, and a 304 costs no GraphQL points and no REST quota; each
cycle logs the `gh api rate_limit` difference. Unread is null, not zero.

Sabotage: drop the `_listings[key] = ...` store in `github_budget.listing`. The
304 test fails because nothing is cached and a second full GET is made.
"""
from __future__ import annotations

import json
import subprocess
from pathlib import Path

from gbfleet import github_budget, propose, until, until_merge, until_notices
from gbfleet import worktree as wt_mod

from tests.test_supervisor import KEY, _factory
from tests.test_until import _clients

LINE = {"id": "GRPH-L1", "key": "GRPH-L1"}


def _limits(g_used: int, r_used: int, *, limit: int = 5000) -> str:
    return json.dumps({"resources": {
        "graphql": {"limit": limit, "used": g_used, "remaining": limit - g_used, "reset": 1},
        "core": {"limit": limit, "used": r_used, "remaining": limit - r_used, "reset": 1},
    }})


def test_a_cycle_whose_fake_gh_reports_rate_limit_used_before_and_after_logs_the_difference(
        git_repo, tmp_path, scripts, state, monkeypatch):
    """The cycle event carries the spend. Dropping `meter` from `_cycle` leaves no such event."""
    events: list[tuple[str, dict]] = []
    monkeypatch.setattr(until.observe, "emit", lambda kind, **kw: events.append((kind, kw)))
    seen = {"n": 0}

    def run(argv, **_kw):
        # The first cycle reads 10 then 25. Later cycles stick on 25, so one event
        # has the difference and the rest are a quiet follow-up, not a second sample.
        step = min(seen["n"], 1)
        seen["n"] += 1
        body = _limits(10, 4) if step == 0 else _limits(25, 9)
        return subprocess.CompletedProcess(argv, 0, body, "")

    monkeypatch.setattr(github_budget, "_RUN", run)
    monkeypatch.setattr(github_budget, "snapshot", github_budget.read_rate_limit)
    workspace = tmp_path / "ws"
    backlog = [{"id": "GRPH-1", "status": "next", "line_id": "GRPH-L1",
                "description": "## Acceptance\n- ok\n", "touchpoints": ["a.py"]}]
    planner, supervisor = _clients(workspace, maintenance_line=LINE, clusters=1,
                                   cluster_items=[["GRPH-1"]], backlog=backlog)
    result = until.run(
        git_repo, _factory(scripts, "works_then_exits"),
        planner, supervisor, api_key=KEY, server="http://gb.invalid", adapter="fake",
        state=state, workspace=workspace, poll=0, sleep=lambda _: None, empty_ticks=3,
        line="", limits=until.Limits(max_workers=1),
    )
    assert result.spawned >= 1, result.as_json()
    names = [name for name, _ in events]
    assert names.index("cycle") < names.index("delegated")
    budget = [fields for name, fields in events
              if name == "cycle" and fields.get("graphql_used") == 15]
    assert len(budget) == 1, [fields for name, fields in events if name == "cycle"]
    hit = budget[0]
    assert hit["rest_used"] == 5
    assert hit["graphql_remaining"] == 4975
    assert hit["rest_remaining"] == 4991
    assert hit["detail"] == "github rate limit for this cycle"
    assert "calls" not in hit and "over_share" not in hit

    # Under a tenth of a 100-point hour is not this. 40 points is, and the kinds are named.
    seen["n"] = 0

    def over(argv, **_kw):
        step = min(seen["n"], 1)
        seen["n"] += 1
        body = _limits(0, 0, limit=100) if step == 0 else _limits(40, 0, limit=100)
        return subprocess.CompletedProcess(argv, 0, body, "")

    monkeypatch.setattr(github_budget, "_RUN", over)
    before = len(events)
    with github_budget.meter(git_repo):
        github_budget.note_call(("pr", "view"))
        github_budget.note_call(("pr", "view"))
    fields = events[before][1]
    assert fields["graphql_used"] == 40
    assert fields["over_share"] == ["graphql"]
    assert fields["calls"] == {"pr view": 2}

    # A probe that did not answer is unread. Zero would say the cycle was free.
    def unread(*_a, **_k):
        return subprocess.CompletedProcess(["gh"], 1, "", "boom")

    monkeypatch.setattr(github_budget, "_RUN", unread)
    before = len(events)
    with github_budget.meter(git_repo):
        pass
    missed = events[before][1]
    assert missed["graphql_used"] is None and missed["rest_used"] is None
    assert missed["graphql_remaining"] is None and missed["rest_remaining"] is None
    assert missed["detail"] == "github rate limit unread"


def test_a_second_auth_check_in_one_run_makes_no_gh_auth_status_call(monkeypatch, tmp_path: Path):
    """`gh_logged_in` and the uncovered-head opener share one probe per host."""
    seen: list[list[str]] = []

    def run(argv, **_kw):
        seen.append(list(argv))
        if list(argv[:3]) == ["git", "remote", "get-url"]:
            return subprocess.CompletedProcess(argv, 0, "https://github.com/o/r.git\n", "")
        if list(argv[:3]) == ["gh", "auth", "status"]:
            return subprocess.CompletedProcess(argv, 0, "", "Token: gho_secret")
        raise AssertionError(argv)

    monkeypatch.setattr(wt_mod.subprocess, "run", run)
    monkeypatch.setattr(until_merge, "_forge_remote", lambda _repo: True)
    monkeypatch.setattr(propose, "find", lambda: "/usr/bin/gh")
    monkeypatch.setattr(propose, "title_subject", lambda *_a, **_k: "subj")
    monkeypatch.setattr(propose, "describe", lambda *_a, **_k: ("title", "body"))
    monkeypatch.setattr(propose, "propose", lambda *_a, **_k: propose.Proposed(branch="gb/x"))

    assert wt_mod.gh_logged_in(tmp_path) is True
    assert wt_mod.gh_logged_in(tmp_path) is True
    assert until_merge._open_pr_for_uncovered_head(
        tmp_path, {"id": "GRPH-1"}, "gb/x", "a" * 40, "main", None, set()) is False
    assert until_merge._open_pr_for_uncovered_head(
        tmp_path, {"id": "GRPH-1"}, "gb/x", "a" * 40, "main", None, set()) is False
    auth = [argv for argv in seen if argv[:3] == ["gh", "auth", "status"]]
    assert auth == [["gh", "auth", "status"]]
    assert all("gho_secret" not in " ".join(argv) for argv in seen)


def test_a_conditional_listing_answered_304_reuses_the_cached_rows(monkeypatch, tmp_path: Path):
    """`merged_prs` and `_wave_prs` both reuse a 304. A second full GET fails this."""
    landed = {
        "number": 7,
        "html_url": "https://github.com/o/r/pull/7",
        "state": "closed",
        "merged_at": "2026-01-01T00:00:00Z",
        "merge_commit_sha": "abc123",
        "head": {"ref": "gb/w-1", "sha": "a" * 40},
        "title": "landed",
    }
    closed = {
        "number": 8,
        "html_url": "https://github.com/o/r/pull/8",
        "state": "closed",
        "merged_at": None,
        "head": {"ref": "gb/w-2", "sha": "b" * 40},
        "title": "closed",
    }
    body = json.dumps([landed, closed])
    calls: list[list[str]] = []

    def run(argv, **_kw):
        calls.append(list(argv))
        blob = " ".join(argv)
        if "If-None-Match" in blob:
            return subprocess.CompletedProcess(
                argv, 1, 'HTTP/2.0 304 Not Modified\r\nETag: "abc"\r\n\r\n', "gh: HTTP 304")
        stdout = f'HTTP/2.0 200 OK\r\nETag: "abc"\r\n\r\n{body}'
        return subprocess.CompletedProcess(argv, 0, stdout, "")

    monkeypatch.setattr(propose.subprocess, "run", run)
    first = propose.merged_prs(tmp_path)
    second = propose.merged_prs(tmp_path)
    assert first == second
    assert first == [{
        "number": 7,
        "url": "https://github.com/o/r/pull/7",
        "headRefName": "gb/w-1",
        "headRefOid": "a" * 40,
    }]
    all_first = until_notices._wave_prs(tmp_path)
    all_second = until_notices._wave_prs(tmp_path)
    assert all_first == all_second
    assert [row["headRefName"] for row in all_first] == ["gb/w-1", "gb/w-2"]
    assert [row["state"] for row in all_first] == ["MERGED", "CLOSED"]

    def _full(state: str) -> list[list[str]]:
        return [argv for argv in calls
                if f"state={state}" in " ".join(argv) and "If-None-Match" not in " ".join(argv)]

    def _cond(state: str) -> list[list[str]]:
        return [argv for argv in calls
                if f"state={state}" in " ".join(argv) and "If-None-Match" in " ".join(argv)]

    assert len(_full("closed")) == 1 and len(_cond("closed")) == 1
    assert len(_full("all")) == 1 and len(_cond("all")) == 1
    assert any('If-None-Match: "abc"' in argv for argv in _cond("closed"))
