"""A merge that fails only on GitHub's rate limit waits for the reset (GRPH-2636).

On 2026-12-17 GRPH-2628 was signed off while the account's GraphQL limit was spent.
`gh pr view` answered "API rate limit already exceeded", the merger read that as
"done without a PR", and blocked the item "needs a person". The limit resets
within the hour. Nothing needed a person.

Sabotage: make `github_rate_limited` return False, so the limit sentence is an
ordinary `gh` failure. `test_a_rate_limit_leaves_a_signed_off_item_and_retries_after_reset`
fails because the item is blocked.
"""
from __future__ import annotations

import subprocess
import time
from datetime import datetime, timezone

from gbfleet import observe
from gbfleet import propose as propose_mod
from gbfleet import supervisor as sup
from gbfleet.client import ToolFailed
from gbfleet.supervisor import MERGE_RECHECK_S, Merger, Wave

from tests.test_merge_after_sign_off import REPO, _done_item, _Ledger
from tests.test_propose import REVIEWED

RATE = "GraphQL: API rate limit already exceeded for user ID 1"


class _Client(_Ledger):
    """Bounce is the server's `no merge is pending`, so a real miss is blocked."""

    def __init__(self, items):
        super().__init__(items)
        self.observed = []

    def call(self, tool, **kw):
        if tool == "bounce":
            self.calls.append((tool, kw))
            raise ToolFailed("bounce", "conflict", sup.NO_MERGE_PENDING)
        if tool == "update_item" and "status" in kw:
            row = self.items[kw["id"]]
            row["status"] = kw["status"]
            if "blocker" in kw:
                row["blocker"] = kw["blocker"]
        return super().call(tool, **kw)

    def post_observation(self, **payload):
        self.observed.append(payload)
        return {}


def _item() -> dict:
    return _done_item("GRPH-2628", branch="gb/p133-2628")


def _wire(monkeypatch, gh):
    events = []
    calls = []

    def fake_gh(repo, *args, timeout=60.0):
        calls.append(args)
        return gh(args)

    monkeypatch.setattr(propose_mod, "find", lambda: "/usr/bin/gh")
    monkeypatch.setattr(propose_mod, "_gh", fake_gh)
    monkeypatch.setattr(sup.wt_mod, "commits_beyond_base", lambda *a, **k: 2)
    monkeypatch.setattr(sup.wt_mod, "count_beyond_base", lambda *a, **k: 2)
    monkeypatch.setattr(sup.wt_mod, "branch_ref", lambda repo, branch: branch)
    monkeypatch.setattr(propose_mod, "title_subject", lambda *a, **k: "subject")
    monkeypatch.setattr(sup, "_branch_head", lambda *a: REVIEWED)
    monkeypatch.setattr(observe, "emit", lambda event, **kw: events.append((event, kw)))
    return events, calls


def _rate(args, reset: int):
    err = f"{RATE}\nX-RateLimit-Reset: {reset}\n"
    return subprocess.CompletedProcess(["gh", *args], 1, "", err)


def _writes(client) -> list[tuple[str, dict]]:
    return [(tool, kw) for tool, kw in client.calls
            if tool == "bounce" or (tool == "update_item" and "status" in kw)]


def _limits(events) -> list[dict]:
    return [kw for kind, kw in events
            if kind == "wait" and kw.get("kind") == "github_rate_limited"]


def test_a_rate_limit_leaves_a_signed_off_item_and_retries_after_reset(monkeypatch):
    """`pr view` and `pr create` both answer the limit. The item stays done, the
    log names the reset, and gh is not asked again until that moment."""
    reset = int(time.time()) + 3600
    shown = datetime.fromtimestamp(reset, timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")

    def gh(args):
        return _rate(args, reset)

    events, calls = _wire(monkeypatch, gh)
    client = _Client({"GRPH-2628": _item()})
    merger = Merger(REPO, client, enabled=True, base="origin/main", agent_id="GRPH-PLANNER")
    start = 1_000.0

    merger.tick(Wave(), now=lambda: start)

    assert calls, "the pass did ask gh"
    assert not any(a[:2] == ("pr", "create") for a in calls), "a limited view does not open a PR"
    assert _writes(client) == []
    assert client.items["GRPH-2628"]["status"] == "done"
    assert "needs a person" not in str(client.items["GRPH-2628"].get("blocker") or "")
    assert "GRPH-2628" in merger.watching
    assert not any(kind == "merge_left_done" for kind, _ in events), events
    limits = _limits(events)
    assert limits and limits[0]["item"] == "GRPH-2628"
    assert RATE in limits[0]["detail"]
    assert shown in limits[0]["detail"]
    assert not wave_blocked(client)
    asked = len(calls)

    merger.tick(Wave(), now=lambda: start + MERGE_RECHECK_S + 30)
    assert len(calls) == asked, "before the reset the next cycle does not ask gh"

    merger.tick(Wave(), now=lambda: start + 3600 + MERGE_RECHECK_S)
    assert len(calls) > asked, "the first cycle after the reset asks again"


def wave_blocked(client) -> bool:
    return client.items["GRPH-2628"].get("status") == "blocked"


def test_a_rate_limited_create_leaves_the_item_for_the_reset(monkeypatch):
    """The PR really is absent, and opening it dies on the same limit."""
    reset = int(time.time()) + 3600
    shown = datetime.fromtimestamp(reset, timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")

    def gh(args):
        if args[:2] == ("pr", "create"):
            return _rate(args, reset)
        if args[:1] == ("api",):
            if "pulls?state=" in " ".join(args):
                # The merged listing is a conditional REST read (GRPH-2635). Answer it
                # readably empty — the PR really is absent — so the create is attempted
                # and dies on the limit, which is what this test is about. A rate-limited
                # listing would legitimately withhold the create (GRPH-1752).
                return subprocess.CompletedProcess(
                    ["gh", *args], 0, 'HTTP/2.0 200 OK\r\nETag: "e"\r\n\r\n[]', "")
            return _rate(args, reset)
        return subprocess.CompletedProcess(
            ["gh", *args], 1, "", 'no pull requests found for branch "gb/p133-2628"')

    events, calls = _wire(monkeypatch, gh)
    client = _Client({"GRPH-2628": _item()})
    merger = Merger(REPO, client, enabled=True, base="origin/main", agent_id="GRPH-PLANNER")

    merger.tick(Wave(), now=lambda: 2_000.0)

    assert any(a[:2] == ("pr", "create") for a in calls)
    assert _writes(client) == []
    assert client.items["GRPH-2628"]["status"] == "done"
    assert "GRPH-2628" in merger.watching
    assert not any(kind == "merge_left_done" for kind, _ in events), events
    limits = _limits(events)
    assert limits and shown in limits[0]["detail"]
    assert not any(kind == "wait" and kw.get("kind") == "done_without_pr"
                   for kind, kw in events), events


def test_any_other_pr_failure_still_blocks(monkeypatch):
    """The same signed-off item, answered by a validation error, is blocked."""
    def gh(args):
        if args[:2] == ("pr", "create"):
            return subprocess.CompletedProcess(
                ["gh", *args], 1, "", "HTTP 422: Validation Failed")
        return subprocess.CompletedProcess(
            ["gh", *args], 1, "", 'no pull requests found for branch "gb/p133-2628"')

    events, _ = _wire(monkeypatch, gh)
    client = _Client({"GRPH-2628": _item()})
    merger = Merger(REPO, client, enabled=True, base="origin/main", agent_id="GRPH-PLANNER")

    merger.tick(Wave(), now=lambda: 3_000.0)

    assert client.items["GRPH-2628"]["status"] == "blocked"
    blocker = client.items["GRPH-2628"]["blocker"]
    assert blocker.startswith("needs a person: merge did not land")
    assert "Validation Failed" in blocker
    assert any(kind == "merge_left_done" for kind, _ in events)
    assert "GRPH-2628" not in merger.watching
