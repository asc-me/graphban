import subprocess
from types import SimpleNamespace

import pytest

from gban import clean_branches as cb
from test_clean_branches import by_name, commit, git, repo  # noqa: F401


def _fail(repo):
    raise cb.ForgeError("gh pr list exited 1: authentication required")


def test_forge_failure_keeps_squash_merged_and_names_failure(repo):
    sha = commit(repo, "gb/squashed", "s")
    decisions, failure = cb.classify_with_forge(str(repo), "origin/main", fetch=_fail)
    d = by_name(decisions)["gb/squashed"]
    assert d.action == cb.KEPT
    assert cb.R_FORGE_UNREADABLE in d.reason and "authentication" in d.reason
    assert "authentication" in failure


def test_forge_failure_still_removes_ancestor_merged(repo):
    git(repo, "branch", "gb/anc", "main")
    git(repo, "push", "-q", "origin", "gb/anc")
    decisions, failure = cb.classify_with_forge(str(repo), "origin/main", fetch=_fail)
    d = by_name(decisions)["gb/anc"]
    assert (d.action, d.reason) == (cb.REMOVABLE, cb.R_ANCESTOR)
    assert failure


def test_zero_rows_is_no_pull_request_not_failure(repo):
    commit(repo, "gb/none", "n")
    runner = lambda *a, **k: SimpleNamespace(returncode=0, stdout="[]", stderr="")
    decisions, failure = cb.classify_with_forge(
        str(repo), "origin/main", fetch=lambda r: cb.fetch_pull_requests(r, runner)
    )
    assert failure is None
    assert by_name(decisions)["gb/none"].reason == cb.R_NO_PR


@pytest.mark.parametrize("rc", [1, 4, 128])
def test_nonzero_exit_is_forge_failure(rc):
    runner = lambda *a, **k: SimpleNamespace(returncode=rc, stdout="", stderr="boom")
    with pytest.raises(cb.ForgeError):
        cb.fetch_pull_requests(".", runner)


def test_missing_gh_is_forge_failure():
    def runner(*a, **k):
        raise FileNotFoundError("gh")
    with pytest.raises(cb.ForgeError):
        cb.fetch_pull_requests(".", runner)


def test_rows_parse_into_pull_requests():
    out = '[{"headRefName":"gb/x","state":"MERGED","headRefOid":"abc"}]'
    runner = lambda *a, **k: SimpleNamespace(returncode=0, stdout=out, stderr="")
    assert cb.fetch_pull_requests(".", runner) == {"gb/x": [cb.PullRequest("gb/x", "MERGED", "abc")]}
