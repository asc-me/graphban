"""Each until cycle logs its GitHub spend, and the repeated reads stop repeating (GRPH-2635).

Before, one 10-minute sample (16:54–17:04 UTC; not remeasured — this change is not
deployed): 32 GraphQL points (~190/hour); `gh auth status` 42 runs; `gh pr list
--state merged --limit 200` 17 runs; `gh pr list --state all` 9 runs.

After, what these tests pin: a confirmed `gh auth status` answer is cached per
host for the run, and a refusal or an unread probe is NOT — the next check asks
again (the bounce at f5b6ffaa cached None and False for the whole run); an
unchanged merged or all-state listing is one conditional REST GET, and a 304
costs no GraphQL points and no REST quota; the merged walk reads past closed
drafts until it has the merged rows it asked for; each cycle logs the
`gh api rate_limit` difference. Unread is null, not zero.

Sabotage: drop the `_listings[key] = ...` store in `github_budget.listing`. The
304 test fails because nothing is cached and a second full GET is made. Cache
every auth answer again (store False/None): the blip and login tests fail
because the second check never probes. Stop the merged walk at `limit` closed
rows: the crowding test fails because the merged head past the drafts is lost.
Drop `env=github_token.env()` from `read_rate_limit`, `gh_logged_in` or
`_wave_prs`: the App-token test sees the person's login on that call.
"""
from __future__ import annotations

import json
import re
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


def _auth_probe_fake(seen: list, answers: list):
    """A `gh auth status` fake that answers each probe in order. An Exception answer
    is raised (a timeout, a missing gh); anything else is the CompletedProcess."""
    probes = {"n": 0}

    def run(argv, **_kw):
        seen.append(list(argv))
        if list(argv[:3]) == ["git", "remote", "get-url"]:
            return subprocess.CompletedProcess(argv, 0, "https://github.com/o/r.git\n", "")
        if list(argv[:3]) == ["gh", "auth", "status"]:
            answer = answers[probes["n"]]
            probes["n"] += 1
            if isinstance(answer, Exception):
                raise answer
            return answer
        raise AssertionError(argv)

    return run, probes


def test_an_unread_auth_probe_then_a_good_one_answers_true_on_the_second_check(
        monkeypatch, tmp_path: Path):
    """The bounce at f5b6ffaa: a first probe that timed out was cached as None for the
    whole run, so one network blip refused PR opens for the rest of a drain. None is
    not an answer worth caching — the second check must probe again."""
    seen: list[list[str]] = []
    run, probes = _auth_probe_fake(seen, [
        subprocess.TimeoutExpired(["gh", "auth", "status"], 30),
        subprocess.CompletedProcess(["gh", "auth", "status"], 0, "", ""),
    ])
    monkeypatch.setattr(wt_mod.subprocess, "run", run)
    assert wt_mod.gh_logged_in(tmp_path) is None
    assert wt_mod.gh_logged_in(tmp_path) is True
    assert probes["n"] == 2


def test_a_refused_auth_probe_then_a_login_answers_true_without_a_restart(
        monkeypatch, tmp_path: Path):
    """The bounce's False case: GH_NOT_LOGGED_IN tells the operator to run `gh auth
    login`, and after they do, the next check must see it — not a cached False."""
    seen: list[list[str]] = []
    run, probes = _auth_probe_fake(seen, [
        subprocess.CompletedProcess(
            ["gh", "auth", "status"], 1, "",
            "You are not logged into any GitHub hosts. To log in, run: gh auth login"),
        subprocess.CompletedProcess(["gh", "auth", "status"], 0, "", ""),
    ])
    monkeypatch.setattr(wt_mod.subprocess, "run", run)
    assert wt_mod.gh_logged_in(tmp_path) is False
    assert wt_mod.gh_logged_in(tmp_path) is True
    assert probes["n"] == 2


def test_a_credential_refusal_forgets_the_cached_login(monkeypatch, tmp_path: Path):
    """A confirmed login IS cached — until a later gh call dies on authentication.
    Then the next check probes again rather than trusting the stale True."""
    seen: list[list[str]] = []
    run, probes = _auth_probe_fake(seen, [
        subprocess.CompletedProcess(["gh", "auth", "status"], 0, "", ""),
        subprocess.CompletedProcess(
            ["gh", "auth", "status"], 1, "",
            "You are not logged into any GitHub hosts. To log in, run: gh auth login"),
    ])
    monkeypatch.setattr(wt_mod.subprocess, "run", run)
    assert wt_mod.gh_logged_in(tmp_path) is True
    assert wt_mod.gh_logged_in(tmp_path) is True
    assert probes["n"] == 1
    github_budget.note_result(subprocess.CompletedProcess(["gh"], 1, "", "bad credentials"))
    assert wt_mod.gh_logged_in(tmp_path) is False
    assert probes["n"] == 2


def test_one_auth_blip_does_not_refuse_the_uncovered_head_opener_for_the_run(
        monkeypatch, tmp_path: Path):
    """CALL. `_open_pr_for_uncovered_head` refuses on `is not True`. With None cached
    for the run (the f5b6ffaa defect) one timeout refused every later pass; the second
    pass must get past the auth check once the probe answers."""
    seen: list[list[str]] = []
    run, probes = _auth_probe_fake(seen, [
        subprocess.TimeoutExpired(["gh", "auth", "status"], 30),
        subprocess.CompletedProcess(["gh", "auth", "status"], 0, "", ""),
    ])
    monkeypatch.setattr(wt_mod.subprocess, "run", run)
    monkeypatch.setattr(until_merge, "_forge_remote", lambda _repo: True)
    monkeypatch.setattr(propose, "find", lambda: "/usr/bin/gh")
    monkeypatch.setattr(propose, "title_subject", lambda *_a, **_k: "subj")
    monkeypatch.setattr(propose, "describe", lambda *_a, **_k: ("title", "body"))
    monkeypatch.setattr(propose, "propose", lambda *_a, **_k: propose.Proposed(
        branch="gb/x", url="https://github.com/o/r/pull/1"))
    row = {"id": "GRPH-1"}
    assert until_merge._open_pr_for_uncovered_head(
        tmp_path, row, "gb/x", "a" * 40, "main", None, set()) is False
    assert until_merge._open_pr_for_uncovered_head(
        tmp_path, row, "gb/x", "a" * 40, "main", None, set()) is True
    assert probes["n"] == 2


def _closed_row(number: int, *, merged: bool = False) -> dict:
    return {
        "number": number,
        "html_url": f"https://github.com/o/r/pull/{number}",
        "state": "closed",
        "merged_at": "2026-01-01T00:00:00Z" if merged else None,
        "merge_commit_sha": "c" * 40 if merged else None,
        "head": {"ref": f"gb/w-{number}", "sha": f"{number:040d}"},
        "title": "landed" if merged else "superseded draft",
    }


def _paged_fake(pages: dict[int, list], calls: list):
    """A REST pulls fake: a full page advertises the next one, as GitHub's Link header does."""
    def run(argv, **_kw):
        calls.append(list(argv))
        match = re.search(r"[?&]page=(\d+)", " ".join(argv))
        page = int(match.group(1)) if match else 1
        rows = pages.get(page, [])
        head = f'HTTP/2.0 200 OK\r\nETag: "p{page}"\r\n'
        if len(rows) >= github_budget.PER_PAGE:
            head += (f'Link: <https://api.github.com/repositories/1/pulls?page={page + 1}>; '
                     f'rel="next"\r\n')
        return subprocess.CompletedProcess(argv, 0, head + "\r\n" + json.dumps(rows), "")

    return run


def test_closed_drafts_do_not_crowd_merged_heads_out_of_the_listing(monkeypatch, tmp_path: Path):
    """The bounce at f5b6ffaa: the merged listing read 200 CLOSED pulls and filtered to
    merged_at, so closed superseded drafts crowded merged PRs out of the window that
    merged_prs and the merged-head check read. The walk keeps going until it has the
    merged rows it asked for."""
    pages = {
        1: [_closed_row(i) for i in range(1, 101)],
        2: [_closed_row(i) for i in range(101, 201)],
        3: [_closed_row(900, merged=True)],
    }
    calls: list[list[str]] = []
    monkeypatch.setattr(propose.subprocess, "run", _paged_fake(pages, calls))
    rows = propose.merged_prs(tmp_path)
    assert [row["number"] for row in rows] == [900]
    assert rows[0]["headRefOid"] == f"{900:040d}"
    assert any("page=3" in " ".join(argv) for argv in calls), (
        "the walk stopped at the closed-draft window instead of reading to the merged head")


def test_the_merged_walk_is_bounded_when_the_drafts_never_end(monkeypatch, tmp_path: Path):
    """A repo whose closed window is all drafts must not read forever: one refresh
    costs at most MAX_PAGES pages, and answers what it found."""
    pages = {page: [_closed_row(page * 100 + i) for i in range(100)]
             for page in range(1, github_budget.MAX_PAGES + 3)}
    calls: list[list[str]] = []
    monkeypatch.setattr(propose.subprocess, "run", _paged_fake(pages, calls))
    assert propose.merged_prs(tmp_path) == []
    gets = [argv for argv in calls if "If-None-Match" not in " ".join(argv)]
    assert len(gets) == github_budget.MAX_PAGES


def test_metered_reads_act_as_the_bound_app_token(monkeypatch, tmp_path: Path):
    """CALL. The cycle's rate-limit read, the auth probe and the prune listing
    overlay the App token, the same way `propose._gh` does. Drop
    `env=github_token.env()` from any of them and that call keeps the person's login."""
    from datetime import datetime, timedelta, timezone

    from gbfleet import github_token

    now = datetime(2026, 12, 23, 12, 0, tzinfo=timezone.utc)
    token = "ghs_meter_overlay"

    class Box:
        def post_github_token(self, **_kw):
            return {
                "token": token,
                "expires_at": (now + timedelta(hours=1)).isoformat().replace("+00:00", "Z"),
                "repository": "acme/widgets",
                "kind": "app",
                "identity": "graphban-drains[bot]",
            }

    github_token.reset()
    monkeypatch.setattr(github_token, "wall_now", lambda: now)
    github_token.bind(Box(), agent_id="GRPH-A1", drain="main", host="box-a")
    seen: list[tuple[list[str], dict | None]] = []

    def run(argv, **kw):
        seen.append((list(argv), kw.get("env")))
        if list(argv[:3]) == ["gh", "auth", "status"]:
            return subprocess.CompletedProcess(argv, 0, "", "")
        if argv and "rate_limit" in argv:
            return subprocess.CompletedProcess(argv, 0, _limits(1, 1), "")
        body = 'HTTP/2.0 200 OK\r\nETag: "e"\r\n\r\n[]'
        return subprocess.CompletedProcess(argv, 0, body, "")

    try:
        monkeypatch.setattr(wt_mod.subprocess, "run", run)
        monkeypatch.setattr(until_notices.subprocess, "run", run)
        monkeypatch.setattr(github_budget, "_RUN", run)
        assert wt_mod.gh_logged_in(tmp_path) is True
        assert until_notices._wave_prs(tmp_path) == []
        got = github_budget.read_rate_limit(tmp_path)
        assert got is not None and got["graphql"]["used"] == 1
    finally:
        github_token.reset()

    kinds = {"auth": False, "listing": False, "rate": False}
    gh = [(argv, env) for argv, env in seen if argv and argv[0] == "gh"]
    assert gh, seen
    for argv, env in gh:
        assert env is not None and env.get("GH_TOKEN") == token, argv
        if argv[:3] == ["gh", "auth", "status"]:
            kinds["auth"] = True
        elif "rate_limit" in argv:
            kinds["rate"] = True
        elif "api" in argv:
            kinds["listing"] = True
    assert kinds == {"auth": True, "listing": True, "rate": True}
