"""GRPH-1843 — an empty review branch does not keep holding its areas.

Sabotage for the first test: restore `return True` at the top of
`_renew_review_hold`. The hold is renewed unconditionally, the bounce never
happens, and this test fails.
"""
from __future__ import annotations

import subprocess
from pathlib import Path

from gbfleet import propose as propose_mod
from gbfleet import until
from gbfleet.until import run

from tests.test_supervisor import KEY, _factory
from tests.test_until import _clients


def _git(repo: Path, *args: str) -> str:
    return subprocess.run(
        ["git", *args], cwd=repo, capture_output=True, text=True, check=True,
    ).stdout.strip()


def _capture(monkeypatch):
    from gbfleet import observe

    events: list[tuple[str, dict]] = []
    real = observe.emit

    def capture(event, **fields):
        events.append((event, dict(fields)))
        return real(event, **fields)

    monkeypatch.setattr(observe, "emit", capture)
    return events


def test_an_empty_review_branch_releases_its_areas_in_one_cycle(
        git_repo, tmp_path, scripts, state, monkeypatch):
    """After one cycle the empty branch is bounced, the event names it and
    "no commits", and the areas it held are free."""
    _git(git_repo, "branch", "gb/empty")
    events = _capture(monkeypatch)
    review = [{
        "id": "GRPH-1377",
        "status": "review",
        "branch": "gb/empty",
        "line_id": "GRPH-L1",
        "touchpoints": ["fleet/src/gbfleet/until.py"],
        "evidence": [],
        "review_claimed_by": "",
        "claimed_by": "",
    }]
    held = {"on": True}
    seen: list[dict] = []
    bounces: list[dict] = []
    workspace = tmp_path / "ws"
    planner, supervisor = _clients(workspace, review=review, clusters=1,
                                   cluster_items=[["GRPH-1377"]])
    real = planner.call

    def call(tool, **kw):
        if tool == "collision_clusters":
            if held["on"]:
                payload = {"clusters": [{
                    "items": ["GRPH-1377"],
                    "held_by": ["review"],
                    "held_because": [{
                        "by": "GRPH-1377",
                        "reserved": "review",
                        "held": ["GRPH-1842"],
                    }],
                }], "total": 1}
            else:
                payload = {"clusters": [{"items": ["GRPH-1842"]}], "total": 1}
            seen.append(payload)
            return payload
        if tool == "bounce":
            bounces.append(dict(kw))
            held["on"] = False
            review.clear()
            return {"id": kw.get("id"), "status": "next"}
        return real(tool, **kw)

    planner.call = call
    result = run(
        git_repo, _factory(scripts, "works_then_exits"),
        planner, supervisor, api_key=KEY, server="http://gb.invalid", adapter="fake",
        state=state, workspace=workspace, poll=0, sleep=lambda _: None, empty_ticks=1,
        limits=until.Limits(max_workers=0),
    )
    assert result.reason == "idle", result.as_json()
    assert bounces and "GRPH-1377" in bounces[0]["reason"]
    assert "no commits" in bounces[0]["reason"]
    assert bounces[0].get("failure_class") == "delivery"
    assert seen, "collision_clusters was never read after the release"
    last = seen[-1]["clusters"][0]
    assert not last.get("held_by")
    assert last.get("items") == ["GRPH-1842"]
    assert not any(h.get("held") for h in last.get("held_because") or [])
    details = [str(fields.get("detail") or "") for _name, fields in events]
    assert any("GRPH-1377" in detail and "no commits" in detail for detail in details)


def test_a_branch_with_commits_keeps_the_hold(git_repo):
    _git(git_repo, "checkout", "-q", "-b", "gb/real")
    (git_repo / "f.txt").write_text("y\n", encoding="utf-8")
    _git(git_repo, "add", "f.txt")
    _git(git_repo, "commit", "-qm", "work")
    _git(git_repo, "checkout", "-q", "main")
    row = {"id": "GRPH-1", "branch": "gb/real"}
    assert until._renew_review_hold(row, git_repo, "main") is True
    assert until._empty_branch_reason(row, git_repo, "main") == ""


def _merged_branch(git_repo: Path, name: str) -> str:
    """A branch with one commit, merged into main with a merge commit, then main moves on."""
    _git(git_repo, "checkout", "-q", "-b", name)
    (git_repo / "merged.txt").write_text("work\n", encoding="utf-8")
    _git(git_repo, "add", "merged.txt")
    _git(git_repo, "commit", "-qm", "work")
    tip = _git(git_repo, "rev-parse", "HEAD")
    _git(git_repo, "checkout", "-q", "main")
    _git(git_repo, "merge", "-q", "--no-ff", "-m", "merge", name)
    (git_repo / "later.txt").write_text("later\n", encoding="utf-8")
    _git(git_repo, "add", "later.txt")
    _git(git_repo, "commit", "-qm", "later")
    return tip


class _Recorder:
    def __init__(self):
        self.calls: list[tuple] = []

    def call(self, tool, **kw):
        self.calls.append((tool, kw))
        return {"id": kw.get("id")}


def test_a_merged_branch_with_a_commit_receipt_is_not_bounced(git_repo):
    """GRPH-1408 offers a git-merged, unsigned item for review. Its branch counts 0
    beyond main, like an empty one, but a commit receipt says work existed."""
    tip = _merged_branch(git_repo, "gb/merged")
    assert int(_git(git_repo, "rev-list", "--count", "main..gb/merged")) == 0
    row = {
        "id": "GRPH-1408",
        "branch": "gb/merged",
        "evidence": [{"kind": "note", "detail": "already in main"},
                     {"kind": "attestation", "commit": tip, "branch": "gb/merged"}],
    }
    assert until._empty_branch_reason(row, git_repo, "main") == ""
    assert until._renew_review_hold(row, git_repo, "main") is True
    planner = _Recorder()
    kept = until._release_empty_branches(planner, [row], git_repo, "main", "GRPH-P1")
    assert kept == [row]
    assert planner.calls == []


def test_a_merged_branch_with_a_pr_is_not_bounced(git_repo):
    """A PR merged by hand before sign-off: no receipt yet, but the item's PR."""
    _merged_branch(git_repo, "gb/by-hand")
    row = {"id": "GRPH-2", "branch": "gb/by-hand", "evidence": [],
           "pr": "https://github.com/o/r/pull/9"}
    planner = _Recorder()
    kept = until._release_empty_branches(planner, [row], git_repo, "main", "GRPH-P1")
    assert kept == [row]
    assert planner.calls == []


def test_a_stale_receipt_from_an_earlier_attempt_does_not_hold_a_recut_branch(git_repo):
    """A bounced item's branch cut again from main keeps its old receipt in evidence.
    That commit is not in the new branch's history, so the empty branch is released."""
    _git(git_repo, "checkout", "-q", "-b", "gb/old")
    (git_repo / "old.txt").write_text("old\n", encoding="utf-8")
    _git(git_repo, "add", "old.txt")
    _git(git_repo, "commit", "-qm", "old attempt")
    old = _git(git_repo, "rev-parse", "HEAD")
    _git(git_repo, "checkout", "-q", "main")
    _git(git_repo, "branch", "-D", "gb/old")
    _git(git_repo, "branch", "gb/recut")
    row = {"id": "GRPH-3", "branch": "gb/recut",
           "evidence": [{"kind": "attestation", "commit": old, "branch": "gb/recut"}]}
    assert "no commits" in until._empty_branch_reason(row, git_repo, "main")


def test_an_unreadable_branch_is_not_treated_as_empty(git_repo):
    row = {"id": "GRPH-1", "branch": "gb/not-fetched"}
    assert until._renew_review_hold(row, git_repo, "main") is True
    assert until._empty_branch_reason(row, git_repo, "main") == ""


def test_nothing_to_commit_is_a_planner_decision_not_a_bounce(git_repo, monkeypatch):
    _git(git_repo, "branch", "gb/empty")
    events = _capture(monkeypatch)

    class _P:
        def __init__(self):
            self.calls: list[tuple] = []

        def call(self, tool, **kw):
            self.calls.append((tool, kw))
            return {"id": kw.get("id"), "status": kw.get("status") or "blocked"}

    planner = _P()
    row = {
        "id": "GRPH-1377",
        "branch": "gb/empty",
        "evidence": [{"kind": "note",
                      "detail": "Branch is identical to base, nothing to commit"}],
    }
    kept = until._release_empty_branches(planner, [row], git_repo, "HEAD", "GRPH-P1")
    assert kept == []
    tools = [tool for tool, _kw in planner.calls]
    assert "bounce" not in tools
    updated = [kw for tool, kw in planner.calls if tool == "update_item"]
    assert updated and updated[0]["status"] == "blocked"
    blocker = updated[0]["blocker"]
    assert "duplicate" in blocker and "superseded" in blocker
    assert "no commits" in blocker and "GRPH-1377" in blocker
    details = [str(fields.get("detail") or "") for _name, fields in events]
    assert any("GRPH-1377" in detail and "no commits" in detail for detail in details)


def test_no_commits_between_releases_instead_of_waiting(monkeypatch):
    """gh's 'No commits between' is the same release, not an eternal PR wait."""
    events = _capture(monkeypatch)

    def fake_propose(*_a, **_k):
        return propose_mod.Proposed(
            branch="gb/empty",
            reason="gh pr create failed: No commits between main and gb/empty",
        )

    monkeypatch.setattr(propose_mod, "propose", fake_propose)
    monkeypatch.setattr(propose_mod, "title_subject", lambda *_a, **_k: "subj")
    monkeypatch.setattr(propose_mod, "describe", lambda *_a, **_k: ("t", "b"))

    class _P:
        def __init__(self):
            self.calls: list[tuple] = []

        def call(self, tool, **kw):
            self.calls.append((tool, kw))
            return {"id": kw.get("id"), "status": "next"}

    planner = _P()
    row = {"id": "GRPH-1377", "branch": "gb/empty"}
    ready, waiting = until._pr_opened(
        [row], Path("/tmp/does-not-matter"), "main", set(), planner=planner,
        agent_id="GRPH-P1")
    assert ready == [] and waiting == []
    assert [tool for tool, _kw in planner.calls] == ["bounce"]
    assert "no commits" in planner.calls[0][1]["reason"].lower()
    assert "GRPH-1377" in planner.calls[0][1]["reason"]
    names = [name for name, _fields in events]
    assert "review_waits_on_pr" not in names
    assert "review_empty_branch" in names


def test_a_transient_pr_failure_still_waits(monkeypatch):
    events = _capture(monkeypatch)

    def fake_propose(*_a, **_k):
        return propose_mod.Proposed(branch="gb/x", reason="gh pr create failed: HTTP 502")

    monkeypatch.setattr(propose_mod, "propose", fake_propose)
    monkeypatch.setattr(propose_mod, "title_subject", lambda *_a, **_k: "subj")
    monkeypatch.setattr(propose_mod, "describe", lambda *_a, **_k: ("t", "b"))

    class _P:
        def call(self, tool, **kw):
            raise AssertionError(f"an empty-branch release must not run for {tool}")

    row = {"id": "GRPH-1", "branch": "gb/x"}
    ready, waiting = until._pr_opened(
        [row], Path("/tmp/does-not-matter"), "main", set(), planner=_P())
    assert waiting == [row] and ready == []
    assert [name for name, _fields in events] == ["review_waits_on_pr"]


def _bare_origin(git_repo: Path, tmp_path: Path) -> Path:
    bare = tmp_path / "origin.git"
    subprocess.run(["git", "init", "-q", "--bare", "-b", "main", str(bare)], check=True)
    _git(git_repo, "remote", "add", "origin", str(bare))
    _git(git_repo, "push", "-q", "origin", "HEAD:refs/heads/main")
    return bare


def _ahead_on_remote(git_repo: Path, branch: str) -> str:
    """One commit on `branch`, pushed, then the local branch put back on main.

    Returns the remote head. The local ref of the same name is main.
    """
    _git(git_repo, "checkout", "-q", "-b", branch)
    (git_repo / "work.txt").write_text("work\n", encoding="utf-8")
    _git(git_repo, "add", "work.txt")
    _git(git_repo, "commit", "-qm", "work")
    head = _git(git_repo, "rev-parse", "HEAD")
    _git(git_repo, "push", "-q", "origin", f"HEAD:refs/heads/{branch}")
    _git(git_repo, "checkout", "-q", "main")
    _git(git_repo, "branch", "-f", branch, "main")
    return head


def test_a_stale_local_branch_is_not_bounced_when_the_remote_is_ahead(
        git_repo, tmp_path):
    """GRPH-2566. This clone's branch sits on main and does not even have the
    remote commit. The remote's branch of the same name is ahead. No bounce.

    Sabotage: drop the `_remote_is_ahead` check in `_empty_branch_reason` so the
    local count is the only one. This sends a bounce.
    """
    bare = _bare_origin(git_repo, tmp_path)
    remote_head = _ahead_on_remote(git_repo, "gb/line-79")
    clone = tmp_path / "drain"
    subprocess.run(
        ["git", "clone", "-q", "--no-local", "--single-branch", "--branch", "main",
         str(bare), str(clone)],
        check=True,
    )
    _git(clone, "branch", "gb/line-79", "main")
    local = _git(clone, "rev-parse", "gb/line-79")
    assert local != remote_head
    assert int(_git(clone, "rev-list", "--count", "main..gb/line-79")) == 0
    missing = subprocess.run(
        ["git", "cat-file", "-t", remote_head], cwd=clone, capture_output=True, text=True,
    )
    assert missing.returncode != 0, "the drain clone already had the remote commit"
    row = {"id": "GRPH-2561", "branch": "gb/line-79", "evidence": []}
    planner = _Recorder()
    kept = until._release_empty_branches(planner, [row], clone, "main", "GRPH-P1")
    assert kept == [row]
    assert planner.calls == []
    assert until._empty_branch_reason(row, clone, "main") == ""
    assert _git(clone, "rev-parse", "gb/line-79") == local


def test_a_remote_head_already_in_the_base_is_still_empty(git_repo, tmp_path):
    """A different remote commit that main already contains is still nothing to review."""
    _bare_origin(git_repo, tmp_path)
    _git(git_repo, "checkout", "-q", "-b", "gb/old")
    (git_repo / "old.txt").write_text("old\n", encoding="utf-8")
    _git(git_repo, "add", "old.txt")
    _git(git_repo, "commit", "-qm", "old")
    _git(git_repo, "push", "-q", "origin", "HEAD:refs/heads/gb/old")
    _git(git_repo, "checkout", "-q", "main")
    _git(git_repo, "merge", "-q", "--no-ff", "-m", "merge", "gb/old")
    (git_repo / "later.txt").write_text("later\n", encoding="utf-8")
    _git(git_repo, "add", "later.txt")
    _git(git_repo, "commit", "-qm", "later")
    _git(git_repo, "branch", "-f", "gb/old", "main")
    assert int(_git(git_repo, "rev-list", "--count", "main..gb/old")) == 0
    row = {"id": "GRPH-4", "branch": "gb/old", "evidence": []}
    planner = _Recorder()
    kept = until._release_empty_branches(planner, [row], git_repo, "main", "GRPH-P1")
    assert kept == []
    assert planner.calls and planner.calls[0][0] == "bounce"
    assert "no commits" in planner.calls[0][1]["reason"]


def test_an_unaskable_remote_does_not_bounce_an_empty_local_branch(git_repo, tmp_path):
    """A remote that does not answer is not 'the local ref is empty'."""
    _git(git_repo, "remote", "add", "origin", str(tmp_path / "missing.git"))
    _git(git_repo, "branch", "gb/empty")
    row = {"id": "GRPH-5", "branch": "gb/empty", "evidence": []}
    planner = _Recorder()
    kept = until._release_empty_branches(planner, [row], git_repo, "main", "GRPH-P1")
    assert kept == [row]
    assert planner.calls == []
    assert until._empty_branch_reason(row, git_repo, "main") == ""


def test_a_recorded_head_that_is_not_the_local_tip_is_not_bounced(git_repo):
    """`gbfleet: head is <sha>` has no commit field. A sha that is not the local
    tip is not bounced on the local ref alone.

    Sabotage: drop the `_head_note_disagrees` check in `_empty_branch_reason`.
    This reports no commits.
    """
    _git(git_repo, "checkout", "-q", "-b", "gb/noted")
    (git_repo / "noted.txt").write_text("noted\n", encoding="utf-8")
    _git(git_repo, "add", "noted.txt")
    _git(git_repo, "commit", "-qm", "noted")
    head = _git(git_repo, "rev-parse", "HEAD")
    _git(git_repo, "checkout", "-q", "main")
    _git(git_repo, "branch", "-f", "gb/noted", "main")
    assert _git(git_repo, "rev-parse", "gb/noted") != head
    note = (f"gbfleet: build outcome: committed — the child committed its work onto "
            f"`gb/noted` `{head[:12]}`; gbfleet: head is {head}")
    row = {"id": "GRPH-2561", "branch": "gb/noted",
           "evidence": [{"kind": "note", "detail": note}]}
    planner = _Recorder()
    kept = until._release_empty_branches(planner, [row], git_repo, "main", "GRPH-P1")
    assert kept == [row]
    assert planner.calls == []
    assert until._empty_branch_reason(row, git_repo, "main") == ""


def test_a_recorded_head_that_is_the_local_tip_stays_empty(git_repo):
    """The note agreeing with the empty local tip does not hold the row."""
    _git(git_repo, "branch", "gb/empty")
    tip = _git(git_repo, "rev-parse", "gb/empty")
    note = (f"gbfleet: build outcome: nothing — `gb/empty` carries no commit beyond "
            f"its base and the tree held no work; gbfleet: head is {tip}")
    row = {"id": "GRPH-6", "branch": "gb/empty",
           "evidence": [{"kind": "note", "detail": note}]}
    assert "no commits" in until._empty_branch_reason(row, git_repo, "main")


def test_a_held_line_item_with_acceptance_is_reported_held_by():
    """Out of the pool only because GRPH-1377 holds the area: held_by, not missing."""
    class _P:
        def call(self, tool, **kw):
            if tool == "collision_clusters":
                return {"clusters": [
                    {"items": ["GRPH-1377"], "held_by": ["review"],
                     "held_because": [{
                         "by": "GRPH-1377",
                         "held": ["GRPH-1842", "GRPH-9", "GRPH-1377"],
                     }]},
                    {"items": ["GRPH-2"], "held_by": []},
                ]}
            if kw.get("status") == "next":
                return {"results": [
                    {"id": "GRPH-1842", "line_id": "L",
                     "description": "## Acceptance\n- ok\n",
                     "touchpoints": ["until.py"]},
                    {"id": "GRPH-9", "line_id": "L",
                     "description": "no clause", "touchpoints": ["until.py"]},
                    {"id": "GRPH-2", "line_id": "L",
                     "description": "## Acceptance\n- ok\n",
                     "touchpoints": ["a.py"]},
                    {"id": "GRPH-1", "line_id": "L",
                     "description": "## Acceptance\n- ok\n",
                     "touchpoints": ["a.py"]},
                ]}
            return {"results": []}

    got = {row["id"]: row for row in until._unready(_P(), "L")}
    assert got["GRPH-1842"] == {"id": "GRPH-1842", "held_by": "GRPH-1377"}
    assert "missing" not in got["GRPH-1842"]
    assert got["GRPH-9"] == {"id": "GRPH-9", "missing": ["acceptance"]}
    assert "GRPH-2" not in got
    assert "GRPH-1" not in got
    assert "GRPH-1377" not in got


#: The GraphQL reply GRPH-2817 was bounced on (GRPH-2819): GitHub could not resolve
#: the head, and "No commits between" rides along with it.
_UNRESOLVED_HEAD = (
    "gh pr create failed: pull request create failed: GraphQL: Head sha can't be blank, "
    "Base sha can't be blank, No commits between main and "
    "gb/line-56d5b834de2faf0750f0df496cc867e8-7, Head ref must be a branch (createPullRequest)"
)


def test_an_unresolved_head_waits_instead_of_releasing(monkeypatch):
    """GRPH-2819. Sabotage: make `_no_commits_between` return the substring match
    alone. The release runs, `_P.call` raises, and this test fails."""
    events = _capture(monkeypatch)

    def fake_propose(*_a, **_k):
        return propose_mod.Proposed(
            branch="gb/line-56d5b834de2faf0750f0df496cc867e8-7", reason=_UNRESOLVED_HEAD)

    monkeypatch.setattr(propose_mod, "propose", fake_propose)
    monkeypatch.setattr(propose_mod, "title_subject", lambda *_a, **_k: "subj")
    monkeypatch.setattr(propose_mod, "describe", lambda *_a, **_k: ("t", "b"))

    class _P:
        def call(self, tool, **kw):
            raise AssertionError(f"an unresolved head must not release: {tool}")

    row = {"id": "GRPH-2817", "branch": "gb/line-56d5b834de2faf0750f0df496cc867e8-7"}
    ready, waiting = until._pr_opened(
        [row], Path("/tmp/does-not-matter"), "main", set(), planner=_P(),
        agent_id="GRPH-P1")
    assert waiting == [row] and ready == []
    names = [name for name, _fields in events]
    assert names == ["review_waits_on_pr"]
    assert "review_empty_branch" not in names


def test_no_commits_between_reads_unresolved_head_phrases_as_not_empty():
    from gbfleet import until_merge

    assert until_merge._no_commits_between("No commits between main and gb/x")
    assert not until_merge._no_commits_between(_UNRESOLVED_HEAD)
    assert not until_merge._no_commits_between(
        "No commits between main and gb/x, Head ref must be a branch")
    assert not until_merge._no_commits_between(
        "Head sha can't be blank, No commits between main and gb/x")
