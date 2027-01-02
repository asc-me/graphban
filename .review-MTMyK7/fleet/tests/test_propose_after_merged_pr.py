"""GRPH-2834: rework pushed to a branch whose PR already merged gets a new PR.

GRPH-2805's PR #3694 merged a minute before a planner bounce. The builder reworked on the
same branch, two reviewers passed it, and `sign_off` was refused for want of `suite_green`
at the new head. CI never ran: the only PR for the branch was the merged #3694, and the
drain logged the item as "already proposed" because `gh pr view <branch>` answers with a
branch's merged PR when none is open.

Sabotage, each against this file:

(a) `_existing` ignores the row's state (the pre-GRPH-2834 read): the merged #3694 is
    "already proposed" and `pr create` is never called.
(b) the "already proposed" branch after `_existing_any` drops its `state == "OPEN"`
    test and accepts any url: the same.
(c) `_opened` drops `merged_before`: no note names #3694 on the item.
"""
from __future__ import annotations

import json
import subprocess
from pathlib import Path

from gbfleet import propose as propose_mod
from gbfleet import supervisor

_REAL_RUN = subprocess.run
BRANCH = "gb/line-56d5b834de2faf0750f0df496cc867e8-14"
MERGED_URL = "https://github.com/o/r/pull/3694"
NEW_URL = "https://github.com/o/r/pull/3710"
OPEN_URL = "https://github.com/o/r/pull/3700"


def _git(cwd: Path, *args: str) -> str:
    return _REAL_RUN(
        ["git", "-C", str(cwd), *args], capture_output=True, text=True, check=True,
    ).stdout.strip()


def _reworked_branch(tmp_path: Path) -> tuple[Path, str, str]:
    """The branch: the commit #3694 merged, then the rework after the bounce."""
    repo = tmp_path / "repo"
    repo.mkdir()
    _git(repo, "init", "-q", "-b", "main")
    _git(repo, "config", "user.email", "t@example.com")
    _git(repo, "config", "user.name", "t")
    _git(repo, "commit", "-q", "--allow-empty", "-m", "base")
    _git(repo, "checkout", "-q", "-b", BRANCH)
    _git(repo, "commit", "-q", "--allow-empty", "-m", "GRPH-2805: the work #3694 merged")
    merged = _git(repo, "rev-parse", "HEAD")
    _git(repo, "commit", "-q", "--allow-empty", "-m", "GRPH-2805: rework after the bounce")
    return repo, merged, _git(repo, "rev-parse", "HEAD")


class _Gh:
    """`gh` as GitHub answers it: `pr view <branch>` falls back to the merged PR."""

    def __init__(self, rows: list[dict]):
        self.rows = rows
        self.calls: list[list[str]] = []

    def __call__(self, argv, cwd=None, capture_output=True, text=True, timeout=None, **kw):
        if argv and argv[0] == "git":
            return _REAL_RUN(
                argv, cwd=cwd, capture_output=capture_output, text=text, timeout=timeout, **kw)
        self.calls.append(list(argv))
        verb = " ".join(argv[1:3])
        if verb == "pr view":
            fields = argv[argv.index("--json") + 1].split(",")
            opened = [r for r in self.rows if r["state"] == "OPEN"]
            row = (opened or self.rows or [None])[0]
            if row is None:
                return subprocess.CompletedProcess(argv, 1, "", "no pull requests found")
            return subprocess.CompletedProcess(
                argv, 0, json.dumps({f: row.get(f) for f in fields}), "")
        if verb == "pr list":
            if "--head" in argv:
                return subprocess.CompletedProcess(argv, 0, json.dumps(self.rows), "")
            state = argv[argv.index("--state") + 1].upper()
            return subprocess.CompletedProcess(
                argv, 0, json.dumps([r for r in self.rows if r["state"] == state]), "")
        if verb == "api --include" and "pulls" in " ".join(argv):
            merged = [r for r in self.rows if r["state"] == "MERGED"]
            return subprocess.CompletedProcess(argv, 0, json.dumps(merged), "")
        if verb == "pr create":
            return subprocess.CompletedProcess(argv, 0, NEW_URL + "\n", "")
        if verb == "pr close":
            return subprocess.CompletedProcess(argv, 0, "", "")
        raise AssertionError(f"unexpected gh call: {argv}")

    def created(self) -> bool:
        return any(c[1:3] == ["pr", "create"] for c in self.calls)


def _merged_row(merged: str) -> dict:
    return {"url": MERGED_URL, "state": "MERGED", "number": 3694, "headRefOid": merged,
            "headRefName": BRANCH}


def _stub(monkeypatch, rows: list[dict]) -> _Gh:
    fake = _Gh(rows)
    monkeypatch.setattr(propose_mod, "find", lambda: "/usr/bin/gh")
    monkeypatch.setattr(propose_mod.subprocess, "run", fake)
    return fake


def test_a_reworked_head_past_a_merged_pr_gets_a_new_pr(tmp_path: Path, monkeypatch):
    """A merged PR, a new commit, the item in review: one pass opens a PR at the new head.
    Sabotage (a) and (b)."""
    repo, merged, head = _reworked_branch(tmp_path)
    fake = _stub(monkeypatch, [_merged_row(merged)])

    got = propose_mod.propose(repo, BRANCH, "main", title="GRPH-2805", body="b",
                              head=head, items=["GRPH-2805"])

    assert got.ok and got.url == NEW_URL, got.reason
    assert fake.created()
    assert "already proposed" not in (got.reason or "")
    assert got.merged_before == f"#3694 ({MERGED_URL})"


def test_already_proposed_is_not_said_when_the_only_pr_merged(tmp_path: Path, monkeypatch):
    """`existing` is "" for a merged-only branch; "already proposed" is never the answer."""
    repo, merged, head = _reworked_branch(tmp_path)
    _stub(monkeypatch, [_merged_row(merged)])

    assert propose_mod.existing(repo, BRANCH) == ""
    got = propose_mod.propose(repo, BRANCH, "main", title="t", body="b", head=head)
    assert got.reason != "already proposed"


def test_an_open_pr_is_still_already_proposed(tmp_path: Path, monkeypatch):
    """The other side: an OPEN PR follows the ref, and no sibling is opened."""
    repo, merged, head = _reworked_branch(tmp_path)
    fake = _stub(monkeypatch, [
        {"url": OPEN_URL, "state": "OPEN", "number": 3700, "headRefOid": head,
         "headRefName": BRANCH},
        _merged_row(merged),
    ])

    got = propose_mod.propose(repo, BRANCH, "main", title="t", body="b", head=head)

    assert got.skipped and got.url == OPEN_URL and got.reason == "already proposed"
    assert not fake.created()
    assert got.merged_before == ""


class _Client:
    allowed = frozenset({"get_item_details"})

    def __init__(self):
        self.posted: list[dict] = []

    def call(self, tool, **kw):
        return {"id": kw.get("id"), "status": "review"}

    def post_observation(self, **payload):
        self.posted.append(payload)
        return {"ok": True}


def test_the_item_says_its_new_pr_follows_the_merged_one(tmp_path: Path, monkeypatch):
    """The bounce landed after #3694 merged; the item names #3694 and the new PR.
    Sabotage (c)."""
    repo, merged, _head = _reworked_branch(tmp_path)
    _stub(monkeypatch, [_merged_row(merged)])
    client = _Client()
    wave = supervisor.Wave()

    supervisor._open_pr(wave, repo, BRANCH, ["GRPH-2805"], "main", "GRPH-2805: rework",
                        client=client)

    assert wave.proposed[BRANCH].url == NEW_URL
    assert any(p["kind"] == "pr_opened" and p["url"] == NEW_URL for p in client.posted)
    notes = [p for p in client.posted if p["kind"] == "merged_trunk"]
    assert len(notes) == 1, client.posted
    note = notes[0]
    assert note["item_id"] == "GRPH-2805" and note["branch"] == BRANCH
    assert "#3694" in note["reason"] and NEW_URL in note["reason"]
    assert "commit" not in note
    assert not wave.failures


def test_no_merged_before_note_for_a_first_pr(tmp_path: Path, monkeypatch):
    """A branch with no PR at all opens one and says nothing about a merge."""
    repo, _merged, _head = _reworked_branch(tmp_path)
    _stub(monkeypatch, [])
    client = _Client()
    wave = supervisor.Wave()

    supervisor._open_pr(wave, repo, BRANCH, ["GRPH-2805"], "main", "s", client=client)

    assert wave.proposed[BRANCH].url == NEW_URL
    assert not [p for p in client.posted if p["kind"] == "merged_trunk"]
