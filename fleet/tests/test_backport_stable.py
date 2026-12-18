"""The merger cherry-picks a merged fix onto stable (GRPH-2622).

The caller this guards is `Merger._attempt` / `_discover_candidates`: an item
whose main merge is already recorded must still open the stable PR. Deleting
that exemption leaves the tick with nothing proposed.
"""
from __future__ import annotations

import json
import subprocess
from pathlib import Path

import pytest

from gbfleet import propose as propose_mod
from gbfleet.supervisor import Merger, Wave

from tests.test_merge_after_sign_off import _Ledger, _only_gh
from tests.test_propose import MERGE_OID, REVIEWED, _Forge, _att


def _git(repo: Path, *args: str) -> str:
    return subprocess.run(
        ["git", *args], cwd=repo, capture_output=True, text=True, check=True,
    ).stdout.strip()


def _clean(repo: Path) -> str:
    """`stable` at the root commit, and one new commit on main."""
    _git(repo, "branch", "stable")
    (repo / "README.md").write_text("x\ny\n", encoding="utf-8")
    _git(repo, "add", "README.md")
    _git(repo, "commit", "-qm", "fix")
    return _git(repo, "rev-parse", "HEAD")


def _conflict(repo: Path) -> str:
    """The same line changed on stable and on main."""
    _git(repo, "branch", "stable")
    _git(repo, "checkout", "-q", "stable")
    (repo / "README.md").write_text("stable\n", encoding="utf-8")
    _git(repo, "add", "README.md")
    _git(repo, "commit", "-qm", "on stable")
    _git(repo, "checkout", "-q", "main")
    (repo / "README.md").write_text("main\n", encoding="utf-8")
    _git(repo, "add", "README.md")
    _git(repo, "commit", "-qm", "on main")
    return _git(repo, "rev-parse", "HEAD")


class _Remember(_Ledger):
    """The merge-test ledger, plus the backport column and a status reopen."""

    def call(self, tool, **kw):
        if tool == "update_item":
            row = self.items[kw["id"]]
            row.setdefault("evidence", []).extend(
                self._keep(kw.get("evidence")))
            if kw.get("backport") is not None:
                row["backport"] = kw["backport"]
            if kw.get("status"):
                row["status"] = kw["status"]
            self.calls.append((tool, kw))
            return {"id": kw["id"]}
        return super().call(tool, **kw)

    @staticmethod
    def _keep(rows):
        out = []
        for entry in rows or []:
            kept = {
                "kind": entry.get("kind") or "note",
                "detail": entry.get("detail") or "",
                "url": entry.get("url") or "",
            }
            if kept["kind"] in ("url", "attestation") and entry.get("commit"):
                kept["commit"] = entry["commit"]
            if kept["kind"] == "attestation":
                kept["adapter"] = entry.get("adapter")
                kept["predicates"] = entry.get("predicates")
            out.append(kept)
        return out


class _StableGh:
    """`gh` that opens one stable PR and squash-merges it when asked."""

    def __init__(self):
        self.calls: list[list[str]] = []
        self.by_branch: dict[str, dict] = {}
        self.merge_oid = "c" * 40

    def __call__(self, argv, **kw):
        self.calls.append(list(argv))
        args = list(argv[1:])
        if args[:2] == ["pr", "view"]:
            pr = self._match(args[2])
            if pr is None:
                return subprocess.CompletedProcess(
                    argv, 1, "", "no pull requests found for branch")
            return subprocess.CompletedProcess(argv, 0, json.dumps(pr), "")
        if args[:2] == ["pr", "list"]:
            return subprocess.CompletedProcess(argv, 0, "[]", "")
        if args[:2] == ["pr", "create"]:
            head = args[args.index("--head") + 1]
            base = args[args.index("--base") + 1]
            url = "https://github.com/o/r/pull/9"
            self.by_branch[head] = {
                "number": 9, "url": url, "state": "OPEN", "isDraft": True,
                "headRefName": head, "headRefOid": "", "baseRefName": base,
                "title": args[args.index("--title") + 1],
                "body": args[args.index("--body") + 1],
                "mergeCommit": None,
            }
            return subprocess.CompletedProcess(argv, 0, url + "\n", "")
        if args[:2] == ["pr", "ready"]:
            return subprocess.CompletedProcess(argv, 0, "", "")
        if args[:2] == ["pr", "merge"]:
            pr = self._match(args[2]) or next(iter(self.by_branch.values()), None)
            if pr is None:
                return subprocess.CompletedProcess(argv, 1, "", "no pr")
            pr["state"] = "MERGED"
            pr["isDraft"] = False
            pr["mergeCommit"] = {"oid": self.merge_oid}
            return subprocess.CompletedProcess(argv, 0, "", "")
        return subprocess.CompletedProcess(argv, 0, "[]", "")

    def _match(self, selector: str):
        for pr in self.by_branch.values():
            if selector in (pr["url"], pr["headRefName"], f"#{pr['number']}"):
                return pr
        return None

    def verbs(self) -> list[str]:
        return [" ".join(call[1:3]) for call in self.calls]


def _marked(sha: str) -> dict:
    return {
        "id": "GRPH-9",
        "status": "done",
        "tags": ["backport: stable"],
        "branch": "gb/w-1",
        "pr": {"url": "https://github.com/o/r/pull/3", "number": 3, "state": "MERGED"},
        "backport": {
            "target": "stable", "state": "marked", "pr": "",
            "main_commit": sha, "stable_commit": "", "branch": "",
            "needs_signoff": False,
        },
        "evidence": [
            _att("fleet.sign_off", "a" * 40, ("independent_review", True)),
            _att("github-actions", sha, ("suite_green", True)),
            {
                "kind": "url",
                "detail": f"merged by gbfleet: squash of #3 landed as {sha[:12]}",
                "url": "https://github.com/o/r/pull/3",
                "commit": sha,
            },
        ],
    }


@pytest.fixture()
def forge(monkeypatch):
    def _wire(fake):
        monkeypatch.setattr(propose_mod, "find", lambda: "/usr/bin/gh")
        monkeypatch.setattr(propose_mod.subprocess, "run", _only_gh(fake))
        return fake
    return _wire


def _tick(repo: Path, item: dict, gh):
    ledger = _Remember({item["id"]: item})
    merger = Merger(repo, ledger, enabled=True)
    merger.tick(Wave())
    return ledger, merger


def test_a_recorded_main_merge_still_opens_and_then_lands_the_stable_pr(git_repo, forge):
    """The caller hole: the merge receipt is already on the item, so the old
    early-return never asked GitHub again. The stable PR must still open, and
    once CI is green on a matching diff it merges with no second sign-off."""
    sha = _clean(git_repo)
    gh = forge(_StableGh())
    ledger, merger = _tick(git_repo, _marked(sha), gh)

    assert "pr create" in gh.verbs()
    created = next(call for call in gh.calls if call[1:3] == ["pr", "create"])
    assert created[created.index("--base") + 1] == "stable"
    assert "pr merge" not in gh.verbs()
    row = ledger.items["GRPH-9"]
    assert row["status"] == "done"
    assert row["backport"]["state"] == "pending"
    assert row["backport"]["pr"].endswith("/pull/9")

    pick = _git(git_repo, "rev-parse", "backport/GRPH-9")
    gh.by_branch["backport/GRPH-9"]["headRefOid"] = pick
    row["evidence"].append(_att("github-actions", pick, ("suite_green", True)))
    merger.asked_at.clear()
    merger.tick(Wave())

    assert "pr merge" in gh.verbs()
    assert row["status"] == "done"
    assert row["backport"]["state"] == "on_stable"
    assert row["backport"]["stable_commit"] == gh.merge_oid
    assert row["backport"]["needs_signoff"] is False
    landed = [e for e in row["evidence"] if str(e.get("detail") or "").startswith(
        "backport merged to stable by gbfleet as")]
    assert landed and landed[0]["commit"] == gh.merge_oid
    assert not any(
        str(e.get("detail") or "").startswith("merged by gbfleet:")
        and e.get("commit") == gh.merge_oid
        for e in row["evidence"]
    )
    assert ledger.wrote("bounce") == []


def test_a_conflict_reopens_the_same_item_and_does_not_merge(git_repo, forge):
    sha = _conflict(git_repo)
    gh = forge(_StableGh())
    ledger, _merger = _tick(git_repo, _marked(sha), gh)

    row = ledger.items["GRPH-9"]
    assert row["status"] == "next"
    assert row["backport"]["state"] == "conflict"
    assert row["backport"]["needs_signoff"] is True
    assert "pr create" not in gh.verbs()
    assert "pr merge" not in gh.verbs()
    assert ledger.wrote("bounce") == []


def test_a_diff_that_does_not_match_is_not_auto_merged(git_repo, forge, monkeypatch):
    """Patch-id is the gate on the clean path. Forcing it false must not merge."""
    sha = _clean(git_repo)
    gh = forge(_StableGh())
    monkeypatch.setattr(propose_mod, "patch_ids_match", lambda *_a, **_k: False)
    ledger, _merger = _tick(git_repo, _marked(sha), gh)

    row = ledger.items["GRPH-9"]
    assert row["status"] == "next"
    assert row["backport"]["state"] == "conflict"
    assert row["backport"]["needs_signoff"] is True
    assert "pr merge" not in gh.verbs()


def test_a_main_merge_of_a_marked_item_starts_the_backport(forge, monkeypatch):
    """The other caller: the tick that lands main also starts the cherry-pick.
    The receipt is not on the dict yet, so the commit is passed in."""
    seen = {}

    def _fake(self, wave, item, main_commit=""):
        seen["commit"] = main_commit
        seen["tags"] = list(item.get("tags") or [])

    monkeypatch.setattr(Merger, "_advance_backport", _fake)
    gh = forge(_Forge(draft=True))
    item = {
        "id": "SA-417", "status": "done", "branch": "gb/w-1", "pr": None,
        "tags": ["backport: stable"],
        "evidence": [
            _att("github-actions", REVIEWED, ("suite_green", True)),
            _att("fleet.sign_off", REVIEWED, ("independent_review", True)),
        ],
    }
    ledger = _Remember({"SA-417": item})
    merger = Merger(Path("/tmp/does-not-matter"), ledger, enabled=True)
    assert merger.tick(Wave()) is True
    assert seen["commit"] == MERGE_OID
    assert "backport: stable" in seen["tags"]
    assert gh.calls  # the main PR was asked; the fake above is what landed it


def test_missing_stable_is_a_hold_and_not_on_stable(git_repo):
    sha = _git(git_repo, "rev-parse", "HEAD")
    got = propose_mod.advance_backport(git_repo, _marked(sha), green=set())
    assert got is not None
    assert got.write is False
    assert got.state != "on_stable"
    assert "stable is not in this clone" in got.reason


def test_an_unreadable_diff_is_not_treated_as_a_conflict(git_repo, monkeypatch):
    sha = _clean(git_repo)
    monkeypatch.setattr(propose_mod, "patch_ids_match", lambda *_a, **_k: None)
    monkeypatch.setattr(propose_mod, "find", lambda: "/usr/bin/gh")
    got = propose_mod.advance_backport(git_repo, _marked(sha), green=set())
    assert got is not None
    assert got.write is False
    assert got.reopen is False
    assert got.state != "on_stable"


def test_a_change_already_on_stable_is_on_stable(git_repo):
    sha = _clean(git_repo)
    _git(git_repo, "checkout", "-q", "stable")
    _git(git_repo, "cherry-pick", sha)
    _git(git_repo, "checkout", "-q", "main")
    got = propose_mod.advance_backport(git_repo, _marked(sha), green=set())
    assert got is not None
    assert got.state == "on_stable"
    assert got.reopen is False
