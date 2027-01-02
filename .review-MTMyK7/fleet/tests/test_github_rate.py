"""GRPH-2633 (P134 "Seeing the GitHub budget"): the host half of the rate-limit hold.

One `github_rate_limited` event per identity and reset window; the gate makes no real gh
call before the reset; the budget rides the host declaration to the drain record; another
host's hold seeds this host's gate from the record; one drain notice per run, cleared when
the reset passes. An empty identity list is "looked, and no limit holds", not "nobody looked".

Sabotage, each run against this file:
- In `propose._gh`, drop the `github_rate.gate` check: the gate CALL test calls gh while held.
- In `propose._gh`, drop the `github_rate.note` call: the recording CALL test sees no hold.
- In `DrainLeases.keep`, stop reading `github_rate.summary()`: the keep test posts no budget.
- In `DrainView.refresh`, drop the `seed_from_record` call: the refresh test seeds nothing.
- In `until_notices._wave_prs`, drop the gate check: the prune test calls gh while held.
- In `client.post_drain_host`, drop the payload field: the client test sees no budget.
- In `worktree.gh_can_read_prs` / `gh_logged_in`, drop the gate check: the probe CALL
  tests ask GitHub while held. Gate the PR probe on the GraphQL budget again (GRPH-2828):
  the GraphQL-hold probe test reads unread instead of True.
- In `until._loop`, drop the `notify_rate_limit` call (or in `until.run`, the
  `github_rate.bind`): the wiring test fails.
- Make `propose._gh` gate on any hold instead of the call's budget: the GraphQL hold
  kills the REST create fallback, and test_propose_rest_fallback.py goes red.
- In `GithubRate.active_hold`, drop the identity filter: the foreign-identity CALL test
  gates bob on alice's hold.
- In `GithubRate.seed_from_record`, drop the identity match or the None-reset skip: the
  seed tests take a foreign or endless hold.
- In `GithubRate.note`, drop the `_unreadable_reset_epoch` fallback (reset_at None again):
  the bounded-reset tests see an endless hold.
- In `GithubRate.summary`, drop the None-reset skip: the never-post test posts a hold
  other hosts cannot end.
- In `until_notices.rate_limit_text`, lowercase the label again: the text tests read
  "graphql" where the PRD says GraphQL.
"""
from __future__ import annotations

import subprocess
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace

import pytest

from gbfleet import github_rate, heartbeat, propose as propose_mod, until_notices
from gbfleet.client import DRAIN_HOST_PATH, Graphban
from gbfleet.github_rate import GithubRate, RateEvent
from gbfleet.until_record import DrainView

NOW = datetime(2026, 12, 20, 11, 0, tzinfo=timezone.utc)
RESET = datetime(2026, 12, 20, 12, 0, tzinfo=timezone.utc)
LATER = datetime(2026, 12, 20, 12, 0, 1, tzinfo=timezone.utc)

#: Captured at import, before the autouse conftest pin replaces it: the probe's own test
#: runs the real body against a stubbed subprocess.
_REAL_PROBE_RATE_RESET = github_rate._probe_rate_reset


def _limited(reset: datetime | None = RESET, kind: str = "graphql") -> subprocess.CompletedProcess:
    line = ("GraphQL: API rate limit already exceeded for octocat" if kind == "graphql"
            else "rest create failed: API rate limit exceeded for octocat")
    header = f"\nX-RateLimit-Reset: {int(reset.timestamp())}" if reset is not None else ""
    return subprocess.CompletedProcess(["gh"], 1, "", line + header)


@pytest.fixture(autouse=True)
def _clean_budget(monkeypatch):
    github_rate.reset()
    monkeypatch.setattr(github_rate, "wall_now", lambda: NOW)
    yield
    github_rate.reset()


# ---- the recorder and the gate -------------------------------------------------------------

def test_note_records_one_event_per_reset_window():
    budget = GithubRate()
    budget.identity = "octocat"
    ev = budget.note(_limited(), now=NOW)
    assert ev is not None
    assert ev.identity == "octocat" and ev.kind == "person"
    assert ev.limit == "graphql" and ev.reset_at == RESET
    # A repeat in the same window is not a second event; the gate keeps the calls off.
    assert budget.note(_limited(), now=NOW) is None
    # A new reset window is a new event.
    assert budget.note(_limited(reset=LATER), now=NOW) is not None
    # A success and a failure that is not a rate limit are not events.
    assert budget.note(subprocess.CompletedProcess(["gh"], 0, "", ""), now=NOW) is None
    assert budget.note(subprocess.CompletedProcess(["gh"], 1, "", "validation failed"),
                       now=NOW) is None


def test_the_limit_kind_is_named_from_the_text():
    budget = GithubRate()
    budget.identity = "octocat"
    ev = budget.note(_limited(kind="rest"), now=NOW)
    assert ev is not None and ev.limit == "rest"


def test_gate_blocks_until_reset_and_reads_as_the_same_limit():
    budget = GithubRate()
    budget.identity = "octocat"
    budget.note(_limited(), now=NOW)
    blocked = budget.gate(now=NOW)
    assert blocked is not None and blocked.returncode != 0
    assert propose_mod.is_rate_limit_hold(blocked.stderr)
    assert propose_mod.rate_limit_reset_epoch(blocked.stderr) == RESET.timestamp()
    assert budget.gate(now=LATER) is None


def test_the_two_budgets_hold_separately():
    """GraphQL points and REST requests are separate allowances (GRPH-1752): a spent
    GraphQL side must not hold the REST create fallback, nor a spent REST side a
    GraphQL read. The record still shows one last event per identity."""
    budget = GithubRate()
    budget.identity = "octocat"
    budget.note(_limited(kind="graphql"), now=NOW)
    assert budget.gate(now=NOW, limit="graphql") is not None
    assert budget.gate(now=NOW, limit="rest") is None
    # The REST side dies too: both budgets hold, each gating only its own calls.
    rest = _limited(kind="rest")
    assert budget.note(rest, now=NOW) is not None
    assert budget.gate(now=NOW, limit="graphql") is not None
    assert budget.gate(now=NOW, limit="rest") is not None
    assert budget.gate(now=NOW, limit="rest").stderr.startswith("rest")
    # One identity, one row in the summary — the newest event.
    got = budget.summary(now=NOW)
    assert set(got["identities"]) == {"octocat"}
    assert got["identities"]["octocat"]["limit"] == "rest"
    # A repeat on either side in the same window is not a second event.
    assert budget.note(_limited(kind="graphql"), now=NOW) is None
    assert budget.note(rest, now=NOW) is None


def test_gh_gates_only_the_budget_the_call_draws_on(monkeypatch, tmp_path: Path):
    """CALL. `propose._gh` is every drain gh call. A GraphQL hold gates the pr commands
    but lets the REST create fallback through; a REST hold gates `gh api` but not a
    GraphQL read. Making the gate ignore the limit kind fails the REST-fallback suite."""
    github_rate._budget.identity = "octocat"
    github_rate.note(_limited(kind="graphql"), now=NOW)
    calls: list[list[str]] = []

    def fake_run(argv, **_kw):
        calls.append(list(argv))
        return subprocess.CompletedProcess(argv, 0, "{}", "")

    monkeypatch.setattr(propose_mod.subprocess, "run", fake_run)
    # GraphQL call: gated, no real call.
    got = propose_mod._gh(tmp_path, "pr", "view", "1")
    assert got.returncode != 0 and propose_mod.is_rate_limit_hold(got.stderr)
    # REST call: the fallback lives.
    got = propose_mod._gh(tmp_path, "api", "-X", "POST", "repos/{owner}/{repo}/pulls")
    assert got.returncode == 0
    assert calls == [["gh", "api", "-X", "POST", "repos/{owner}/{repo}/pulls"]]
    # `gh api graphql` is the GraphQL endpoint, not the REST quota.
    got = propose_mod._gh(tmp_path, "api", "graphql", "-f", "query={viewer{login}}")
    assert got.returncode != 0 and len(calls) == 1

    # A REST hold gates the api calls but not the GraphQL read.
    github_rate.reset()
    github_rate._budget.identity = "octocat"
    github_rate.note(_limited(kind="rest"), now=NOW)
    calls.clear()
    got = propose_mod._gh(tmp_path, "api", "repos/{owner}/{repo}/pulls")
    assert got.returncode != 0 and "rate limit" in got.stderr.lower()
    got = propose_mod._gh(tmp_path, "pr", "view", "1")
    assert got.returncode == 0 and len(calls) == 1


def test_an_unreadable_reset_is_bounded_and_ends(tmp_path: Path):
    """The bounce: `gh pr create` prints GitHub's sentence without the response headers,
    so the text names no reset — the common case, not an edge. The hold must still end
    (bounded to one window when the exempt endpoint cannot be asked), and a later process
    must inherit an endable clock, not an endless hold."""
    budget = GithubRate()
    budget.identity = "octocat"
    budget.bind(tmp_path)
    ev = budget.note(_limited(reset=None), now=NOW)
    assert ev is not None
    bounded = NOW + timedelta(hours=1)
    assert ev.reset_at == bounded, "a resetless failure must be bounded, not held forever"
    assert budget.active_hold(now=NOW) is not None
    assert budget.active_hold(now=bounded) is None, "the bounded hold must end"
    # The bounded reset IS persisted: a later process is held only until it passes.
    fresh = GithubRate()
    fresh.bind(tmp_path)
    assert fresh.active_hold(now=NOW) is not None
    assert fresh.active_hold(now=bounded) is None
    # A readable reset is persisted as read, and an expired one is dropped on load.
    budget.note(_limited(), now=NOW)
    loaded = GithubRate()
    loaded.bind(tmp_path)
    assert loaded.active_hold(now=NOW) is not None
    assert loaded.active_hold(now=LATER) is None


def test_an_unreadable_reset_is_read_from_the_exempt_endpoint(monkeypatch):
    """`gh api rate_limit` does not count against the limit, so the true reset is read
    from it before falling back to the window bound."""
    budget = GithubRate()
    budget.identity = "octocat"
    asked: list[str] = []

    def probe(limit):
        asked.append(limit)
        return (NOW + timedelta(minutes=20)).timestamp()

    monkeypatch.setattr(github_rate, "_probe_rate_reset", probe)
    ev = budget.note(_limited(reset=None), now=NOW)
    assert ev is not None and ev.reset_at == NOW + timedelta(minutes=20)
    assert asked == ["graphql"]
    # A probe naming a past reset is not a future clock: the window bound applies.
    monkeypatch.setattr(github_rate, "_probe_rate_reset",
                        lambda limit: (NOW - timedelta(hours=1)).timestamp())
    rest = budget.note(_limited(reset=None, kind="rest"), now=NOW)
    assert rest is not None and rest.reset_at == NOW + timedelta(hours=1)


def test_a_secondary_limit_without_retry_after_is_bounded_to_a_minute():
    budget = GithubRate()
    budget.identity = "octocat"
    done = subprocess.CompletedProcess(
        ["gh"], 1, "",
        "GraphQL: You have exceeded a secondary rate limit. "
        "Please wait a few minutes before you try again.")
    ev = budget.note(done, now=NOW)
    assert ev is not None and ev.limit == "graphql"
    assert ev.reset_at == NOW + timedelta(seconds=60)
    assert budget.active_hold(now=NOW + timedelta(seconds=60)) is None


def test_probe_rate_reset_reads_the_exempt_endpoint(monkeypatch):
    monkeypatch.setattr(github_rate, "_probe_rate_reset", _REAL_PROBE_RATE_RESET)
    calls: list[list[str]] = []

    def fake_run(argv, **_kw):
        calls.append(list(argv))
        return subprocess.CompletedProcess(argv, 0, "1797880000\n", "")

    monkeypatch.setattr(github_rate.subprocess, "run", fake_run)
    assert github_rate._probe_rate_reset("graphql") == 1797880000.0
    assert github_rate._probe_rate_reset("rest") == 1797880000.0
    assert calls == [
        ["gh", "api", "rate_limit", "--jq", ".resources.graphql.reset"],
        ["gh", "api", "rate_limit", "--jq", ".resources.core.reset"]]
    # A failed ask or a non-numeric answer is None, not a guess.
    monkeypatch.setattr(github_rate.subprocess, "run",
                        lambda argv, **kw: subprocess.CompletedProcess(argv, 1, "", "boom"))
    assert github_rate._probe_rate_reset("graphql") is None
    monkeypatch.setattr(github_rate.subprocess, "run",
                        lambda argv, **kw: subprocess.CompletedProcess(argv, 0, "null", ""))
    assert github_rate._probe_rate_reset("graphql") is None


def test_a_resetless_failure_does_not_gate_the_drain_forever(tmp_path: Path):
    """The bounce's repro, end to end: host A hits the limit with no reset in the text;
    B seeds from A's post; both are free once the bounded reset passes; A's restart does
    not re-import an endless hold from B."""
    a = GithubRate()
    a.identity = "octocat"
    a.bind(tmp_path / "a")
    ev = a.note(_limited(reset=None), now=NOW)
    assert ev is not None
    bounded = ev.reset_at
    posted = a.summary(now=NOW)
    assert posted["identities"]["octocat"]["reset_at"] == bounded.isoformat()

    b = GithubRate()
    b.identity = "octocat"
    row = {"identity": "octocat", "active": True, **posted["identities"]["octocat"]}
    b.seed_from_record({"measured": True, "identities": [row]}, now=NOW)
    assert b.gate(now=NOW) is not None
    assert b.gate(now=bounded) is None, "the seeded hold must end at the same reset"
    # After the reset both hosts post a clear budget, and A's restart stays free.
    assert a.summary(now=bounded) == {"measured": True, "identities": {}}
    assert b.summary(now=bounded) == {"measured": True, "identities": {}}
    fresh = GithubRate()
    fresh.bind(tmp_path / "a")
    fresh.seed_from_record(b.summary(now=bounded), now=bounded)
    assert fresh.gate(now=bounded) is None


def test_a_hold_with_no_reset_is_never_posted_or_seeded():
    """A None-reset row in the record (an older host posted one) must not gate any host,
    and this host never posts one: a hold other hosts cannot end is the endless hold."""
    budget = GithubRate()
    budget.identity = "octocat"
    budget.holds[("octocat", "graphql")] = RateEvent(
        identity="octocat", kind="person", limit="graphql", reset_at=None,
        remaining=0, seen_at=NOW)
    assert budget.summary(now=NOW) == {"measured": True, "identities": {}}

    other = GithubRate()
    other.identity = "octocat"
    other.seed_from_record({"measured": True, "identities": [
        {"identity": "octocat", "kind": "person", "limit": "graphql",
         "reset_at": None, "remaining": 0, "seen_at": NOW.isoformat(), "active": True}]},
        now=NOW)
    assert other.holds == {}
    assert other.gate(now=NOW) is None


def test_seed_from_record_takes_active_holds_only():
    budget = GithubRate()
    budget.identity = "octocat"
    row = {"identity": "octocat", "kind": "person", "limit": "graphql",
           "reset_at": RESET.isoformat(), "remaining": 0,
           "seen_at": NOW.isoformat(), "active": True}
    block = {"measured": True, "identities": [
        row,
        {**row, "identity": "expired", "reset_at": NOW.isoformat()},
        {**row, "identity": "inactive", "active": False},
        # A different budget key, so a dropped identity match / None-reset skip would
        # actually add a hold here instead of colliding with the local one.
        {**row, "identity": "someone-else", "limit": "rest"},
        {**row, "reset_at": None, "limit": "rest"},
    ]}
    budget.seed_from_record(block, now=NOW)
    assert set(budget.holds) == {("octocat", "graphql")}
    assert budget.gate(now=NOW) is not None
    # Unmeasured, absent and malformed blocks seed nothing.
    budget.seed_from_record({"measured": False, "identities": [row]}, now=NOW)
    budget.seed_from_record(None, now=NOW)
    budget.seed_from_record({"measured": True, "identities": "bad"}, now=NOW)
    assert set(budget.holds) == {("octocat", "graphql")}
    # A local hold is kept, not overwritten by the record's older sighting.
    mine = RateEvent(identity="octocat", kind="person", limit="graphql", reset_at=LATER,
                     remaining=None, seen_at=NOW)
    budget.holds[("octocat", "graphql")] = mine
    budget.seed_from_record(block, now=NOW)
    assert budget.holds[("octocat", "graphql")] is mine


def test_another_identitys_hold_does_not_gate_this_host():
    """The bounce: host B logged in as bob was gated by alice's hold, waited on her
    allowance, and reposted it as its own. A separate identity is a separate budget."""
    b = GithubRate()
    b.identity = "bob"
    alice_row = {"identity": "alice", "kind": "person", "limit": "graphql",
                 "reset_at": RESET.isoformat(), "remaining": 0,
                 "seen_at": NOW.isoformat(), "active": True}
    b.seed_from_record({"measured": True, "identities": [alice_row]}, now=NOW)
    assert b.holds == {}, "another identity's hold must not be taken"
    assert b.gate(now=NOW) is None
    assert b.summary(now=NOW) == {"measured": True, "identities": {}}
    # Even a foreign hold already in the map (an older build seeded it) does not gate bob.
    b.holds[("alice", "graphql")] = RateEvent(
        identity="alice", kind="person", limit="graphql", reset_at=RESET,
        remaining=0, seen_at=NOW)
    assert b.active_hold(now=NOW) is None
    assert b.gate(now=NOW) is None
    # bob's own hold still gates bob.
    ev = b.note(_limited(), now=NOW)
    assert ev is not None and ev.identity == "bob"
    assert b.gate(now=NOW) is not None


def test_resolve_identity_does_not_probe_github_while_held(monkeypatch):
    budget = GithubRate()
    budget.holds[("octocat", "graphql")] = RateEvent(
        identity="octocat", kind="person", limit="graphql",
        reset_at=RESET, remaining=0, seen_at=NOW)

    def boom(_repo):
        raise AssertionError("asked GitHub who we are while the budget is spent")

    monkeypatch.setattr(github_rate, "_probe_login", boom)
    assert budget.resolve_identity(repo=Path(".")) == "octocat"


def test_an_empty_budget_is_measured_not_absent():
    assert github_rate.summary(now=NOW) == {"measured": True, "identities": {}}


# ---- the CALLS: the surfaces that consume the budget ----------------------------------------

def test_gh_consults_the_gate_and_records_the_limit(monkeypatch, tmp_path: Path):
    """CALL. `propose._gh` is every drain gh call. Dropping the gate asks GitHub while
    held; dropping the note leaves the limit unrecorded."""
    github_rate._budget.identity = "octocat"
    github_rate.note(_limited(), now=NOW)

    def boom(*_a, **_k):
        raise AssertionError("gh called while the identity is held")

    monkeypatch.setattr(propose_mod.subprocess, "run", boom)
    got = propose_mod._gh(tmp_path, "pr", "view", "1")
    assert got.returncode != 0
    assert propose_mod.is_rate_limit_hold(got.stderr)

    github_rate.reset()
    github_rate._budget.identity = "octocat"
    monkeypatch.setattr(propose_mod.subprocess, "run", lambda *a, **k: _limited())
    got = propose_mod._gh(tmp_path, "pr", "create")
    assert got.returncode == 1
    [hold] = github_rate.active(now=NOW)
    assert hold.identity == "octocat" and hold.limit == "graphql" and hold.reset_at == RESET


class _HostServer:
    def __init__(self):
        self.declared: list[dict] = []

    def post_drain_host(self, **kw):
        self.declared.append(kw)
        return {"lease_seconds": 150, "lost": [], "renewed": []}


def test_keep_posts_the_budget_and_reposts_when_the_reset_passes(monkeypatch):
    """CALL. `keep` is what the drain record hears. Not reading the budget posts nothing;
    an expired hold must post again so the record clears the wait."""
    github_rate._budget.identity = "octocat"
    github_rate.note(_limited(), now=NOW)
    server = _HostServer()
    leases = heartbeat.DrainLeases(
        server, drain="main", agent_id="GRPH-A1", host="box-a",
        tip=lambda _branch: (True, "a" * 40), clock=lambda: 0.0)
    child = SimpleNamespace(branch="gb/w", running=True, worktree=None)
    leases.held["GRPH-9"] = ["GRPH-9"]
    assert leases.keep([child], {"GRPH-9": child}, capacity=1, adapters=("claude",)) is not None
    posted = server.declared[-1]["github_rate_limits"]
    assert posted["measured"] is True
    assert posted["identities"]["octocat"]["limit"] == "graphql"
    assert posted["identities"]["octocat"]["reset_at"] == RESET.isoformat()
    # Nothing changed: the throttle holds even though the clock moved.
    assert leases.keep([child], {"GRPH-9": child}, capacity=1, adapters=("claude",)) is None
    assert len(server.declared) == 1
    # The reset passed: the hold leaves the summary, and that change posts.
    monkeypatch.setattr(github_rate, "wall_now", lambda: LATER)
    assert leases.keep([child], {"GRPH-9": child}, capacity=1, adapters=("claude",)) is not None
    assert server.declared[-1]["github_rate_limits"] == {"measured": True, "identities": {}}


def test_refresh_seeds_the_gate_from_the_record():
    """CALL. `DrainView.refresh` is where another host's hold reaches this host. Dropping
    the seed leaves this host calling GitHub against a spent shared budget."""
    github_rate._budget.identity = "octocat"
    record = {"id": "d1", "name": "main", "scopes": [], "spend": {}, "leases": [],
              "github_rate_limits": {"measured": True, "identities": [
                  {"identity": "octocat", "kind": "person", "limit": "graphql",
                   "reset_at": RESET.isoformat(), "remaining": 0,
                   "seen_at": NOW.isoformat(), "active": True, "hosts": ["box-b"]}]}}

    class _Planner:
        def call(self, tool, **_kw):
            assert tool == "fleet_status"
            return {"drains": [record]}

    view = DrainView(ref="main")
    view.refresh(_Planner())
    [hold] = github_rate.active(now=NOW)
    assert hold.identity == "octocat" and hold.reset_at == RESET
    assert github_rate.gate(now=NOW) is not None


def test_refresh_does_not_seed_another_identitys_hold():
    """CALL. The same refresh, for a host acting as someone else: alice's hold must not
    gate bob, and bob must not repost it as his own."""
    github_rate._budget.identity = "bob"
    record = {"id": "d1", "name": "main", "scopes": [], "spend": {}, "leases": [],
              "github_rate_limits": {"measured": True, "identities": [
                  {"identity": "alice", "kind": "person", "limit": "graphql",
                   "reset_at": RESET.isoformat(), "remaining": 0,
                   "seen_at": NOW.isoformat(), "active": True, "hosts": ["box-b"]}]}}

    class _Planner:
        def call(self, tool, **_kw):
            assert tool == "fleet_status"
            return {"drains": [record]}

    DrainView(ref="main").refresh(_Planner())
    assert github_rate.active(now=NOW) == []
    assert github_rate.gate(now=NOW) is None
    assert github_rate.summary(now=NOW) == {"measured": True, "identities": {}}


def test_gh_is_not_gated_by_another_identitys_hold(monkeypatch, tmp_path: Path):
    """CALL. `propose._gh` consults the gate on every drain gh call: a foreign identity's
    hold must let the real call through, not idle a host with its own allowance."""
    github_rate._budget.identity = "bob"
    github_rate._budget.holds[("alice", "graphql")] = RateEvent(
        identity="alice", kind="person", limit="graphql", reset_at=RESET,
        remaining=0, seen_at=NOW)
    calls: list[list[str]] = []

    def fake_run(argv, **_kw):
        calls.append(list(argv))
        return subprocess.CompletedProcess(argv, 0, "{}", "")

    monkeypatch.setattr(propose_mod.subprocess, "run", fake_run)
    got = propose_mod._gh(tmp_path, "pr", "view", "1")
    assert got.returncode == 0
    assert calls == [["gh", "pr", "view", "1"]]


def test_notify_rate_limit_posts_once_clears_and_retries(monkeypatch):
    class _Notice:
        def __init__(self):
            self.posts: list[dict] = []
            self.fail = False

        def post_drain_notice(self, **kw):
            if self.fail:
                raise RuntimeError("HTTP 503")
            self.posts.append(kw)
            return {"posted": True}

    planner = _Notice()
    github_rate._budget.identity = "octocat"
    github_rate.note(_limited(), now=NOW)
    posted = until_notices.notify_rate_limit(planner, "main", posted=None)
    assert posted and "octocat" in posted and "GraphQL" in posted
    assert planner.posts[-1]["outcome"] == "rate_limit"
    assert planner.posts[-1]["drain"] == "main"
    assert planner.posts[-1]["text"] == posted
    # The same text is not posted again.
    assert until_notices.notify_rate_limit(planner, "main", posted=posted) == posted
    assert len(planner.posts) == 1
    # A failed post keeps the previous value, so the next cycle retries the clear.
    planner.fail = True
    monkeypatch.setattr(github_rate, "wall_now", lambda: LATER)
    assert until_notices.notify_rate_limit(planner, "main", posted=posted) == posted
    planner.fail = False
    assert until_notices.notify_rate_limit(planner, "main", posted=posted) == ""
    assert planner.posts[-1]["text"] == ""
    # No drain name: nothing to post on. A client without the route posts nothing either.
    assert until_notices.notify_rate_limit(planner, "", posted=None) is None
    assert until_notices.notify_rate_limit(SimpleNamespace(), "main", posted=None) is None


def test_wave_prs_is_gated_and_records_its_own_limit(monkeypatch, tmp_path: Path):
    """CALL. The prune's listing is a conditional REST read (GRPH-2635), so it draws on
    the REST budget: gated while that is held, and its own death on the limit is
    recorded. A spent GraphQL side does not hold it (GRPH-1752's two budgets)."""
    github_rate._budget.identity = "octocat"
    github_rate.note(_limited(kind="rest"), now=NOW)

    real = subprocess.run

    def boom(argv, *a, **k):
        if argv[0] == "git":  # the stored listing is keyed by the remote (GRPH-3384)
            return real(argv, *a, **k)
        raise AssertionError("the prune listing called GitHub while the REST budget is held")

    monkeypatch.setattr(until_notices.subprocess, "run", boom)
    assert until_notices._wave_prs(tmp_path) is None

    github_rate.reset()
    monkeypatch.setattr(until_notices.subprocess, "run", lambda *a, **k: _limited(kind="rest"))
    assert until_notices._wave_prs(tmp_path) is None
    assert github_rate.active(now=NOW), "the listing's own rate-limit death was not recorded"


def test_capability_probes_are_gated_while_held(monkeypatch, tmp_path: Path):
    """CALL. `gh_can_read_prs` and `gh_logged_in` are GitHub calls the drain loop makes
    every capability interval. Dropping either gate asks GitHub against a spent budget."""
    from gbfleet import worktree as wt_mod

    github_rate._budget.identity = "octocat"
    # GRPH-2828: the PR probe lists over REST, so the REST hold is the one that gates it.
    github_rate.note(_limited(kind="rest"), now=NOW)

    def boom(*_a, **_k):
        raise AssertionError("a capability probe called GitHub while the identity is held")

    monkeypatch.setattr(wt_mod.subprocess, "run", boom)
    assert wt_mod.gh_can_read_prs(tmp_path) is None
    assert wt_mod.gh_logged_in(tmp_path) is None


def test_a_graphql_hold_does_not_stop_the_rest_pr_probe(monkeypatch, tmp_path: Path):
    """GRPH-2828. A spent GraphQL allowance cost a host its `gh` declaration, and the
    server then refused it the merger lease. The probe reads REST; the GraphQL hold is
    not its budget."""
    from gbfleet import worktree as wt_mod

    github_rate._budget.identity = "octocat"
    github_rate.note(_limited(), now=NOW)
    calls: list[list[str]] = []
    monkeypatch.setattr(wt_mod, "remote_for", lambda repo: "origin")
    monkeypatch.setattr(wt_mod.subprocess, "run",
                        lambda argv, **_k: calls.append(list(argv))
                        or subprocess.CompletedProcess(argv, 0, "[]", ""))
    assert wt_mod.gh_can_read_prs(tmp_path) is True
    assert [c for c in calls if c[0] == "gh"] == [
        ["gh", "api", "--include", "repos/{owner}/{repo}/pulls?per_page=1"]]


def test_a_probe_that_dies_on_the_limit_records_it(monkeypatch, tmp_path: Path):
    """CALL. A probe can be the first call to hit the limit; its death is the event."""
    from gbfleet import worktree as wt_mod

    github_rate._budget.identity = "octocat"
    monkeypatch.setattr(wt_mod, "remote_for", lambda repo: "origin")
    monkeypatch.setattr(wt_mod.subprocess, "run", lambda *a, **k: _limited())
    assert wt_mod.gh_can_read_prs(tmp_path) is None
    [hold] = github_rate.active(now=NOW)
    assert hold.identity == "octocat" and hold.reset_at == RESET

    github_rate.reset()
    github_rate._budget.identity = "octocat"
    assert wt_mod.gh_logged_in(tmp_path) is None
    assert github_rate.active(now=NOW), "the auth probe's rate-limit death was not recorded"


def test_capability_cache_does_not_reprobe_github_while_held(monkeypatch, tmp_path: Path):
    """CALL. `CapabilityCache.current` is the drain loop's consumer of the gh probe.
    While held it asks nothing and drops `gh`; after the reset the probe runs again."""
    from gbfleet import worktree as wt_mod

    github_rate._budget.identity = "octocat"
    github_rate.note(_limited(kind="rest"), now=NOW)
    moments = [0.0]
    cache = heartbeat.CapabilityCache(
        tmp_path, interval=50.0, clock=lambda: moments[0], push_probe=lambda repo: True)

    calls: list[list[str]] = []

    def fake_run(argv, **_kw):
        calls.append(list(argv))
        return subprocess.CompletedProcess(argv, 0, "[]", "")

    # A real remote and a recording fake: an ungated probe reaches the subprocess and is
    # counted. (A raising fake would not do — CapabilityCache._probe swallows exceptions.)
    monkeypatch.setattr(wt_mod, "remote_for", lambda repo: "origin")
    monkeypatch.setattr(wt_mod.subprocess, "run", fake_run)
    assert "gh" not in cache.current()
    assert "push" in cache.current()
    assert calls == [], "the capability cache re-probed GitHub while held"

    # The reset passed: the next interval asks again, and the capability comes back.
    monkeypatch.setattr(github_rate, "wall_now", lambda: LATER)
    moments[0] = 100.0
    assert "gh" in cache.current()
    assert [c for c in calls if c[0] == "gh"] == [
        ["gh", "api", "--include", "repos/{owner}/{repo}/pulls?per_page=1"]]


def test_the_loop_posts_the_notice_and_run_binds_the_budget():
    """CALL wiring. `notify_rate_limit` is tested above; this pins that the loop actually
    calls it each cycle with the run's last posted text, and that `run` binds the budget
    before the first gh call. Dropping either line fails here (the test_branch_prune
    pattern for loop wiring)."""
    import inspect

    from gbfleet import until as until_mod

    def code(fn) -> str:
        # Comments stripped: a commented-out call is a dropped call, and must fail here.
        return "\n".join(ln for ln in inspect.getsource(fn).splitlines()
                         if not ln.strip().startswith("#"))

    loop_src = code(until_mod._loop)
    assert "rate_notice = notify_rate_limit(" in loop_src
    assert "posted=rate_notice" in loop_src
    assert "github_rate.bind(" in code(until_mod.run)


def test_client_posts_the_budget_only_when_given(monkeypatch):
    """CALL. The payload field is what the server stores. Dropping it posts a declaration
    the record never hears the budget from."""
    client = Graphban(base_url="http://box", api_key="k")
    seen: dict = {}

    def fake_post(path, payload, **_kw):
        seen["path"], seen["payload"] = path, payload
        return {"accepted": True}

    monkeypatch.setattr(client, "_post", fake_post)
    budget = {"measured": True, "identities": {}}
    client.post_drain_host(agent_id="A", drain="main", host="box-a", capacity=1,
                           adapters=[], seats=0, keep=[], github_rate_limits=budget)
    assert seen["path"] == DRAIN_HOST_PATH
    assert seen["payload"]["github_rate_limits"] == budget
    client.post_drain_host(agent_id="A", drain="main", host="box-a", capacity=1,
                           adapters=[], seats=0, keep=[])
    assert "github_rate_limits" not in seen["payload"], "an omitted budget must not be sent"


def test_rate_limit_text_names_each_hold():
    events = [
        RateEvent(identity="octocat", kind="person", limit="graphql", reset_at=RESET,
                  remaining=0, seen_at=NOW),
        RateEvent(identity="app[123]", kind="app", limit="rest", reset_at=None,
                  remaining=None, seen_at=NOW),
    ]
    text = until_notices.rate_limit_text(events)
    assert "waiting on GitHub's GraphQL limit for octocat until 2026-12-20T12:00:00Z" in text
    assert ("waiting on GitHub's REST limit for app[123] until the reset could not be read"
            in text)
    assert until_notices.rate_limit_text([]) == ""
