"""The grouped full-run trial reads pull requests merged on GitHub as no longer open.

GRPH-3723: a PR merged by a person or another session gets a `forge:` note instead of the
drain's own merge receipt (GRPH-3237). The trial must not offer it as a candidate, must not
count it in `ungrouped`, and must not let an open PR depend on it.
"""
from __future__ import annotations

import subprocess

import pytest

from gbfleet import until_merge as um


def _g(repo, *args):
    return subprocess.run(["git", *args], cwd=str(repo), capture_output=True, text=True,
                          check=True).stdout.strip()


def _pr(repo, name, files, base="HEAD"):
    here = _g(repo, "rev-parse", "--abbrev-ref", "HEAD")
    _g(repo, "checkout", "-q", "-b", name, base)
    for path, text in files.items():
        (repo / path).parent.mkdir(parents=True, exist_ok=True)
        (repo / path).write_text(text)
    _g(repo, "add", "-A")
    _g(repo, "commit", "-q", "-m", name)
    sha = _g(repo, "rev-parse", "HEAD")
    _g(repo, "update-ref", f"refs/remotes/origin/{name}", sha)
    _g(repo, "checkout", "-q", here)
    return sha


def _pr_evidence(n):
    return {"kind": "url", "detail": "draft PR opened by gbfleet",
            "url": f"https://github.com/asc-me/graphban/pull/{n}"}


def _sign_off(head):
    return {"kind": "attestation", "adapter": "fleet.sign_off", "commit": head,
            "predicates": [{"name": "independent_review", "passed": True}]}


def _forge_note(n, state="merged", when="2027-01-01T16:26:00Z"):
    return {
        "kind": "note",
        "detail": (f"forge: pull request #{n} {state} on GitHub at {when} — "
                   "read from GitHub, not a drain merge receipt"),
        "url": f"https://github.com/asc-me/graphban/pull/{n}",
    }


def _row(item, branch, head, *, n=1, depends_on=None, extra_evidence=()):
    evidence = [_pr_evidence(n), _sign_off(head), *extra_evidence]
    return {"id": item, "status": "done", "reviewed_by": "r", "branch": branch,
            "prd_id": "P1", "depends_on": [] if depends_on is None else depends_on,
            "evidence": evidence}


class _Planner:
    def __init__(self, rows):
        self.rows, self.calls = rows, []

    def call(self, name, **kw):
        self.calls.append((name, kw))
        return {"results": self.rows}


@pytest.fixture
def trial_on(monkeypatch):
    monkeypatch.setenv("GB_GROUP_TRIAL", "1")


def test_a_forge_merged_pr_is_not_a_trial_candidate(git_repo):
    repo = git_repo
    base = _g(repo, "rev-parse", "HEAD")
    merged_head = _pr(repo, "pr/merged", {"merged.txt": "m\n"}, base=base)
    open_head = _pr(repo, "pr/open", {"open.txt": "o\n"}, base=base)
    rows = [
        _row("GRPH-MERGED", "pr/merged", merged_head, n=4158,
             extra_evidence=[_forge_note(4158)]),
        _row("GRPH-OPEN", "pr/open", open_head, n=4159),
    ]

    read = um.signed_off_scope_read(_Planner(rows), "P1", None, rows=rows)

    assert [r["id"] for r in read["rows"]] == ["GRPH-OPEN"]
    assert read["dropped"] == {"GRPH-MERGED": "merged or closed"}


def test_a_dependency_on_a_merged_task_does_not_keep_an_open_pr_out_of_a_group(
        git_repo, tmp_path, trial_on):
    repo = git_repo
    base = _g(repo, "rev-parse", "HEAD")
    a_head = _pr(repo, "pr/a", {"a.txt": "a\n"}, base=base)
    b_head = _pr(repo, "pr/b", {"b.txt": "b\n"}, base=base)
    merged_head = _pr(repo, "pr/m", {"m.txt": "m\n"}, base=base)
    rows = [
        _row("GRPH-A", "pr/a", a_head, n=10, depends_on=["GRPH-MERGED"]),
        _row("GRPH-B", "pr/b", b_head, n=11),
        _row("GRPH-MERGED", "pr/m", merged_head, n=12,
             extra_evidence=[_forge_note(12)]),
    ]
    ran = []

    got = um.trial_cycle(
        _Planner(rows), repo, base, prd="P1", state=tmp_path, rows=rows,
        required_waiting=False, free_runners=12, background=False,
        verify=lambda c: ran.append(c) or True)

    assert got["started"] == 1 and ran
    assert got["groups"] == [["GRPH-A", "GRPH-B"]]
    assert got["ungrouped"] == {}
    stored = um.load_group_trial(um.group_trial_path(repo, tmp_path))
    assert stored["dropped"]["GRPH-MERGED"] == "merged or closed"


def test_a_signed_off_task_with_an_open_pr_is_still_a_candidate(git_repo):
    repo = git_repo
    base = _g(repo, "rev-parse", "HEAD")
    head = _pr(repo, "pr/open", {"open.txt": "o\n"}, base=base)
    rows = [_row("GRPH-OPEN", "pr/open", head, n=7)]

    read = um.signed_off_scope_read(_Planner(rows), "P1", None, rows=rows)

    assert [r["id"] for r in read["rows"]] == ["GRPH-OPEN"]
    assert read["dropped"] == {}


def test_a_forge_note_about_an_earlier_pr_does_not_drop_the_new_one(git_repo):
    repo = git_repo
    base = _g(repo, "rev-parse", "HEAD")
    head = _pr(repo, "pr/new", {"new.txt": "n\n"}, base=base)
    rows = [_row("GRPH-OPEN", "pr/new", head, n=99,
                 extra_evidence=[_forge_note(41)])]

    read = um.signed_off_scope_read(_Planner(rows), "P1", None, rows=rows)

    assert [r["id"] for r in read["rows"]] == ["GRPH-OPEN"]
    assert read["dropped"] == {}


def test_merged_tasks_are_not_counted_as_ungrouped(git_repo, tmp_path, trial_on):
    repo = git_repo
    base = _g(repo, "rev-parse", "HEAD")
    open_head = _pr(repo, "pr/open", {"open.txt": "o\n"}, base=base)
    merged_head = _pr(repo, "pr/merged", {"merged.txt": "m\n"}, base=base)
    rows = [
        _row("GRPH-OPEN", "pr/open", open_head, n=20),
        _row("GRPH-MERGED", "pr/merged", merged_head, n=21,
             extra_evidence=[_forge_note(21)]),
    ]

    got = um.trial_cycle(
        _Planner(rows), repo, base, prd="P1", state=tmp_path, rows=rows,
        required_waiting=False, free_runners=12, background=False,
        verify=lambda c: True)

    assert got["started"] == 0
    assert got["ungrouped"] == {"GRPH-OPEN": "no partner ready"}
    stored = um.load_group_trial(um.group_trial_path(repo, tmp_path))
    assert stored["dropped"]["GRPH-MERGED"] == "merged or closed"
    assert stored["report"]["ungrouped_count"] == 1
