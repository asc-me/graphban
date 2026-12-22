"""A `done` item whose branch has no PR is proposed, or waited on by name (GRPH-1457).

`until --merge` logged `{"item": "GRPH-1440", "skipped": true, "detail": "no PR for
gb/p73-118"}` and nothing else: the item read `done` while its code was on no PR.
"""
from __future__ import annotations

import subprocess
from pathlib import Path

from gbfleet import observe
from gbfleet import propose as propose_mod
from gbfleet import supervisor as sup
from gbfleet.supervisor import Merger, Wave

from tests.conftest import _git
from tests.test_merge_after_sign_off import REPO, _done_item, _Ledger
from tests.test_propose import REVIEWED


class _Client(_Ledger):
    def __init__(self, items):
        super().__init__(items)
        self.observed = []

    def post_observation(self, **payload):
        self.observed.append(payload)
        return {}


def _wire(monkeypatch, *, ahead=2, url="https://github.com/o/r/pull/7"):
    events = []
    monkeypatch.setattr(propose_mod, "find", lambda: "/usr/bin/gh")
    monkeypatch.setattr(propose_mod, "view",
                        lambda repo, sel: (None, f"no PR for {sel}: none") if "/pull/" not in sel
                        else (None, "later"))
    monkeypatch.setattr(sup.wt_mod, "commits_beyond_base", lambda *a, **k: ahead)
    monkeypatch.setattr(sup.wt_mod, "count_beyond_base", lambda *a, **k: ahead)
    monkeypatch.setattr(sup.wt_mod, "branch_ref", lambda repo, branch: branch)
    monkeypatch.setattr(propose_mod, "title_subject", lambda *a, **k: "subject")
    proposals = []

    def fake_propose(repo, branch, base, **kw):
        proposals.append(branch)
        return propose_mod.Proposed(branch=branch, url=url, ok=bool(url),
                                    reason="" if url else "gh pr create failed")
    monkeypatch.setattr(propose_mod, "propose", fake_propose)
    monkeypatch.setattr(sup, "_branch_head", lambda *a: REVIEWED)
    monkeypatch.setattr(observe, "emit", lambda event, **kw: events.append((event, kw)))
    return events, proposals


def _item():
    row = _done_item("GRPH-1440", branch="gb/p73-118")
    return {"GRPH-1440": row}


def test_a_done_item_with_a_branch_and_no_pr_gets_a_pr(monkeypatch):
    events, proposals = _wire(monkeypatch)
    client = _Client(_item())
    merger = Merger(REPO, client, enabled=True, base="origin/main")

    merger.tick(Wave())

    assert proposals == ["gb/p73-118"]
    assert client.observed and client.observed[0]["url"].endswith("/pull/7")
    assert "GRPH-1440" in merger.watching, "proposed, so the next tick merges it"


def test_when_it_cannot_be_proposed_a_wait_names_the_item_never_a_silent_skip(monkeypatch):
    events, _ = _wire(monkeypatch, url="")
    client = _Client(_item())
    merger = Merger(REPO, client, enabled=True, base="origin/main")
    wave = Wave()

    merger.tick(wave)

    waits = [kw for kind, kw in events if kind == "wait"]
    assert any(w.get("item") == "GRPH-1440" and "no PR" in w["detail"] for w in waits), events
    assert not any(kind == "merge" and kw.get("skipped") for kind, kw in events), events
    # GRPH-1348: giving up is not a hold. The item leaves watching, and the drain log
    # names it. Staying `done` is the defect this test used to accept.
    assert "GRPH-1440" not in merger.watching
    assert not wave.merged["GRPH-1440"].final
    left = [kw for kind, kw in events if kind == "merge_left_done"]
    assert left and left[0]["item"] == "GRPH-1440" and "done without a PR" in left[0]["detail"]


def test_a_branch_with_nothing_beyond_the_base_waits_rather_than_proposing(monkeypatch):
    events, proposals = _wire(monkeypatch, ahead=0)
    merger = Merger(REPO, _Client(_item()), enabled=True, base="origin/main")

    merger.tick(Wave())

    assert proposals == []
    assert any(kind == "wait" and kw.get("item") == "GRPH-1440" for kind, kw in events)


def _pushed(branch):
    return sup.wt_mod.Pushed(branch=branch, ok=True)


class _OutcomeClient:
    def __init__(self):
        self.observed = []

    def post_observation(self, **payload):
        self.observed.append(payload)
        return {}


def test_a_host_without_gh_records_the_build_and_does_not_open_a_pr(monkeypatch):
    """Sabotage: drop the `opens_prs` branch in `_publish` and this calls `_propose`."""
    proposed = []
    monkeypatch.setattr(sup, "_propose", lambda *a, **k: proposed.append(True))
    monkeypatch.setattr(sup.wt_mod, "push_branch", lambda *a, **k: _pushed("gb/handoff"))
    monkeypatch.setattr(sup.wt_mod, "commits_beyond_base", lambda *a, **k: 1)
    monkeypatch.setattr(sup, "_branch_head", lambda *a: REVIEWED)
    monkeypatch.setattr(sup.tp_mod, "pushed_diff", lambda *a, **k: None)
    monkeypatch.setattr(sup.tp_mod, "diff_symbols", lambda *a, **k: [])
    client = _OutcomeClient()
    wave = Wave(capabilities=["push"])
    tree = sup.Worktree(path=REPO, branch="gb/handoff", repo=REPO, base="main")

    sup._publish(wave, tree, client=client, propose_prs=True)
    sup._record_build_outcome(
        wave, client, tree, ["GRPH-1440"],
        sup.Reaped(disposition=sup.wt_mod.Disposition.CLEAN, branch="gb/handoff"))

    assert proposed == []
    assert wave.pr_handoff["gb/handoff"] == propose_mod.NO_GH_HANDOFF
    outcomes = [p for p in client.observed if p.get("kind") == "build_outcome"]
    assert outcomes and outcomes[0]["outcome"] == "committed"
    assert "this host has no gh" in (outcomes[0].get("reason") or "")


def test_a_host_that_was_not_measured_still_opens_a_pr(monkeypatch):
    """None is not a routed host. Sabotage is the test above: this one stays green."""
    proposed = []
    monkeypatch.setattr(sup, "_propose", lambda *a, **k: proposed.append(True))
    monkeypatch.setattr(sup.wt_mod, "push_branch", lambda *a, **k: _pushed("gb/handoff"))
    wave = Wave()
    tree = sup.Worktree(path=REPO, branch="gb/handoff", repo=REPO, base="main")

    sup._publish(wave, tree, propose_prs=True)

    assert proposed == [True]
    assert wave.pr_handoff == {}


class _Record(_Client):
    def __init__(self, items, hosts):
        super().__init__(items)
        self.notices = []
        self.hosts = hosts

    def post_drain_notice(self, **payload):
        self.notices.append(payload)
        return {"posted": True}

    def call(self, tool, **kw):
        if tool == "fleet_status":
            return {"agents": [], "release_ref": self.release,
                    "drains": [{"name": "main", "hosts": self.hosts}]}
        return super().call(tool, **kw)


def test_no_gh_host_leaves_a_signed_off_item_done_and_posts_one_notice(monkeypatch):
    """Sabotage: drop the `not opens_prs` return in `Merger.tick` and the item leaves done.

    A later tick whose list declares `gh` opens the PR and clears the notice.
    """
    events, proposals = _wire(monkeypatch, url="")
    url = {"value": ""}

    def fake_propose(repo, branch, base, **kw):
        proposals.append(branch)
        opened = url["value"]
        return propose_mod.Proposed(
            branch=branch, url=opened, ok=bool(opened),
            reason="" if opened else "gh pr create failed")

    monkeypatch.setattr(propose_mod, "propose", fake_propose)
    client = _Record(_item(), [{"live": True, "capabilities": ["push"], "host": "box"}])
    merger = Merger(REPO, client, enabled=True, base="origin/main", drain="main")

    merger.tick(Wave(capabilities=["push"]))

    assert proposals == []
    assert client.items["GRPH-1440"]["status"] == "done"
    assert not any(kind == "merge_left_done" for kind, _kw in events)
    assert len(client.notices) == 1
    assert client.notices[0]["condition"] == "gh"
    assert client.notices[0]["open_items"] == [
        {"item": "GRPH-1440", "reason": "waiting on gh"}]
    merger.tick(Wave(capabilities=["push"]))
    assert len(client.notices) == 1, "the same waiting items are one notice"

    url["value"] = "https://github.com/o/r/pull/9"
    client.hosts = [{"live": True, "capabilities": ["gh", "push"], "host": "mac"}]
    merger.tick(Wave(capabilities=["gh", "push"]))

    assert proposals == ["gb/p73-118"]
    assert client.items["GRPH-1440"]["status"] == "done"
    assert client.notices[-1]["open_items"] == []


def test_a_capable_host_opens_the_handed_off_pr_without_changing_status(monkeypatch):
    """The build finished in review. The host that declares gh opens the PR.

    The compare ref is stubbed: this repo path is not a clone. The two-clone
    test is what fails when the bare branch name is what gets compared.
    """
    _events, proposals = _wire(monkeypatch)
    monkeypatch.setattr(
        sup.wt_mod, "handed_compare_ref", lambda _repo, branch: (branch, ""))
    row = _done_item("GRPH-1440", branch="gb/p73-118", status="review")
    row["evidence"].append({"kind": "note", "detail": propose_mod.NO_GH_HANDOFF, "url": ""})
    client = _Client({"GRPH-1440": row})
    merger = Merger(REPO, client, enabled=True, base="origin/main", drain="main")

    merger.tick(Wave(capabilities=["gh", "push"]))

    assert proposals == ["gb/p73-118"]
    assert client.items["GRPH-1440"]["status"] == "review"
    assert client.observed and client.observed[0]["kind"] == "pr_opened"
    assert not any(kw.get("status") for _t, kw in client.calls if _t == "update_item")


def _two_clones(git_repo, tmp_path: Path):
    """Builder clone plus a second clone that has only what the builder pushed.

    The second clone is the capable host: it must not already have `gb/handed`
    as a local branch. Returns `(merger_repo, bare)`.
    """
    bare = tmp_path / "origin.git"
    subprocess.run(["git", "init", "-q", "--bare", "-b", "main", str(bare)], check=True)
    _git(git_repo, "remote", "add", "origin", str(bare))
    _git(git_repo, "push", "-q", "origin", "main")
    merger_repo = tmp_path / "merger"
    subprocess.run(["git", "clone", "-q", str(bare), str(merger_repo)], check=True)
    return merger_repo


def _handed_row():
    row = _done_item("GRPH-1440", branch="gb/handed", status="review")
    row["evidence"].append({"kind": "note", "detail": propose_mod.NO_GH_HANDOFF, "url": ""})
    return row


def _tick_handoff(monkeypatch, merger_repo):
    events = []
    opened = {}
    monkeypatch.setattr(observe, "emit", lambda event, **kw: events.append((event, kw)))

    def fake_propose(repo, branch, base, **kw):
        opened["branch"] = branch
        opened["head"] = kw.get("head") or ""
        opened["base"] = base
        return propose_mod.Proposed(
            branch=branch, url="https://github.com/o/r/pull/11", ok=True)

    monkeypatch.setattr(propose_mod, "propose", fake_propose)
    client = _Client({"GRPH-1440": _handed_row()})
    merger = Merger(merger_repo, client, enabled=True, base="main", drain="main")
    merger.tick(Wave(capabilities=["gh", "push"]))
    return events, opened, client


def test_a_capable_host_opens_a_pr_for_the_branch_another_host_pushed(
        git_repo, tmp_path, monkeypatch):
    """Sabotage: compare the bare branch name in `_open_handed_pr` and this proposes nothing.

    The capable clone has no local `gb/handed`. `rev-list main..gb/handed` is an
    unknown revision, which `commits_beyond_base` reports as zero. The ref that
    is ahead is `origin/gb/handed`, and the PR head stays the bare name.
    """
    _git(git_repo, "checkout", "-q", "-b", "gb/handed")
    (git_repo / "work.txt").write_text("from the host without gh\n", encoding="utf-8")
    _git(git_repo, "add", "work.txt")
    _git(git_repo, "commit", "-qm", "GRPH-1440: pushed by a host without gh")
    sha = _git(git_repo, "rev-parse", "HEAD")
    merger_repo = _two_clones(git_repo, tmp_path)
    _git(git_repo, "push", "-q", "origin", "gb/handed")
    missing = subprocess.run(
        ["git", "rev-parse", "--verify", "--quiet", "refs/heads/gb/handed"],
        cwd=merger_repo, capture_output=True, text=True)
    assert missing.returncode != 0, "the capable clone must not already have the local branch"

    events, opened, client = _tick_handoff(monkeypatch, merger_repo)

    assert opened["branch"] == "gb/handed"
    assert opened["head"] == sha
    assert _git(merger_repo, "rev-parse", "origin/gb/handed") == sha
    assert client.items["GRPH-1440"]["status"] == "review"
    assert any(kind == "wait" and kw.get("kind") == "gh_handoff_opened" for kind, kw in events)


def test_a_handed_branch_the_capable_host_cannot_read_waits_by_name(
        git_repo, tmp_path, monkeypatch):
    """Nothing pushed. A silent False would leave the item with no PR and no wait."""
    merger_repo = _two_clones(git_repo, tmp_path)

    events, opened, _client = _tick_handoff(monkeypatch, merger_repo)

    assert opened == {}
    waits = [kw for kind, kw in events if kind == "wait" and kw.get("kind") == "gh_handoff"]
    assert waits and waits[0]["item"] == "GRPH-1440"
    assert "could not read" in waits[0]["detail"]


def test_a_handed_branch_with_nothing_beyond_the_base_waits_by_name(
        git_repo, tmp_path, monkeypatch):
    merger_repo = _two_clones(git_repo, tmp_path)
    _git(git_repo, "push", "-q", "origin", "main:gb/handed")

    events, opened, _client = _tick_handoff(monkeypatch, merger_repo)

    assert opened == {}
    waits = [kw for kind, kw in events if kind == "wait" and kw.get("kind") == "gh_handoff"]
    assert waits and waits[0]["item"] == "GRPH-1440"
    assert "no commits beyond" in waits[0]["detail"]


def test_a_host_without_push_seats_nothing_and_says_so():
    """Sabotage: drop the `push` check in `DrainLeases.acquire` and this seats."""
    from gbfleet import heartbeat

    asked = []

    class _Server:
        def post_cluster_lease(self, **kw):
            asked.append(kw)
            return {"granted": True}

    leases = heartbeat.DrainLeases(
        _Server(), drain="main", agent_id="GRPH-A1", host="box", tip=lambda _b: (True, "abc"))
    assert leases.acquire("GRPH-1", ["GRPH-1"]) is True
    assert asked, "a list that was never posted is not 'lacks push'"

    asked.clear()
    leases.note_capabilities(["gh"])
    assert leases.acquire("GRPH-1", ["GRPH-1"]) is False
    assert asked == []
    assert leases._said.get("no-push", "").find("this host has no push; seating nothing") >= 0

    leases.note_capabilities(["gh", "push"])
    assert leases.acquire("GRPH-2", ["GRPH-2"]) is True
    assert asked
