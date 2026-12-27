"""A spent GitHub allowance is not a host with no `gh` (GRPH-3143).

While the REST budget is held the `gh` probe is not asked and answers None. Read as "no gh",
that dropped the declaration, and the server refused the drain its merger lease although
`gh` was installed and logged in.

Sabotage, each run against this file:
- In `CapabilityCache._gh_now`, return `gh is True` for an unread probe: the posted
  declaration loses `gh`, and the first test fails.
- In `gh_can_read_prs`, drop the "rate limit" check: the 403 test reads False.
- In `Merger._hold_merge_lease`, say `why` alone: the skip tests say "lacks gh".
- In `_gh_now`, drop the `auth_losses` comparison: the lost-login test keeps `gh`.
"""
from __future__ import annotations

import functools
import subprocess
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from gbfleet import (github_budget, github_rate, heartbeat, observe, propose, until_merge,
                     worktree as wt)
from gbfleet.supervisor import Limits, Merger, Wave
from gbfleet.until import run

from tests.test_merge_after_sign_off import _done_item, _Ledger
from tests.test_supervisor import KEY, _factory
from tests.test_until_drain_record import P1, Board, Ledger, _drain_clients, _scope

NOW = datetime(2026, 12, 26, 7, 35, tzinfo=timezone.utc)
RESET = NOW + timedelta(minutes=5)
RESET_SAID = "2026-12-26T07:40:00Z"
LACKS = "merger lease refused: this host's declaration lacks gh"


def _limited(kind: str = "rest") -> subprocess.CompletedProcess:
    line = ("GraphQL: API rate limit already exceeded for octocat" if kind == "graphql"
            else "gh: API rate limit exceeded for octocat (HTTP 403)")
    return subprocess.CompletedProcess(
        ["gh"], 1, "", f"{line}\nX-RateLimit-Reset: {int(RESET.timestamp())}")


def _hold(kind: str = "rest") -> None:
    github_rate.note(_limited(kind))


@pytest.fixture(autouse=True)
def _budget(monkeypatch):
    github_budget.reset()
    monkeypatch.setattr(github_rate, "wall_now", lambda: NOW)
    monkeypatch.setattr(propose, "find", lambda: "/usr/bin/gh")
    github_rate._budget.identity = "octocat"
    yield
    github_budget.reset()


def _cache(answers: list, **kw) -> heartbeat.CapabilityCache:
    """Every read measures. `answers` is what the probe says, in order."""
    left = list(answers)
    return heartbeat.CapabilityCache("/r", interval=0, gh_probe=lambda _r: left.pop(0),
                                     push_probe=lambda _r: False, **kw)


def test_the_posted_declaration_keeps_gh_while_the_budget_is_held(
        git_repo, tmp_path, scripts, state, monkeypatch):
    """The first acceptance clause, on the real loop: the hold lands on the first tick."""
    real = wt.gh_can_read_prs
    monkeypatch.setattr(wt, "gh_can_read_prs", lambda repo, **_k: (
        real(repo) if github_rate.gate(repo, limit="rest") else True))
    monkeypatch.setattr(wt, "can_push", lambda repo, **_k: True)
    monkeypatch.setattr(heartbeat, "CapabilityCache",
                        functools.partial(heartbeat.CapabilityCache, interval=0))
    board = Board(Ledger([_scope(P1)]))
    before: list[int] = []
    unread: list = []

    def tick(self, wave, **_kw):
        if not before:
            _hold()
            before.append(len(board.host_posts))
        unread.append(self.gh_unread)
        return False

    monkeypatch.setattr(Merger, "tick", tick)
    workspace = tmp_path / "ws"
    planner, supervisor = _drain_clients(workspace, board)
    run(git_repo, _factory(scripts, "works_then_exits"), planner, supervisor,
        api_key=KEY, server="http://gb.invalid", adapter="fake", state=state,
        workspace=workspace, poll=0, sleep=lambda _s: None, empty_ticks=3,
        limits=Limits(max_workers=1), drain="main", merge=True)

    held = [post["capabilities"] for post in board.host_posts[before[0]:]
            if post.get("capabilities") is not None]
    assert held, "the loop declared itself while the budget was held"
    assert all("gh" in caps for caps in held), held
    assert unread[0] == "" and RESET_SAID in unread[-1], "the loop hands the merger the reason"


def test_a_confirmed_gh_survives_only_the_hold():
    cache = _cache([True, None, None, None])
    assert cache.current() == ["gh"]
    # Unread with no hold is still not a capability (GRPH-2598).
    assert cache.current() == []
    assert cache.gh_unread == "this host's gh login could not be read"
    # The login was confirmed earlier in the run, so the hold does not cost it.
    _hold()
    assert cache.current() == ["gh"]
    github_rate.reset()
    assert cache.current() == []


def test_a_graphql_hold_does_not_explain_an_unread_rest_probe():
    cache = _cache([True, None])
    cache.current()
    _hold("graphql")
    assert cache.current() == []


def test_a_login_never_read_in_this_run_is_not_claimed():
    _hold()
    cache = _cache([None])
    assert cache.current() == []
    assert "login could not be read" in cache.gh_unread and RESET_SAID in cache.gh_unread


def test_no_gh_or_no_login_is_not_declared_while_held(monkeypatch):
    refused = _cache([True, False, None])
    assert refused.current() == ["gh"] and refused.current() == []
    _hold()
    assert refused.current() == [] and refused.gh_unread == ""

    lost = _cache([True, None])
    assert lost.current() == ["gh"]
    github_budget.note_result(subprocess.CompletedProcess(["gh"], 1, "", "HTTP 401: Bad credentials"))
    assert lost.current() == [] and lost.gh_unread == ""

    gone = _cache([True, None])
    assert gone.current() == ["gh"]
    monkeypatch.setattr(propose, "find", lambda: "")
    assert gone.current() == [] and gone.gh_unread == ""


def test_the_403_of_a_spent_allowance_is_unread_not_refused(monkeypatch, tmp_path: Path):
    """The call that FINDS the limit is a 403. It must not read as a repo refusal."""
    monkeypatch.setattr(wt, "remote_for", lambda _repo: "origin")
    monkeypatch.setattr(wt.subprocess, "run", lambda *_a, **_k: _limited())
    assert wt.gh_can_read_prs(tmp_path) is None
    assert RESET_SAID in wt.gh_hold(tmp_path, limit="rest")


class _Refused(_Ledger):
    def post_merger_lease(self, **_kw):
        return {"held": False, "in_drain": True, "drain": "main", "holder": None,
                "expires_at": None, "reason": LACKS}


def _refused_merger(gh_unread) -> Merger:
    merger = Merger(Path("/tmp/does-not-matter"), _Refused({"G-1": _done_item("G-1")}),
                    enabled=True, agent_id="host-a", drain="main", discover=False)
    merger.gh_unread = gh_unread
    merger.watching["G-1"] = "gb/w-1"
    merger.tick(Wave())
    assert "G-1" in merger.watching
    return merger


def test_the_merge_skip_names_the_limit_and_its_reset(monkeypatch):
    events: list = []
    monkeypatch.setattr(observe, "emit", lambda event, **kw: events.append((event, kw)))
    _hold()
    cache = _cache([None])
    cache.current()
    for gh_unread in (cache.gh_unread, None):  # measured by the drain, and by nobody
        events.clear()
        merger = _refused_merger(gh_unread)
        said = [str(kw.get("detail") or "") for _event, kw in events] + [merger.lease_said]
        assert "rate limit" in merger.lease_said and RESET_SAID in merger.lease_said
        assert not any("lacks gh" in line for line in said), said


def test_the_merge_skip_still_says_a_host_lacks_gh():
    _hold()
    assert "lacks gh" in _refused_merger("").lease_said


def test_with_the_lease_held_the_merge_skip_names_the_reset(monkeypatch):
    """The lease is granted now, so the skip comes from the merge itself."""
    _hold()
    _hold("graphql")
    monkeypatch.setattr(propose.subprocess, "run", lambda argv, **_k: (
        pytest.fail(f"asked GitHub while held: {argv}") if argv[0] == "gh"
        else subprocess.CompletedProcess(argv, 1, "", "")))

    class Client(_Ledger):
        def post_merger_lease(self, **_kw):
            return {"held": True, "in_drain": True, "drain": "main"}

    merger = Merger(Path("/tmp/does-not-matter"), Client({"G-1": _done_item("G-1")}),
                    enabled=True, agent_id="host-a", drain="main", discover=False)
    merger.watching["G-1"] = "gb/w-1"
    wave = Wave()
    merger.tick(wave)
    reason = wave.merged["G-1"].reason
    assert "rate limit" in reason.lower() and RESET_SAID in reason
    assert "G-1" in merger.watching


def _opener(monkeypatch, tmp_path) -> bool:
    monkeypatch.setattr(until_merge, "_forge_remote", lambda _repo: True)
    monkeypatch.setattr(propose, "title_subject", lambda *_a, **_k: "subj")
    monkeypatch.setattr(propose, "describe", lambda *_a, **_k: ("title", "body"))
    monkeypatch.setattr(propose, "propose", lambda *_a, **_k: propose.Proposed(
        branch="gb/x", url="https://github.com/o/r/pull/1"))
    monkeypatch.setattr(github_budget, "host_of", lambda _repo: "github.com")
    return until_merge._open_pr_for_uncovered_head(
        tmp_path, {"id": "G-1"}, "gb/x", "a" * 40, "main", None, set())


def test_the_uncovered_head_opener_keeps_a_confirmed_login(monkeypatch, tmp_path: Path):
    """One spent budget does not refuse the opener: `propose` picks the one that is left."""
    _hold("graphql")
    assert _opener(monkeypatch, tmp_path) is False, "never confirmed: not claimed"
    assert RESET_SAID in until_merge._uncovered_wait(tmp_path)
    github_budget.store_auth("github.com", True)
    assert _opener(monkeypatch, tmp_path) is True


def test_the_uncovered_head_wait_without_a_hold_is_unchanged(monkeypatch, tmp_path: Path):
    monkeypatch.setattr(until_merge, "_forge_remote", lambda _repo: True)
    monkeypatch.setattr(wt, "gh_logged_in", lambda _repo: False)
    assert until_merge._uncovered_wait(tmp_path) == "this box cannot open one"


def test_the_review_wait_names_the_limit_that_stopped_the_opener(git_repo: Path, monkeypatch):
    """CALL. Sabotage: say "this box cannot open one" in `_ledger_gate` again."""
    from tests import test_review_ci_red_old_head as old_head

    old_head._unknown(monkeypatch)
    events: list = []
    monkeypatch.setattr(observe, "emit", lambda event, **kw: events.append((event, kw)))
    old_head._git(git_repo, "checkout", "-q", "-b", old_head.BRANCH)
    red = old_head._commit(git_repo, "red head")
    old_head._commit(git_repo, "moved head")
    old_head._git(git_repo, "remote", "add", "origin", "https://example.invalid/a/w.git")
    _hold()
    row = {"id": "GRPH-1", "branch": old_head.BRANCH, "evidence": [old_head._red(red)]}
    ready, waiting, blocked = until_merge._ci_attested(
        [row], git_repo, set(), planner=old_head._Planner(), agent_id="GRPH-P1", base="main")
    assert (ready, waiting, blocked) == ([], [row], [])
    [said] = [kw["detail"] for event, kw in events if event == "review_waits_on_pr"]
    assert "rate limit" in said and RESET_SAID in said and "cannot open" not in said
