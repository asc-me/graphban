"""`gh` and `push` are measured each cycle, and a `gh` failure is not "no PR" (GRPH-2598).

The server's grant is pinned in backend/tests/test_drains_merger_gh.py. Here the
host's half: the probe, the cache that drops a stale True, the stamp that lands
before the merger asks, and a merge that failed because `gh` could not run
staying `done`.
"""
from __future__ import annotations

from pathlib import Path

from gbfleet import heartbeat, observe, propose as propose_mod, worktree as wt
from gbfleet.supervisor import Limits, Merger, Wave
from gbfleet.until import run

from tests.test_done_without_pr import _Client, _item
from tests.test_merge_after_sign_off import REPO, _Ledger, _done_item
from tests.test_supervisor import KEY, _factory
from tests.test_until_drain_record import Board, Ledger, P1, P2, _drain_clients, _scope


def test_measured_capabilities_keeps_only_a_true_probe():
    both = heartbeat.measured_capabilities(
        "/r", ["claude", ""], gh_probe=lambda r: True, push_probe=lambda r: True)
    assert both == ["claude", "gh", "push"]
    neither = heartbeat.measured_capabilities(
        "/r", ["claude"], gh_probe=lambda r: False, push_probe=lambda r: None)
    assert neither == ["claude"]

    def down(_repo):
        raise RuntimeError("unread")

    raised = heartbeat.measured_capabilities(
        "/r", (), gh_probe=down, push_probe=down)
    assert raised == []


def test_the_cache_does_not_keep_a_stale_gh():
    """Inside the interval the probe is not asked again. After it, a raise drops `gh`.

    Sabotage: keep `_extras` when the probe raises and the third read still lists `gh`.
    """
    calls = {"n": 0}

    def gh(_repo):
        calls["n"] += 1
        if calls["n"] > 1:
            raise RuntimeError("down")
        return True

    clock = {"t": 0.0}
    cache = heartbeat.CapabilityCache(
        "/r", interval=50, clock=lambda: clock["t"], gh_probe=gh,
        push_probe=lambda _r: False)
    first = cache.current(["claude"])
    assert first == ["claude", "gh"] and cache.probed is True and calls["n"] == 1
    second = cache.current(["codex"])
    assert second == ["codex", "gh"] and cache.probed is False and calls["n"] == 1
    clock["t"] = 50
    third = cache.current(["claude"])
    assert third == ["claude"] and cache.probed is True and calls["n"] == 2


class _Done:
    def __init__(self, code, err=""):
        self.returncode = code
        self.stderr = err
        self.stdout = ""


def test_can_push_is_a_dry_run_and_unread_is_not_a_capability(monkeypatch):
    calls: list[list[str]] = []

    def run(argv, **_kw):
        calls.append(list(argv))
        return _Done(0)

    monkeypatch.setattr(wt, "remote_for", lambda _repo: "origin")
    # `git_env` asks git for an ssh command. That is not the push under test.
    monkeypatch.setattr(wt, "git_env", lambda *_a, **_k: None)
    monkeypatch.setattr(wt.subprocess, "run", run)
    assert wt.can_push("/repo") is True
    assert calls == [["git", "push", "--dry-run", "origin", "HEAD"]]
    assert "--force" not in calls[0]

    calls.clear()
    monkeypatch.setattr(wt.subprocess, "run", lambda *a, **k: _Done(1, "Authentication failed"))
    assert wt.can_push("/repo") is False
    monkeypatch.setattr(wt.subprocess, "run", lambda *a, **k: _Done(1, "protected branch"))
    assert wt.can_push("/repo") is True
    monkeypatch.setattr(wt.subprocess, "run", lambda *a, **k: _Done(1, "[rejected] fetch first"))
    assert wt.can_push("/repo") is True
    monkeypatch.setattr(wt.subprocess, "run", lambda *a, **k: (_ for _ in ()).throw(OSError("down")))
    assert wt.can_push("/repo") is None

    calls.clear()
    monkeypatch.setattr(wt, "remote_for", lambda _repo: "")
    monkeypatch.setattr(wt.subprocess, "run", lambda *a, **k: calls.append(list(a[0])) or _Done(0))
    assert wt.can_push("/repo") is None and calls == []
    monkeypatch.setattr(wt, "remote_for", lambda _repo: (_ for _ in ()).throw(OSError("no git")))
    assert wt.can_push("/repo") is None


def test_gh_can_read_prs_fails_closed(monkeypatch):
    calls: list[list[str]] = []
    monkeypatch.setattr(wt, "remote_for", lambda _repo: "")
    monkeypatch.setattr(
        wt.subprocess, "run",
        lambda *a, **k: calls.append(list(a[0])) or _Done(0))
    assert wt.gh_can_read_prs("/repo") is False and calls == []

    monkeypatch.setattr(wt, "remote_for", lambda _repo: "origin")

    def run(argv, **_kw):
        calls.append(list(argv))
        return _Done(0)

    monkeypatch.setattr(wt.subprocess, "run", run)
    assert wt.gh_can_read_prs("/repo") is True
    assert calls[-1] == ["gh", "api", "--include", "repos/{owner}/{repo}/pulls?per_page=1"]
    monkeypatch.setattr(wt.subprocess, "run", lambda *a, **k: _Done(1, "gh auth login"))
    assert wt.gh_can_read_prs("/repo") is False
    monkeypatch.setattr(wt.subprocess, "run", lambda *a, **k: _Done(1, "HTTP 404: Not Found"))
    assert wt.gh_can_read_prs("/repo") is False
    monkeypatch.setattr(wt.subprocess, "run", lambda *a, **k: _Done(1, "temporary failure"))
    assert wt.gh_can_read_prs("/repo") is None
    monkeypatch.setattr(wt.subprocess, "run", lambda *a, **k: (_ for _ in ()).throw(TimeoutError()))
    assert wt.gh_can_read_prs("/repo") is None


def test_capabilities_are_stamped_before_the_merger_asks(
        git_repo, tmp_path, scripts, state, monkeypatch):
    """Sabotage: move the stamp to after `merger.tick` and the first tick sees no post."""
    monkeypatch.setattr(wt, "gh_can_read_prs", lambda repo, **_k: True)
    monkeypatch.setattr(wt, "can_push", lambda repo, **_k: True)
    board = Board(Ledger([_scope(P1)]))
    seen: list[list[dict]] = []

    def tick(self, wave, **_kw):
        seen.append([dict(post) for post in board.host_posts])
        return False

    monkeypatch.setattr(Merger, "tick", tick)
    workspace = tmp_path / "ws"
    planner, supervisor = _drain_clients(workspace, board)
    run(git_repo, _factory(scripts, "works_then_exits"), planner, supervisor,
        api_key=KEY, server="http://gb.invalid", adapter="fake", state=state,
        workspace=workspace, poll=0, sleep=lambda _s: None, empty_ticks=1,
        limits=Limits(max_workers=1), drain="main", merge=True)
    assert seen, "the merger was asked"
    stamps = [post for post in seen[0] if post.get("renew_leases") is False]
    assert stamps, "the declaration lands before the first tick"
    body = stamps[0]
    assert body["update_offer"] is False
    assert "gh" in body["capabilities"] and "push" in body["capabilities"]
    # The stamp and the later keep share one host id. Omitting it here opens a
    # second drain_hosts row that never carried an id (GRPH-2596, GRPH-2598).
    assert isinstance(body.get("host_id"), str) and len(body["host_id"]) >= 16


def test_the_capability_stamp_repeats_the_scopes_this_host_seats(
        git_repo, tmp_path, scripts, state, monkeypatch):
    """A declaration replaces scopes. The stamp repeats the ones this host seats.

    Sabotage: drop the scopes copy in `_declare_capabilities`. The stamp omits
    them, and the server reads an omitted list as seating the whole record.
    """
    monkeypatch.setattr(wt, "gh_can_read_prs", lambda repo, **_k: True)
    monkeypatch.setattr(wt, "can_push", lambda repo, **_k: True)
    ledger = Ledger([_scope(P1), _scope(P2)], name="main")
    board = Board(ledger, {"GRPH-1": {"prd_id": P1}, "GRPH-2": {"prd_id": P2}})
    seen: list[list[dict]] = []

    def tick(self, wave, **_kw):
        seen.append([dict(post) for post in board.host_posts])
        return False

    monkeypatch.setattr(Merger, "tick", tick)
    workspace = tmp_path / "ws"
    planner, supervisor = _drain_clients(workspace, board)
    run(git_repo, _factory(scripts, "works_then_exits"), planner, supervisor,
        api_key=KEY, server="http://gb.invalid", adapter="fake", state=state,
        workspace=workspace, poll=0, sleep=lambda _s: None, empty_ticks=1,
        limits=Limits(max_workers=1), prd=P1, merge=True)
    assert seen, "the merger was asked"
    stamps = [post for post in seen[0] if post.get("renew_leases") is False]
    assert stamps, "the declaration lands before the first tick"
    assert stamps[0].get("scopes") == [P1]


def _gh_view(monkeypatch, reason_for):
    events = []
    proposals: list[str] = []
    monkeypatch.setattr(propose_mod, "find", lambda: "/usr/bin/gh")
    monkeypatch.setattr(propose_mod, "view", lambda repo, sel: (None, reason_for(sel)))

    def fake_propose(repo, branch, base, **_kw):
        proposals.append(branch)
        return propose_mod.Proposed(branch=branch, url="", ok=False, reason="should not run")

    monkeypatch.setattr(propose_mod, "propose", fake_propose)
    monkeypatch.setattr(observe, "emit", lambda event, **kw: events.append((event, kw)))
    return events, proposals


def test_a_gh_auth_failure_read_as_no_pr_stays_done(monkeypatch):
    """Sabotage: delete the `gh_merge_failure` return in `Merger._attempt` and this
    item leaves `watching` — the reason still says "no PR for"."""
    events, proposals = _gh_view(
        monkeypatch, lambda sel: f"no PR for {sel}: gh auth login")
    client = _Client(_item())
    merger = Merger(REPO, client, enabled=True, base="origin/main")

    merger.tick(Wave())

    assert "GRPH-1440" in merger.watching
    assert client.wrote("bounce") == []
    assert client.items["GRPH-1440"]["status"] == "done"
    assert proposals == []
    assert not any(kind == "merge_left_done" for kind, _kw in events)


def test_a_gh_pr_merge_failure_stays_done(monkeypatch):
    def fake_merge(*_a, **_k):
        return propose_mod.Merged(
            item="GRPH-1440", selector="gb/p73-118", skipped=True,
            reason="gh pr merge failed: gh auth login")

    monkeypatch.setattr(propose_mod, "merge", fake_merge)
    events = []
    monkeypatch.setattr(observe, "emit", lambda event, **kw: events.append((event, kw)))
    client = _Client(_item())
    merger = Merger(REPO, client, enabled=True, base="origin/main")

    merger.tick(Wave())

    assert "GRPH-1440" in merger.watching
    assert client.wrote("bounce") == []
    assert client.items["GRPH-1440"]["status"] == "done"
    assert not any(kind == "merge_left_done" for kind, _kw in events)


def test_a_lease_refused_for_lack_of_gh_is_said():
    class Client(_Ledger):
        def post_merger_lease(self, **_kw):
            return {"held": False, "in_drain": True, "drain": "main", "holder": None,
                    "expires_at": None,
                    "reason": "merger lease refused: this host's declaration lacks gh"}

    client = Client({"G-1": _done_item("G-1")})
    merger = Merger(Path("/tmp/does-not-matter"), client, enabled=True, agent_id="host-a",
                    drain="main", discover=False)
    merger.watching["G-1"] = "gb/w-1"

    merger.tick(Wave())

    assert "lacks gh" in merger.lease_said
    assert "G-1" in merger.watching
    assert client.wrote("bounce") == []
