"""A signed-off item's newer PR is the one that merges (GRPH-2593).

GBC-608, drain gbc-p31, gbfleet 0.18.74. After a conflict rework the reviewer signed
off head e00965b on draft #643 (green, CLEAN). The ledger moved the item to done, and
later merge passes kept asking the older conflicted #640 — the PR stored on `item.pr` —
because that PR's copy of the item's files still matched the signed-off commit. #643
stayed a draft. Dependants were then released against a main that did not have the work.

The merge pass has to merge the open PR whose head is the signed-off commit, mark that
draft ready, and close the older PR as superseded. A PR at any other head is not merged
in its place.

Sabotage: in `_merge`, take the paths-unchanged branch before the sibling lookup and do
not ask the forge for the item's other open PRs. Both merge tests fail: #640 is the PR
that is retried, and #643 is never merged.
"""
from __future__ import annotations

import json
import subprocess

from gbfleet import propose as propose_mod
from gbfleet.supervisor import Merger, Wave
from gbfleet.worktree import paths_unchanged

from tests.test_merge_after_sign_off import _Ledger, _only_gh
from tests.test_propose import _att

OLD_URL = "https://github.com/o/r/pull/640"
NEW_URL = "https://github.com/o/r/pull/643"
MERGE_COMMIT = "c" * 40
ITEM = "GBC-608"


def _shas(repo) -> tuple[str, str]:
    """`(conflicted head, signed-off commit)`. `item.py` is byte-identical at both,
    which is the reading that used to retry #640."""
    (repo / "item.py").write_text("feature\n", encoding="utf-8")
    subprocess.run(["git", "add", "item.py"], cwd=repo, check=True)
    subprocess.run(["git", "commit", "-qm", "feature"], cwd=repo, check=True)
    conflicted = subprocess.run(
        ["git", "rev-parse", "HEAD"], cwd=repo, capture_output=True, text=True, check=True,
    ).stdout.strip()
    (repo / "other.py").write_text("outside the item\n", encoding="utf-8")
    subprocess.run(["git", "add", "other.py"], cwd=repo, check=True)
    subprocess.run(["git", "commit", "-qm", "signed-off commit, item.py untouched"],
                   cwd=repo, check=True)
    signed = subprocess.run(
        ["git", "rev-parse", "HEAD"], cwd=repo, capture_output=True, text=True, check=True,
    ).stdout.strip()
    assert conflicted != signed
    assert paths_unchanged(repo, signed, conflicted, ["item.py"])
    return conflicted, signed


class _Pulls:
    """#640 open and conflicted at the old head; #643 a draft at the signed-off commit."""

    def __init__(self, conflicted: str, signed: str):
        self.calls: list[list[str]] = []
        self.by_key: dict[str, dict] = {}
        self._add(640, OLD_URL, conflicted, draft=False, mergeable="CONFLICTING",
                  status="DIRTY", branch="gb/old", title="GBC-608: first attempt")
        self._add(643, NEW_URL, signed, draft=True, mergeable="MERGEABLE",
                  status="CLEAN", branch="gb/rework", title="GBC-608: rework")

    def _add(self, number: int, url: str, head: str, *, draft: bool, mergeable: str,
             status: str, branch: str, title: str) -> None:
        pr = {
            "number": number, "url": url, "state": "OPEN", "isDraft": draft,
            "mergeable": mergeable, "mergeStateStatus": status, "headRefOid": head,
            "headRefName": branch, "baseRefName": "main", "isCrossRepository": False,
            "title": title, "body": f"Items: {ITEM}\n", "mergeCommit": None,
        }
        self.by_key[url] = pr
        self.by_key[str(number)] = pr

    def __call__(self, argv, **kw):
        self.calls.append(list(argv))
        verb = " ".join(argv[1:3])
        if argv[1:2] == ["api"] and "pulls?state=open" in " ".join(argv):
            verb = "pr list"  # GRPH-2828: the open listing is a REST GET.
        if verb == "pr list":
            seen: list[int] = []
            rows = []
            for pr in self.by_key.values():
                if id(pr) in seen or pr["state"] != "OPEN":
                    continue
                seen.append(id(pr))
                rows.append(pr)
            return subprocess.CompletedProcess(argv, 0, json.dumps(rows), "")
        pr = self.by_key.get(argv[3] if len(argv) > 3 else "")
        if verb == "pr view":
            if pr is None:
                return subprocess.CompletedProcess(
                    argv, 1, "", f"no pull requests found for {argv[3]}")
            return subprocess.CompletedProcess(argv, 0, json.dumps(pr), "")
        if pr is None:
            raise AssertionError(f"unexpected gh: {argv}")
        if verb == "pr diff":
            return subprocess.CompletedProcess(argv, 0, "item.py\n", "")
        if verb == "pr ready":
            pr["isDraft"] = False
            return subprocess.CompletedProcess(argv, 0, "", "")
        if verb == "pr merge":
            pr["state"] = "MERGED"
            pr["isDraft"] = False
            pr["mergeCommit"] = {"oid": MERGE_COMMIT}
            return subprocess.CompletedProcess(argv, 0, "", "")
        if verb == "pr close":
            pr["state"] = "CLOSED"
            return subprocess.CompletedProcess(argv, 0, "", "")
        raise AssertionError(f"unexpected gh: {argv}")


def _item(signed: str, pr, urls: list[tuple[str, str]]) -> dict:
    evidence = [{"kind": "url", "url": url,
                 "detail": f"draft PR opened by gbfleet for {branch}"}
                for url, branch in urls]
    evidence += [_att("fleet.sign_off", signed, ("independent_review", True)),
                 _att("github-actions", signed, ("suite_green", True))]
    return {"id": ITEM, "status": "done", "branch": "gb/rework", "pr": pr,
            "touchpoints": ["item.py"], "evidence": evidence}


def _tick(monkeypatch, repo, item, pulls):
    monkeypatch.setattr(propose_mod, "find", lambda: "/usr/bin/gh")
    monkeypatch.setattr(propose_mod.subprocess, "run", _only_gh(pulls))
    ledger = _Ledger({ITEM: item})
    merger = Merger(repo, ledger, enabled=True, agent_id="GRPH-PLANNER")
    wave = Wave()
    landed = merger.tick(wave)
    return landed, wave.merged[ITEM], ledger


def _assert_the_draft_merged(pulls, signed: str, got) -> None:
    assert got.ok and got.commit == MERGE_COMMIT, got.reason
    assert got.url == NEW_URL and got.selector == NEW_URL
    merges = [c for c in pulls.calls if c[1:3] == ["pr", "merge"]]
    assert merges == [c for c in merges if c[3] == NEW_URL] and len(merges) == 1
    assert merges[0][merges[0].index("--match-head-commit") + 1] == signed
    readies = [c for c in pulls.calls if c[1:3] == ["pr", "ready"]]
    assert len(readies) == 1 and readies[0][3] == NEW_URL
    closes = [c for c in pulls.calls if c[1:3] == ["pr", "close"] and c[3] == OLD_URL]
    assert len(closes) == 1
    assert closes[0][closes[0].index("--comment") + 1] == "Superseded by #643"
    assert pulls.by_key[OLD_URL]["state"] == "CLOSED"
    assert pulls.by_key[NEW_URL]["state"] == "MERGED"


def test_a_recorded_pr_object_is_the_selector_ahead_of_a_later_receipt():
    """The server stores `item.pr` as `{url: ...}`. Ignoring that object used to drop
    the recorded PR and read a different receipt as if the field were empty."""
    item = _item("a" * 40, {"url": OLD_URL}, [(NEW_URL, "gb/rework")])

    assert propose_mod.pr_selector(item) == OLD_URL
    assert propose_mod.pr_receipts(item) == [OLD_URL, NEW_URL]


def test_the_merge_pass_merges_the_draft_at_the_signed_off_commit(monkeypatch, git_repo):
    """`item.pr` is the older conflicted PR. A newer draft is at the signed-off commit,
    green, and still a draft. The item's own file is identical at the two commits, so
    paths-unchanged used to retry #640.

    Sabotage: select by the recorded `item.pr` only — paths-unchanged before any sibling
    lookup, and no `gh pr list`. This fails: #643 is not merged."""
    conflicted, signed = _shas(git_repo)
    pulls = _Pulls(conflicted, signed)
    item = _item(signed, OLD_URL, [(OLD_URL, "gb/old"), (NEW_URL, "gb/rework")])
    assert propose_mod.pr_selector(item) == OLD_URL
    assert propose_mod.pr_receipts(item) == [OLD_URL, NEW_URL]

    landed, got, ledger = _tick(monkeypatch, git_repo, item, pulls)

    assert landed is True
    _assert_the_draft_merged(pulls, signed, got)
    assert ledger.wrote("bounce") == []


def test_a_draft_the_ledger_never_recorded_is_still_the_one_merged(monkeypatch, git_repo):
    """The newer PR is not in `item.pr` and not in any receipt. It is an open draft
    whose body says `Items: GBC-608` and whose head is the signed-off commit. The merge
    pass has to ask the forge, because the receipts still name only #640.

    Sabotage: do not call `open_prs_for_item` when the selected PR's files match. This
    retries #640 and never merges #643."""
    conflicted, signed = _shas(git_repo)
    pulls = _Pulls(conflicted, signed)
    item = _item(signed, OLD_URL, [])
    assert propose_mod.pr_receipts(item) == [OLD_URL]

    landed, got, ledger = _tick(monkeypatch, git_repo, item, pulls)

    assert landed is True
    _assert_the_draft_merged(pulls, signed, got)
    assert ledger.wrote("bounce") == []
    listed = [c for c in pulls.calls if "pulls?state=open" in " ".join(c)]
    merged_at = next(i for i, c in enumerate(pulls.calls) if c[1:3] == ["pr", "merge"])
    assert listed and pulls.calls.index(listed[0]) < merged_at
