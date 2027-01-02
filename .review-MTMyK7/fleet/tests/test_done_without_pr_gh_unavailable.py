"""A merge pass whose `gh` is not logged in leaves signed-off items `done` (GRPH-2588).

Seen on the GRPH-L1 drain: `gh` had no credential, every `pr view` failed, the failure read
as "no PR for …", `gh pr create` failed the same way, and `_leave_done` reopened four
signed-off items whose open PRs were recorded on them. The drain then rebuilt them.

Sabotage: drop the `gh_unauthenticated` branch in `propose.view`, so the auth failure reads
as "no PR" again. `test_an_unauthenticated_gh_does_not_reopen_a_signed_off_item` fails: the
item is bounced to `next`.
"""
from __future__ import annotations

import subprocess

from gbfleet import observe
from gbfleet import propose as propose_mod
from gbfleet import supervisor as sup
from gbfleet.supervisor import Merger, Wave

from tests.test_merge_after_sign_off import REPO, _done_item, _Ledger
from tests.test_propose import REVIEWED

#: What `gh` 2.x prints with no `gh auth login` and no GH_TOKEN.
NOT_LOGGED_IN = ("To get started with GitHub CLI, please run:  gh auth login\n"
                 "Alternatively, populate the GH_TOKEN environment variable with a GitHub API "
                 "authentication token.")


class _Client(_Ledger):
    def __init__(self, items):
        super().__init__(items)
        self.observed = []

    def post_observation(self, **payload):
        self.observed.append(payload)
        return {}


def _item(item_id: str, number: int, branch: str) -> dict:
    row = _done_item(item_id, branch=branch)
    row["evidence"].append({
        "kind": "url", "url": f"https://github.com/o/r/pull/{number}",
        "detail": f"draft PR opened by gbfleet for {branch}",
    })
    return row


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


def _unauthenticated(args):
    return subprocess.CompletedProcess(["gh", *args], 4, "", NOT_LOGGED_IN)


def _writes(client) -> list[tuple[str, dict]]:
    return [(tool, kw) for tool, kw in client.calls
            if tool == "bounce" or (tool == "update_item" and "status" in kw)]


def test_an_unauthenticated_gh_does_not_reopen_a_signed_off_item(monkeypatch):
    events, calls = _wire(monkeypatch, _unauthenticated)
    client = _Client({"GRPH-2563": _item("GRPH-2563", 3287, "gb/line-1"),
                      "GRPH-2572": _item("GRPH-2572", 3273, "gb/line-2")})
    merger = Merger(REPO, client, enabled=True, base="origin/main", agent_id="GRPH-PLANNER")
    wave = Wave()

    merger.tick(wave)

    assert calls, "the pass did ask gh"
    assert _writes(client) == [], "nothing was bounced, blocked or reopened"
    assert all(r["status"] == "done" for r in client.items.values())
    assert not any(kind == "merge_left_done" for kind, _ in events), events
    assert not any(a[:2] == ("pr", "create") for a in calls), "no sibling PR was attempted"
    for item_id in ("GRPH-2563", "GRPH-2572"):
        got = wave.merged[item_id]
        assert got.reason.startswith(propose_mod.GH_UNAUTHENTICATED), got.reason
        assert not got.final, "held, so the next tick asks again once gh is logged in"
        assert item_id in merger.watching


def test_the_missing_credential_is_said_once_for_the_whole_pass(monkeypatch):
    events, _ = _wire(monkeypatch, _unauthenticated)
    client = _Client({"GRPH-2563": _item("GRPH-2563", 3287, "gb/line-1"),
                      "GRPH-2572": _item("GRPH-2572", 3273, "gb/line-2")})
    merger = Merger(REPO, client, enabled=True, base="origin/main")

    merger.tick(Wave())
    merger.asked_at.clear()
    merger.tick(Wave())

    notices = [kw for kind, kw in events
               if kind == "wait" and kw.get("kind") == "gh_unauthenticated"]
    assert len(notices) == 1, notices
    assert "GH_TOKEN" in notices[0]["detail"]
    assert not any(kind == "wait" and kw.get("kind") == "done_without_pr"
                   for kind, kw in events), events


def test_an_unauthenticated_create_is_held_not_done_without_a_pr(monkeypatch):
    """No PR recorded and the view says plainly there is none, but the create dies on the
    credential: still a host fact, so the item stays `done`."""
    def gh(args):
        if args[:2] == ("pr", "create"):
            return _unauthenticated(args)
        return subprocess.CompletedProcess(["gh", *args], 1, "", "no pull requests found")

    events, _ = _wire(monkeypatch, gh)
    client = _Client({"GRPH-1440": _done_item("GRPH-1440", branch="gb/p73-118")})
    merger = Merger(REPO, client, enabled=True, base="origin/main", agent_id="GRPH-PLANNER")
    wave = Wave()

    merger.tick(wave)

    assert _writes(client) == []
    assert wave.merged["GRPH-1440"].reason.startswith(propose_mod.GH_UNAUTHENTICATED)
    assert "GRPH-1440" in merger.watching
    assert any(kw.get("kind") == "gh_unauthenticated" for kind, kw in events if kind == "wait")


def test_a_recorded_pr_for_the_branch_is_not_reopened_on_a_gh_failure_alone(monkeypatch):
    """Any other gh failure on an item that records a PR for its branch is a hold too."""
    def gh(args):
        return subprocess.CompletedProcess(["gh", *args], 1, "", "dial tcp: lookup api.github.com")

    events, _ = _wire(monkeypatch, gh)
    client = _Client({"GRPH-2573": _item("GRPH-2573", 3285, "gb/line-3")})
    merger = Merger(REPO, client, enabled=True, base="origin/main", agent_id="GRPH-PLANNER")
    wave = Wave()

    merger.tick(wave)

    assert _writes(client) == []
    assert wave.merged["GRPH-2573"].reason.startswith("held: GRPH-2573 records")
    assert not any(kind == "merge_left_done" for kind, _ in events)


def test_gh_unauthenticated_reads_the_forms_gh_prints():
    assert propose_mod.gh_unauthenticated(NOT_LOGGED_IN)
    assert propose_mod.gh_unauthenticated("You are not logged into any GitHub hosts. "
                                          "Run gh auth login to authenticate.")
    assert propose_mod.gh_unauthenticated("HTTP 401: Bad credentials (https://api.github.com/graphql)")
    assert not propose_mod.gh_unauthenticated("no pull requests found for branch \"gb/x\"")
    assert not propose_mod.gh_unauthenticated("")
