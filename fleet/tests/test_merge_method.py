"""`gitops.merge_method` picks the `gh pr merge` flag (GRPH-1428).

Sabotage: hard-code `--squash` in `_merge` -> `test_merge_method_merge_*` fails.
Sabotage (GRPH-3564): ignore `update=True` in `merge` -> the update tests pass `--squash`
and the merged update has one parent, not two.
"""
from __future__ import annotations

import json
import subprocess

from gbfleet import propose as propose_mod
from gbfleet.supervisor import Merger, Wave

from tests.test_propose import REVIEWED, REPO, _Forge, gh  # noqa: F401
from tests.test_until_rebase_merge import _Behind
from tests.test_merge_after_sign_off import _Ledger, _done_item


def _run(forge, gh_wire, **kw):
    gh_wire(forge)
    return propose_mod.merge(REPO, "SA-1", "gb/w-1", reviewed=REVIEWED, green={REVIEWED}, **kw)


def _merge_argv(forge):
    return next(a for a in forge.calls if " ".join(a[1:3]) == "pr merge")


def test_unset_merge_method_squashes_as_before(gh):
    forge = _Forge(draft=False)
    got = _run(forge, gh)
    assert got.ok
    assert "--squash" in _merge_argv(forge)


def test_merge_method_merge_passes_merge_flag(gh):
    forge = _Forge(draft=False)
    got = _run(forge, gh, method="merge")
    assert got.ok
    argv = _merge_argv(forge)
    assert "--merge" in argv and "--squash" not in argv


def test_merge_method_rebase_passes_rebase_flag(gh):
    forge = _Forge(draft=False)
    _run(forge, gh, method="rebase")
    argv = _merge_argv(forge)
    assert "--rebase" in argv and "--squash" not in argv


def test_merge_method_merge_updates_a_behind_branch_without_rebase(gh):
    forge = _Behind()
    got = _run(forge, gh, method="merge")
    assert got.pending
    assert "--rebase" not in forge.calls[-1]


def test_squash_updates_a_behind_branch_with_rebase(gh):
    forge = _Behind()
    _run(forge, gh, method="squash")
    assert "--rebase" in forge.calls[-1]


def _ctx(value):
    return {"gitops": {"merge_method": {"value": value, "source": "project"}}}


def test_context_reader_defaults_to_squash():
    assert propose_mod.merge_method(None) == "squash"
    assert propose_mod.merge_method({}) == "squash"
    assert propose_mod.merge_method(_ctx(None)) == "squash"
    assert propose_mod.merge_method(_ctx("bogus")) == "squash"
    assert propose_mod.merge_method(_ctx("merge")) == "merge"
    assert propose_mod.merge_method(_ctx("rebase")) == "rebase"


def _tick(gh_wire, forge, **ledger_kw):
    gh_wire(forge)
    ledger = _Ledger({"SA-1": _done_item("SA-1")}, **ledger_kw)
    Merger(REPO, ledger, enabled=True).tick(Wave())
    return ledger


def test_the_merger_reads_the_method_from_get_context(gh):
    """THE CALL: the supervisor asks `get_context` and passes what it names to `gh`."""
    forge = _Forge(draft=False)
    ledger = _tick(gh, forge, merge_method="merge")
    assert "get_context" in [t for t, _ in ledger.calls]
    argv = _merge_argv(forge)
    assert "--merge" in argv and "--squash" not in argv


def test_the_merger_squashes_when_the_method_is_unset(gh):
    forge = _Forge(draft=False)
    _tick(gh, forge)
    assert "--squash" in _merge_argv(forge)


# ---- contribution updates always merge with a merge commit (GRPH-3564) ---------------------

def test_an_update_ignores_the_projects_merge_method():
    """Whatever `gitops.merge_method` says, an update is a merge commit."""
    for value in (None, "squash", "merge", "rebase", "bogus"):
        assert propose_mod.merge_method(_ctx(value), update=True) == "merge"
    assert propose_mod.merge_method(None, update=True) == "merge"


def test_an_update_merges_with_a_merge_commit_when_the_project_squashes(gh):
    """THE CALL: even with the project's squash method, `gh pr merge` is asked for --merge."""
    forge = _Forge(draft=False)
    method = propose_mod.merge_method(_ctx("squash"), update=True)
    got = _run(forge, gh, method=method, update=True)
    assert got.ok
    argv = _merge_argv(forge)
    assert "--merge" in argv
    assert "--squash" not in argv and "--rebase" not in argv


def test_an_update_ignores_a_rebase_method_passed_by_the_caller(gh):
    forge = _Forge(draft=False)
    got = _run(forge, gh, method="rebase", update=True)
    assert got.ok
    argv = _merge_argv(forge)
    assert "--merge" in argv and "--rebase" not in argv and "--squash" not in argv


def test_an_update_behind_its_base_is_updated_without_rebase(gh):
    forge = _Behind()
    got = _run(forge, gh, method="squash", update=True)
    assert got.pending
    assert "--rebase" not in forge.calls[-1]


class _GitForge:
    """A `gh` whose `pr merge` really merges the PR head with git, so parent count is real."""

    def __init__(self, repo, head, real_run):
        self.repo, self.head, self.real_run = repo, head, real_run
        self.state, self.merge_commit = "OPEN", ""
        self.calls = []
        self._cfg = ["-c", "user.email=t@example.com", "-c", "user.name=t"]

    def git(self, *args):
        done = self.real_run(["git", *args], cwd=self.repo, capture_output=True, text=True)
        assert done.returncode == 0, done.stderr
        return done.stdout.strip()

    def __call__(self, argv, **kw):
        self.calls.append(argv)
        if argv and argv[0] != "gh":
            return self.real_run(argv, **kw)
        verb = " ".join(argv[1:3])
        if verb == "pr view":
            return subprocess.CompletedProcess(argv, 0, json.dumps({
                "number": 9, "url": "https://github.com/o/r/pull/9", "state": self.state,
                "isDraft": False, "mergeable": "MERGEABLE", "mergeStateStatus": "CLEAN",
                "headRefOid": self.head, "headRefName": "update", "baseRefName": "main",
                "isCrossRepository": False,
                "mergeCommit": {"oid": self.merge_commit} if self.merge_commit else None,
            }), "")
        if verb == "pr merge":
            if "--merge" in argv:
                self.git(*self._cfg, "merge", "--no-ff", "--no-edit", "-m", "merge update",
                         self.head)
            elif "--squash" in argv:
                self.git(*self._cfg, "merge", "--squash", self.head)
                self.git(*self._cfg, "commit", "-qm", "squash update")
            elif "--rebase" in argv:
                self.git(*self._cfg, "rebase", self.head)
            else:
                raise AssertionError(f"no merge method flag: {argv}")
            self.state = "MERGED"
            self.merge_commit = self.git("rev-parse", "HEAD")
            return subprocess.CompletedProcess(argv, 0, "", "")
        raise AssertionError(f"unexpected gh call: {argv}")


def test_a_merged_update_has_two_parents_even_when_the_project_squashes(tmp_path, gh):
    """ACCEPTANCE: the merged update is a merge commit with two parents, not a squash."""
    real_run = subprocess.run
    repo = tmp_path / "repo"
    repo.mkdir()
    cfg = ["-c", "user.email=t@example.com", "-c", "user.name=t"]

    def git(*args):
        done = real_run(["git", *args], cwd=repo, capture_output=True, text=True)
        assert done.returncode == 0, done.stderr
        return done.stdout.strip()

    git("init", "-q", "-b", "main")
    (repo / "own.txt").write_text("own\n")
    git("add", "-A")
    git(*cfg, "commit", "-qm", "base")
    base = git("rev-parse", "HEAD")
    git("checkout", "-q", "-b", "update")
    (repo / "target.txt").write_text("target\n")
    git("add", "-A")
    git(*cfg, "commit", "-qm", "target")
    head = git("rev-parse", "HEAD")
    git("checkout", "-q", "main")

    forge = _GitForge(repo, head, real_run)
    gh(forge)
    got = propose_mod.merge(repo, "UPD-1", "update", reviewed=head, green={head},
                            method="squash", update=True)

    assert got.ok, got.reason
    assert "--merge" in next(a for a in forge.calls if " ".join(a[1:3]) == "pr merge")
    parents = git("rev-list", "--parents", "-n", "1", got.commit).split()[1:]
    assert len(parents) == 2, f"expected a merge commit with two parents, got {parents}"
    assert parents == [base, head]


def test_a_repository_forbidding_merge_commits_stops_the_update_and_names_the_setting(gh):
    forge = _Forge(draft=False, merge_ok=False,
                   merge_err="GraphQL: Merge commits are not allowed on this repository. "
                             "(mergePullRequest)")
    got = _run(forge, gh, method="squash", update=True)

    assert not got.ok and got.skipped
    assert "Allow merge commits" in got.reason
    assert "Settings → General → PRs" in got.reason
    assert "merge-commit-forbidden" in got.checked
    assert "--squash" not in _merge_argv(forge)
    assert len([c for c in forge.calls if " ".join(c[1:3]) == "pr merge"]) == 1, \
        "stopped instead of retrying a merge the repository forbids"


def test_a_forbidden_plain_retry_also_stops_and_names_the_setting(gh):
    class _ForbidRetry(_Forge):
        def __call__(self, argv, **kw):
            if " ".join(argv[1:3]) == "pr merge" and "--auto" not in argv:
                self.calls.append(argv)
                return subprocess.CompletedProcess(
                    argv, 1, "",
                    "GraphQL: Merge commits are not allowed on this repository.")
            return super().__call__(argv, **kw)

    forge = _ForbidRetry(draft=False, auto_allowed=False, ready_now=False)
    got = _run(forge, gh, update=True)

    assert not got.ok and got.skipped
    assert "Allow merge commits" in got.reason
    assert "Settings → General → PRs" in got.reason
    assert "merge-commit-forbidden" in got.checked
