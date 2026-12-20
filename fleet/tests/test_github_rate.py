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
"""
from __future__ import annotations

import subprocess
from datetime import datetime, timezone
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


def test_an_unreadable_reset_stays_held_but_is_not_persisted(tmp_path: Path):
    budget = GithubRate()
    budget.identity = "octocat"
    budget.bind(tmp_path)
    ev = budget.note(_limited(reset=None), now=NOW)
    assert ev is not None and ev.reset_at is None
    # No readable clock: this process stays held rather than treating the budget as free.
    assert budget.active_hold(now=LATER) is not None
    fresh = GithubRate()
    fresh.bind(tmp_path)
    assert fresh.active_hold(now=NOW) is None, "an unreadable reset must not hold a later process"
    # A readable reset IS persisted, and an expired one is dropped on load.
    budget.note(_limited(), now=NOW)
    loaded = GithubRate()
    loaded.bind(tmp_path)
    assert loaded.active_hold(now=NOW) is not None
    assert loaded.active_hold(now=LATER) is None


def test_seed_from_record_takes_active_holds_only():
    budget = GithubRate()
    row = {"identity": "octocat", "kind": "person", "limit": "graphql",
           "reset_at": RESET.isoformat(), "remaining": 0,
           "seen_at": NOW.isoformat(), "active": True}
    block = {"measured": True, "identities": [
        row,
        {**row, "identity": "expired", "reset_at": NOW.isoformat()},
        {**row, "identity": "inactive", "active": False},
    ]}
    budget.seed_from_record(block, now=NOW)
    assert set(budget.holds) == {"octocat"}
    assert budget.gate(now=NOW) is not None
    # Unmeasured, absent and malformed blocks seed nothing.
    budget.seed_from_record({"measured": False, "identities": [row]}, now=NOW)
    budget.seed_from_record(None, now=NOW)
    budget.seed_from_record({"measured": True, "identities": "bad"}, now=NOW)
    assert set(budget.holds) == {"octocat"}
    # A local hold is kept, not overwritten by the record's older sighting.
    mine = RateEvent(identity="octocat", kind="person", limit="rest", reset_at=LATER,
                     remaining=None, seen_at=NOW)
    budget.holds["octocat"] = mine
    budget.seed_from_record(block, now=NOW)
    assert budget.holds["octocat"] is mine


def test_resolve_identity_does_not_probe_github_while_held(monkeypatch):
    budget = GithubRate()
    budget.holds["octocat"] = RateEvent(identity="octocat", kind="person", limit="graphql",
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
    assert posted and "octocat" in posted and "graphql" in posted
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
    """CALL. The prune's `gh pr list` is a GitHub call too: gated while held, and its own
    death on the limit is recorded."""
    github_rate._budget.identity = "octocat"
    github_rate.note(_limited(), now=NOW)

    def boom(*_a, **_k):
        raise AssertionError("gh pr list called while the identity is held")

    monkeypatch.setattr(until_notices.subprocess, "run", boom)
    assert until_notices._wave_prs(tmp_path) is None

    github_rate.reset()
    monkeypatch.setattr(until_notices.subprocess, "run", lambda *a, **k: _limited())
    assert until_notices._wave_prs(tmp_path) is None
    assert github_rate.active(now=NOW), "the listing's own rate-limit death was not recorded"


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
    assert "waiting on GitHub's graphql limit for octocat until 2026-12-20T12:00:00Z" in text
    assert ("waiting on GitHub's rest limit for app[123] until the reset could not be read"
            in text)
    assert until_notices.rate_limit_text([]) == ""
