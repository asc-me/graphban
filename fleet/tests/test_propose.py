"""Reaped work is proposed for merge (GRPH-804).

The other half of "done does not mean merged". GRPH-798 made the supervisor HOLD an item whose
dependency's commit is not in the base; nothing made that hold clear, because nothing in the
loop ever proposed the merge.

Reported from super-arc: SA-417 reached `done` with its commit only on `origin/gb/p11-m1-4`,
while SA-416 — which only reached `review` — did have a PR. The more complete item is the one
that went missing.
"""
from __future__ import annotations

import json
import subprocess
from pathlib import Path

import pytest

from gbfleet import propose as propose_mod


class _Gh:
    """A recorded `gh`. Answers `pr view` and `pr create` the way the real one does."""

    def __init__(self, *, has_pr="", create_ok=True, url="https://github.com/o/r/pull/7",
                 listed=None, reopen_ok=True):
        self.has_pr, self.create_ok, self.url = has_pr, create_ok, url
        self.listed = list(listed or [])
        self.reopen_ok = reopen_ok
        self.calls: list[list[str]] = []

    def __call__(self, argv, cwd=None, capture_output=True, text=True, timeout=None, **kw):
        self.calls.append(argv)
        verb = " ".join(argv[1:3])
        if verb == "pr view":
            if not self.has_pr:
                return subprocess.CompletedProcess(argv, 1, "", "no pull requests found")
            return subprocess.CompletedProcess(argv, 0, f'{{"url": "{self.has_pr}"}}', "")
        if verb == "pr list":
            return subprocess.CompletedProcess(
                argv, 0, json.dumps(self.listed), "")
        if verb == "pr reopen":
            if not self.reopen_ok:
                return subprocess.CompletedProcess(argv, 1, "", "failed to reopen")
            return subprocess.CompletedProcess(argv, 0, "reopened\n", "")
        if verb == "pr create":
            if not self.create_ok:
                return subprocess.CompletedProcess(argv, 1, "", "pull request create failed")
            return subprocess.CompletedProcess(argv, 0, f"{self.url}\n", "")
        # The merged scan is a conditional REST GET. These rows are the `pr list`
        # answer the scan used to get, gh-shaped, so nothing is filtered out of them.
        if (argv[0] == "gh" and "api" in argv[1:4] and "pulls" in " ".join(argv)
                and "-X" not in argv and "POST" not in argv):
            return subprocess.CompletedProcess(argv, 0, json.dumps(self.listed), "")
        raise AssertionError(f"unexpected gh call: {argv}")


@pytest.fixture()
def gh(monkeypatch):
    def _wire(fake, installed=True):
        monkeypatch.setattr(propose_mod, "find", lambda: "/usr/bin/gh" if installed else "")
        monkeypatch.setattr(propose_mod.subprocess, "run", fake)
        return fake
    return _wire


REPO = Path("/tmp/does-not-matter")


# ---- the happy path -----------------------------------------------------------------------

def test_a_pushed_branch_is_proposed(gh):
    fake = gh(_Gh())

    got = propose_mod.propose(REPO, "gb/w-1", "origin/main", title="t", body="b")

    assert got.ok and got.url.endswith("/pull/7")
    assert ["gh", "pr", "create"] == fake.calls[-1][:3]


def test_it_opens_a_DRAFT(gh):
    """The supervisor knows the work exists and is pushed. It does not know whether anybody
    wants it reviewed, and a review request nobody asked for is a claim on attention."""
    fake = gh(_Gh())

    propose_mod.propose(REPO, "gb/w-1", "origin/main", title="t", body="b")

    assert "--draft" in fake.calls[-1]


def test_the_base_is_the_branch_name_not_the_remote_ref(gh):
    """`gh` wants `main`, not `origin/main`. Passing the ref opens a PR against a branch that
    does not exist — or against one that does and is not the trunk."""
    fake = gh(_Gh())

    propose_mod.propose(REPO, "gb/w-1", "origin/main", title="t", body="b")

    argv = fake.calls[-1]
    assert argv[argv.index("--base") + 1] == "main"


# ---- the three ways it declines ---------------------------------------------------------------

def test_an_existing_pr_is_reused_rather_than_re_created(gh):
    """`gh pr create` FAILS on a branch that already has one, and that failure would read as
    "could not propose" for work proposed perfectly well an hour ago."""
    fake = gh(_Gh(has_pr="https://github.com/o/r/pull/3"))

    got = propose_mod.propose(REPO, "gb/w-1", "origin/main", title="t", body="b")

    assert got.skipped and got.url.endswith("/pull/3")
    assert not any(c[1:3] == ["pr", "create"] for c in fake.calls), "created a second PR"


def test_a_closed_pr_is_reopened_rather_than_given_a_sibling(gh):
    """GRPH-1031. `gh pr view` only finds OPEN PRs, so a bounced then closed PR
    used to get a second one. Sabotage: skip existing_any — this creates /pull/7."""
    fake = gh(_Gh(listed=[{
        "url": "https://github.com/o/r/pull/3", "state": "CLOSED", "number": 3,
    }]))

    got = propose_mod.propose(REPO, "gb/w-1", "origin/main", title="t", body="b")

    assert got.ok and got.url.endswith("/pull/3")
    assert "reopened existing PR #3" in got.reason
    assert any(c[1:3] == ["pr", "reopen"] for c in fake.calls)
    assert not any(c[1:3] == ["pr", "create"] for c in fake.calls), "opened a sibling"


def test_a_closed_update_pr_is_not_reopened_and_opens_no_sibling(gh, monkeypatch):
    from gbfleet.upstream_sync import UPDATE_BRANCH_PREFIX

    head = "a" * 40
    branch = f"{UPDATE_BRANCH_PREFIX}{head[:12]}"
    url = "https://github.com/o/r/pull/3"
    fake = gh(_Gh(listed=[{
        "url": url, "state": "CLOSED", "number": 3,
    }]))
    monkeypatch.setattr(propose_mod, "view", lambda repo, selector, **kw: ({
        "url": url, "state": "CLOSED", "number": 3, "headRefName": branch,
        "baseRefName": "main", "headRefOid": head, "isCrossRepository": False,
        "isDraft": False, "body": "",
    }, ""))
    got = propose_mod.propose(
        REPO, branch, "main", title="t", body="b", head=head, draft=False,
    )
    assert got.skipped and not got.ok and got.url == url
    assert got.declined is True
    assert "closed" in got.reason.lower()
    assert not any(c[1:3] == ["pr", "reopen"] for c in fake.calls)
    assert not any(c[1:3] == ["pr", "create"] for c in fake.calls)


def test_a_closed_pr_that_will_not_reopen_is_named_not_duplicated(gh):
    fake = gh(_Gh(listed=[{
        "url": "https://github.com/o/r/pull/3", "state": "CLOSED", "number": 3,
    }], reopen_ok=False))

    got = propose_mod.propose(REPO, "gb/w-1", "origin/main", title="t", body="b")

    assert got.skipped and got.url.endswith("/pull/3")
    assert "closed PR #3" in got.reason
    assert not any(c[1:3] == ["pr", "create"] for c in fake.calls), "opened a sibling"


def test_a_merged_pr_is_not_given_a_sibling(gh):
    fake = gh(_Gh(listed=[{
        "url": "https://github.com/o/r/pull/3", "state": "MERGED", "number": 3,
    }]))

    got = propose_mod.propose(REPO, "gb/w-1", "origin/main", title="t", body="b")

    assert got.skipped and "already merged as PR #3" in got.reason
    assert not any(c[1:3] == ["pr", "create"] for c in fake.calls), "opened a sibling"


def test_no_gh_is_reported_not_installed(gh):
    fake = gh(_Gh(), installed=False)

    got = propose_mod.propose(REPO, "gb/w-1", "origin/main", title="t", body="b")

    assert got.skipped and not got.ok
    assert "gh is not installed" in got.reason
    assert fake.calls == [], "ran gh after finding it absent"


def test_no_base_proposes_nothing(gh):
    """A repository with no remote default has nothing to propose against, and guessing
    `main` would open a PR at the wrong target on a repo whose trunk is `develop`."""
    fake = gh(_Gh())

    got = propose_mod.propose(REPO, "gb/w-1", "", title="t", body="b")

    assert got.skipped and fake.calls == []


def test_a_failed_create_is_a_reason_not_an_exception(gh):
    """The work is committed and pushed by the time this runs. A PR that could not be opened
    is a thing for a person to finish, never a reason to call the wave broken."""
    gh(_Gh(create_ok=False))

    got = propose_mod.propose(REPO, "gb/w-1", "origin/main", title="t", body="b")

    assert not got.ok and not got.skipped
    assert "gh pr create failed" in got.reason


def test_success_without_a_url_is_not_success(gh):
    """`ok` means "there is a PR to point at". A green exit code with nothing to link is not
    that, and reporting it as ok would record no evidence while claiming to have."""
    gh(_Gh(url=""))

    got = propose_mod.propose(REPO, "gb/w-1", "origin/main", title="t", body="b")

    assert not got.ok
    assert "without a URL" in got.reason


# ---- what it says ---------------------------------------------------------------------------

def test_the_description_names_the_items_and_claims_nothing_else():
    """The supervisor did not do the work and cannot summarise it. Generated filler is what a
    reviewer learns to skip — and then skips on the PR that needed reading."""
    title, body = propose_mod.describe("gb/w-1", ["SA-417"])

    assert "SA-417" in title and "gb/w-1" in title
    assert "SA-417" in body
    assert "draft" in body.lower()
    assert "knows nothing" in body, "did not warn that the description is generated"


def test_a_branch_with_no_items_still_gets_a_usable_title():
    title, _ = propose_mod.describe("gb/w-9", [])

    assert "gb/w-9" in title


# ---- the worker's own subject leads (GRPH-817) ------------------------------------------------

def test_the_commit_subject_leads_with_the_item_prefixed():
    """Reported from a real wave: 2 of 5 PRs read `SA-415 (from gb/p11d-2)` while the other 3
    used the commit subject — two openers, two styles. The worker knows what it did; the
    supervisor does not."""
    title, _ = propose_mod.describe("gb/p11d-2", ["SA-415"], "Add DeviceToken rotation")

    assert title == "SA-415: Add DeviceToken rotation"


def test_no_subject_falls_back_rather_than_titling_nothing():
    title, _ = propose_mod.describe("gb/p11d-2", ["SA-415"], "")

    assert "SA-415" in title and "gb/p11d-2" in title


def test_no_items_still_uses_the_subject():
    title, _ = propose_mod.describe("gb/p11d-2", [], "Add DeviceToken rotation")

    assert title == "Add DeviceToken rotation"


def test_the_branch_moves_to_the_body_where_it_belongs():
    """A branch name in front of a reviewer is where a sentence about the work should be."""
    title, body = propose_mod.describe("gb/p11d-2", ["SA-415"], "Add DeviceToken rotation")

    assert "gb/p11d-2" not in title
    assert "gb/p11d-2" in body


# ---- finishing the merge after sign-off (GRPH-846) --------------------------------------------
#
# `done` is a ledger state, not a git state. These pin what the supervisor checks BEFORE it
# touches a PR, and that every miss reads as the miss it is rather than as "merged".

REVIEWED = "a" * 40
MOVED = "b" * 40
MERGE_OID = "c" * 40


AUTO_MERGE_REFUSAL = ("GraphQL: Auto merge is not allowed for this repository "
                      "(enablePullRequestAutoMerge)")


class _Forge:
    """A recorded `gh` that holds one PR's state and moves it the way GitHub does.

    `pr ready` clears the draft flag; `pr merge --auto` on a CLEAN PR merges at once (that is
    what `gh` does) unless `lands=False`, in which case it only arms auto-merge.
    """

    def __init__(self, *, state="OPEN", draft=True, head=REVIEWED, mergeable="MERGEABLE",
                 status="CLEAN", fork=False, has_pr=True, merge_ok=True, ready_ok=True,
                 lands=True, url="https://github.com/o/r/pull/9", listed=None, base="main",
                 files=(), merge_err="GraphQL: Base branch was modified",
                 lands_on_error=False, checks=None, auto_allowed=True, ready_now=True):
        self.merge_err, self.lands_on_error = merge_err, lands_on_error
        # GRPH-3032: a repository with "Allow auto-merge" off. `gh` only asks for auto-merge
        # when GitHub does not consider the PR mergeable at once (`ready_now=False`).
        self.auto_allowed, self.ready_now = auto_allowed, ready_now
        self.pr = {"number": 9, "url": url, "state": state, "isDraft": draft,
                   "mergeable": mergeable, "mergeStateStatus": status, "headRefOid": head,
                   "headRefName": "gb/w-1", "baseRefName": base, "isCrossRepository": fork,
                   "mergeCommit": {"oid": MERGE_OID} if state == "MERGED" else None}
        if checks is not None:
            self.pr["statusCheckRollup"] = list(checks)
        self.has_pr, self.merge_ok, self.ready_ok, self.lands = has_pr, merge_ok, ready_ok, lands
        self.listed = list(listed or [])
        self.files = list(files)
        self.calls: list[list[str]] = []

    def verbs(self) -> list[str]:
        return [" ".join(c[1:3]) for c in self.calls]

    def __call__(self, argv, **kw):
        self.calls.append(argv)
        verb = " ".join(argv[1:3])
        if verb == "pr view":
            selector = argv[3] if len(argv) > 3 else ""
            # A URL or number is a selector `pr view` can resolve in any state; a branch
            # is OPEN-only (GRPH-1032). Tests that set has_pr=False still miss the branch.
            if (not self.has_pr and not selector.startswith("http")
                    and "/pull/" not in selector and not selector.lstrip("#").isdigit()):
                return subprocess.CompletedProcess(argv, 1, "", "no pull requests found for branch")
            return subprocess.CompletedProcess(argv, 0, json.dumps(self.pr), "")
        if verb == "pr diff":
            return subprocess.CompletedProcess(argv, 0, "\n".join(self.files) + "\n", "")
        if verb == "pr list":
            return subprocess.CompletedProcess(argv, 0, json.dumps(self.listed), "")
        if verb == "pr ready":
            if not self.ready_ok:
                return subprocess.CompletedProcess(argv, 1, "", "could not mark ready")
            self.pr["isDraft"] = False
            return subprocess.CompletedProcess(argv, 0, "", "")
        if verb == "pr merge":
            if not self.ready_now:
                if "--auto" in argv and not self.auto_allowed:
                    return subprocess.CompletedProcess(argv, 1, "", AUTO_MERGE_REFUSAL)
                if "--auto" not in argv:
                    return subprocess.CompletedProcess(
                        argv, 1, "", "X Pull request o/r#9 is not mergeable: the base branch "
                                     "policy prohibits the merge.")
            if not self.merge_ok:
                if self.lands_on_error:
                    self.pr["state"] = "MERGED"
                    self.pr["mergeCommit"] = {"oid": MERGE_OID}
                return subprocess.CompletedProcess(argv, 1, "", self.merge_err)
            if self.lands:
                self.pr["state"] = "MERGED"
                self.pr["mergeCommit"] = {"oid": MERGE_OID}
            return subprocess.CompletedProcess(argv, 0, "", "")
        if (argv[0] == "gh" and "api" in argv[1:4] and "pulls" in " ".join(argv)
                and "-X" not in argv and "POST" not in argv):
            return subprocess.CompletedProcess(argv, 0, json.dumps(self.listed), "")
        raise AssertionError(f"unexpected gh call: {argv}")


def _only_gh(fake):
    """`propose.subprocess` is the subprocess module; a patch there is global, including
    `worktree.paths_unchanged`. Let git through."""
    real = subprocess.run

    def run(argv, **kw):
        return fake(argv, **kw) if argv and argv[0] == "gh" else real(argv, **kw)
    return run


def _merge(forge, gh, *, reviewed=REVIEWED, green=None, selector="gb/w-1", installed=True):
    gh(forge, installed=installed)
    return propose_mod.merge(REPO, "SA-417", selector, reviewed=reviewed,
                             green={REVIEWED} if green is None else green)


def test_a_signed_off_pr_is_made_ready_and_merged(gh):
    forge = _Forge(draft=True)

    got = _merge(forge, gh)

    assert got.ok and got.commit == MERGE_OID and got.url.endswith("/pull/9")
    assert forge.verbs() == ["pr view", "pr ready", "pr view", "pr merge", "pr view"]
    merge_argv = forge.calls[3]
    assert "--squash" in merge_argv and "--auto" in merge_argv
    assert "head=reviewed" in got.checked and "ci=suite_green" in got.checked


def test_a_pr_that_is_already_ready_is_not_marked_again(gh):
    forge = _Forge(draft=False)

    got = _merge(forge, gh)

    assert got.ok
    assert "pr ready" not in forge.verbs()


# ---- the check this exists for ---------------------------------------------------------------

def test_a_head_that_moved_after_review_is_left_alone(gh):
    """THE CASE. Same branch name, different head: somebody pushed after sign-off. The
    attestation vouches for `REVIEWED`; the PR would merge `MOVED`. Nothing may touch it.

    Sabotage: compare `headRefName` to the branch instead of `headRefOid` to the commit,
    and this passes straight through to `pr merge`."""
    forge = _Forge(draft=True, head=MOVED)

    got = _merge(forge, gh)

    assert not got.ok and not got.skipped and not got.pending
    assert got.rereview
    assert "reviewed commit" in got.reason and REVIEWED[:12] in got.reason
    assert forge.verbs() == ["pr view"], "touched the PR after the head check failed"
    assert "head=reviewed" not in got.checked


def test_a_main_only_head_move_still_merges(gh, git_repo: Path):
    """GRPH-1032. Merging main into a signed branch moves the head; the item's files do
    not. That is not a new review.

    Sabotage: skip the paths_unchanged branch — this stays the refusal above.
    """
    (git_repo / "item.py").write_text("mine\n", encoding="utf-8")
    subprocess.run(["git", "add", "item.py"], cwd=git_repo, check=True)
    subprocess.run(["git", "commit", "-qm", "item"], cwd=git_repo, check=True)
    reviewed = subprocess.run(["git", "rev-parse", "HEAD"], cwd=git_repo,
                              capture_output=True, text=True, check=True).stdout.strip()
    (git_repo / "other.py").write_text("from-main\n", encoding="utf-8")
    subprocess.run(["git", "add", "other.py"], cwd=git_repo, check=True)
    subprocess.run(["git", "commit", "-qm", "main moved"], cwd=git_repo, check=True)
    head = subprocess.run(["git", "rev-parse", "HEAD"], cwd=git_repo,
                          capture_output=True, text=True, check=True).stdout.strip()

    forge = _Forge(draft=False, head=head)
    gh(_only_gh(forge))
    got = propose_mod.merge(git_repo, "SA-417", "gb/w-1", reviewed=reviewed,
                            green={head}, paths=["item.py"])

    assert got.ok and got.commit == MERGE_OID
    assert "paths-unchanged" in got.checked
    assert "ci=suite_green" in got.checked
    assert "pr merge" in forge.verbs()


def test_a_paths_unchanged_head_is_green_on_that_head_not_the_old_one(gh, git_repo: Path):
    """The follow-up commit is what CI ran. `suite_green` on the signed-off commit does
    not cover a later head, and a later head's pass does not need the old red commit.

    Sabotage: keep comparing `green` to `reviewed` after `paths-unchanged`. The first
    call merges a head CI never saw; the second refuses the head CI did attest.
    """
    (git_repo / "item.py").write_text("mine\n", encoding="utf-8")
    subprocess.run(["git", "add", "item.py"], cwd=git_repo, check=True)
    subprocess.run(["git", "commit", "-qm", "item"], cwd=git_repo, check=True)
    reviewed = subprocess.run(["git", "rev-parse", "HEAD"], cwd=git_repo,
                              capture_output=True, text=True, check=True).stdout.strip()
    (git_repo / "other.py").write_text("lockfile\n", encoding="utf-8")
    subprocess.run(["git", "add", "other.py"], cwd=git_repo, check=True)
    subprocess.run(["git", "commit", "-qm", "ci fix outside the item"], cwd=git_repo, check=True)
    head = subprocess.run(["git", "rev-parse", "HEAD"], cwd=git_repo,
                          capture_output=True, text=True, check=True).stdout.strip()
    forge = _Forge(draft=False, head=head)
    gh(_only_gh(forge))

    stale = propose_mod.merge(git_repo, "SA-417", "gb/w-1", reviewed=reviewed,
                              green={reviewed}, paths=["item.py"])
    assert not stale.ok and not stale.skipped
    assert head[:12] in stale.reason
    assert "pr merge" not in forge.verbs()

    fresh = propose_mod.merge(git_repo, "SA-417", "gb/w-1", reviewed=reviewed,
                              green={head}, paths=["item.py"])
    assert fresh.ok and "paths-unchanged" in fresh.checked
    assert "ci=suite_green" in fresh.checked


def test_a_real_edit_of_the_item_still_needs_review(gh, git_repo: Path):
    """The control. A main-merge that also edited the item is a new review."""
    (git_repo / "item.py").write_text("mine\n", encoding="utf-8")
    subprocess.run(["git", "add", "item.py"], cwd=git_repo, check=True)
    subprocess.run(["git", "commit", "-qm", "item"], cwd=git_repo, check=True)
    reviewed = subprocess.run(["git", "rev-parse", "HEAD"], cwd=git_repo,
                              capture_output=True, text=True, check=True).stdout.strip()
    (git_repo / "item.py").write_text("changed\n", encoding="utf-8")
    subprocess.run(["git", "add", "item.py"], cwd=git_repo, check=True)
    subprocess.run(["git", "commit", "-qm", "edited the item"], cwd=git_repo, check=True)
    head = subprocess.run(["git", "rev-parse", "HEAD"], cwd=git_repo,
                          capture_output=True, text=True, check=True).stdout.strip()

    forge = _Forge(draft=False, head=head)
    gh(_only_gh(forge))
    got = propose_mod.merge(git_repo, "SA-417", "gb/w-1", reviewed=reviewed,
                            green={reviewed}, paths=["item.py"])

    assert not got.ok and got.rereview and "reviewed commit" in got.reason
    assert "pr merge" not in forge.verbs()


def test_a_merged_pr_is_found_when_view_of_the_branch_misses(gh):
    """GRPH-1032. `gh pr view <branch>` is OPEN-only. After GitHub's default merge the
    subject is `Merge pull request #…`, not `{TAG}-{N}:`, and view of the branch 404s.
    `pr list --state all` still finds it.

    Sabotage: skip `_url_for_ref` — this returns 'no PR' and a dependant stays held.
    """
    url = "https://github.com/o/r/pull/9"
    forge = _Forge(state="MERGED", has_pr=False, url=url, listed=[
        {"url": url, "state": "MERGED", "number": 9},
    ])

    got = _merge(forge, gh)

    assert got.ok and got.commit == MERGE_OID
    assert "state=MERGED" in got.checked
    assert "pr list" in forge.verbs()


def test_a_pr_merged_at_an_unreviewed_head_is_not_recorded(gh):
    """state=MERGED is not the sign-off. #1505 was squash-merged at a later head and the
    next tick wrote a merge receipt for it.

    Sabotage: return ok for every MERGED PR without reading headRefOid. This passes.
    """
    forge = _Forge(state="MERGED", draft=False, head=MOVED)

    got = _merge(forge, gh)

    assert not got.ok and got.skipped
    assert MOVED[:12] in got.reason and REVIEWED[:12] in got.reason
    assert "pr merge" not in forge.verbs()


def test_a_merged_pr_whose_item_files_did_not_change_is_still_recorded(gh, git_repo: Path):
    """GRPH-1032 still holds after the PR has landed. A main-merge moves the head; the
    item's files do not, so the sign-off still covers what merged."""
    (git_repo / "item.py").write_text("mine\n", encoding="utf-8")
    subprocess.run(["git", "add", "item.py"], cwd=git_repo, check=True)
    subprocess.run(["git", "commit", "-qm", "item"], cwd=git_repo, check=True)
    reviewed = subprocess.run(["git", "rev-parse", "HEAD"], cwd=git_repo,
                              capture_output=True, text=True, check=True).stdout.strip()
    (git_repo / "other.py").write_text("from-main\n", encoding="utf-8")
    subprocess.run(["git", "add", "other.py"], cwd=git_repo, check=True)
    subprocess.run(["git", "commit", "-qm", "main moved"], cwd=git_repo, check=True)
    head = subprocess.run(["git", "rev-parse", "HEAD"], cwd=git_repo,
                          capture_output=True, text=True, check=True).stdout.strip()

    forge = _Forge(state="MERGED", draft=False, head=head)
    gh(_only_gh(forge))
    got = propose_mod.merge(git_repo, "SA-417", "gb/w-1", reviewed=reviewed,
                            green={head}, paths=["item.py"])

    assert got.ok and got.commit == MERGE_OID
    assert "state=MERGED" in got.checked and "paths-unchanged" in got.checked


def test_no_ci_attestation_on_the_reviewed_commit_holds_it(gh):
    """CI green on some OTHER commit is not CI green on this one."""
    forge = _Forge()

    got = _merge(forge, gh, green={MOVED})

    assert not got.ok and not got.skipped
    assert "suite_green" in got.reason
    assert forge.verbs() == ["pr view"]


def _full(engine, **kw):
    return {"kind": "test", "engine": engine, "scope": "full", "passed": 10, "failed": 0, **kw}


def _merge_scope(forge, gh, *, local_full, green=None, red=()):
    gh(forge)
    return propose_mod.merge(REPO, "SA-417", "gb/w-1", reviewed=REVIEWED,
                             green=set() if green is None else green,
                             local_full=local_full, red=set(red))


def test_agent_full_merges_on_local_receipts_without_a_ci_attestation(gh):
    """GRPH-1415. Sabotage: ignore `local_full` at the gate — this is held for CI again."""
    got = _merge_scope(_Forge(), gh, local_full=True)

    assert got.ok
    assert "local-full-receipts(agent_full)" in got.checked


def test_a_failing_ci_attestation_blocks_even_in_agent_full(gh):
    got = _merge_scope(_Forge(), gh, local_full=True, red={REVIEWED})

    assert not got.ok and "FAILED" in got.reason


def test_a_green_rerun_at_the_same_commit_overturns_a_red_attempt(gh):
    """Bounce of GRPH-1415. Sabotage: check `red` before `green` — a flaky first attempt
    followed by a green rerun at the same commit blocks the merge for ever, in every mode."""
    for local_full in (False, True):
        got = _merge_scope(_Forge(), gh, local_full=local_full,
                           green={REVIEWED}, red={REVIEWED})

        assert got.ok, got.reason
        assert f"ci={propose_mod.CI_PREDICATE}" in got.checked


def test_red_commits_drop_a_commit_a_rerun_turned_green():
    item = {"evidence": [_att("github-actions", REVIEWED, ("suite_green", False)),
                         _att("github-actions", REVIEWED, ("suite_green", True))]}

    assert propose_mod.red_commits(item) == set()


def test_without_local_full_a_missing_ci_attestation_still_blocks(gh):
    """`agent_and_pr` / `agent_targeted` (or receipts short of full) keep waiting for CI."""
    got = _merge_scope(_Forge(), gh, local_full=False)

    assert not got.ok and "has not attested" in got.reason


def test_full_local_receipts_need_both_engines_full_and_passing():
    both = {"evidence": [_full("postgres"), _full("sqlite")]}
    assert propose_mod.full_local_receipts(both)
    assert not propose_mod.full_local_receipts({"evidence": [_full("postgres")]})
    assert not propose_mod.full_local_receipts(
        {"evidence": [_full("postgres"), _full("sqlite", scope="partial")]})
    assert not propose_mod.full_local_receipts(
        {"evidence": [_full("postgres"), _full("sqlite", failed=1)]})


def test_red_commits_name_only_a_failed_suite_green():
    item = {"evidence": [_att("github-actions", REVIEWED, ("suite_green", False)),
                         _att("github-actions", MOVED, ("suite_green", True))]}

    assert propose_mod.red_commits(item) == {REVIEWED}


def test_no_sign_off_commit_means_nothing_to_compare(gh):
    forge = _Forge()

    got = _merge(forge, gh, reviewed="")

    assert not got.ok and not got.skipped
    assert "fleet.sign_off" in got.reason
    assert forge.calls == [], "asked the forge with nothing to compare against"


# ---- skipped is not ok ------------------------------------------------------------------------

def test_branch_protection_is_skipped_not_ok(gh):
    """The backstop working. Reported as such, and never gone around."""
    forge = _Forge(draft=False, status="BLOCKED")

    got = _merge(forge, gh)

    assert got.skipped and not got.ok
    assert "branch protection" in got.reason
    assert "pr merge" not in forge.verbs()


def test_blocked_while_a_required_check_is_still_running_waits(gh):
    """The CI job posts suite_green and only then exits, so GitHub still says
    BLOCKED. That is the next tick, not a review this process cannot give.

    Sabotage: make `_checks_still_running` return False. This becomes skipped
    and the item is reopened while the required job is still the one attesting.
    """
    forge = _Forge(draft=False, status="BLOCKED", checks=[{
        "name": "CI", "status": "IN_PROGRESS", "conclusion": None,
        "workflowName": "CI",
    }])

    got = _merge(forge, gh)

    assert not got.ok and not got.skipped and not got.pending
    assert got.reason.startswith("not mergeable yet:")
    assert "BLOCKED" in got.reason
    assert "pr merge" not in forge.verbs()


def test_blocked_after_every_check_finished_is_still_protection(gh):
    """A finished required check plus BLOCKED is a review or a rule this process
    is not. Waiting would leave the item done forever."""
    forge = _Forge(draft=False, status="BLOCKED", checks=[{
        "name": "CI", "status": "COMPLETED", "conclusion": "SUCCESS",
        "workflowName": "CI",
    }])

    got = _merge(forge, gh)

    assert got.skipped and not got.ok
    assert "branch protection" in got.reason
    assert "pr merge" not in forge.verbs()


def test_a_fork_is_skipped(gh):
    forge = _Forge(fork=True)

    got = _merge(forge, gh)

    assert got.skipped and "fork" in got.reason
    assert forge.verbs() == ["pr view"]


def test_no_pr_is_skipped(gh):
    forge = _Forge(has_pr=False)

    got = _merge(forge, gh)

    assert got.skipped and "no PR" in got.reason


def test_no_gh_is_skipped_without_asking(gh):
    forge = _Forge()

    got = _merge(forge, gh, installed=False)

    assert got.skipped and "gh is not installed" in got.reason
    assert forge.calls == []


def test_a_refused_merge_is_skipped_with_the_forge_reason(gh):
    forge = _Forge(draft=False, merge_ok=False)

    got = _merge(forge, gh)

    assert got.skipped and not got.ok
    assert "gh pr merge failed" in got.reason and "Base branch was modified" in got.reason


def test_a_merge_already_in_progress_that_landed_is_recorded_as_merged(gh):
    """GRPH-2113. GitHub answers "Merge already in progress" with a non-zero exit while the
    merge completes. A re-read that shows MERGED is the success path, not a reopen.

    Sabotage: drop the re-read after a failed `gh pr merge` — this returns skipped."""
    forge = _Forge(draft=False, merge_ok=False, lands_on_error=True,
                   merge_err="GraphQL: Merge already in progress (mergePullRequest)")

    got = _merge(forge, gh)

    assert got.ok and not got.skipped and got.commit == MERGE_OID, got.reason
    assert "merged" in got.checked
    assert forge.verbs()[-2:] == ["pr merge", "pr view"]


def test_a_failed_merge_whose_pr_is_still_open_keeps_the_forge_reason(gh):
    forge = _Forge(draft=False, merge_ok=False,
                   merge_err="GraphQL: Merge already in progress (mergePullRequest)")

    got = _merge(forge, gh)

    assert got.skipped and not got.ok and not got.commit
    assert got.reason == ("gh pr merge failed: "
                          "GraphQL: Merge already in progress (mergePullRequest)")


def test_a_repository_without_auto_merge_holds_the_item_signed_off(gh):
    """GRPH-3032. "Allow auto-merge" off: `gh pr merge --auto` on a PR GitHub does not see as
    mergeable at once fails with enablePullRequestAutoMerge. A repository setting is not a
    defect: the item stays signed off (no leave-done marker, not skipped, no bounce) and the
    hold says the merge is tried again on a later tick.

    Sabotage: drop the auto-merge branch in `_merge` — this returns skipped with "gh pr
    merge failed", which the supervisor reopens to `next`."""
    from gbfleet import supervisor as sup_mod

    forge = _Forge(draft=False, auto_allowed=False, ready_now=False)

    got = _merge(forge, gh)

    assert not got.ok and not got.skipped and not got.pending, got.reason
    assert not got.conflicts and not got.rereview
    assert "does not allow auto-merge" in got.reason
    assert "tried again on a later tick" in got.reason
    assert not sup_mod._should_leave_done(got)
    merges = [c for c in forge.calls if c[1:3] == ["pr", "merge"]]
    assert "--auto" in merges[0] and "--auto" not in merges[1]
    assert all(c[c.index("--match-head-commit") + 1] == REVIEWED for c in merges)


def test_a_later_tick_merges_pinned_once_ready_with_auto_merge_still_off(gh):
    forge = _Forge(draft=False, auto_allowed=False, ready_now=False)
    assert not _merge(forge, gh).ok

    forge.ready_now = True
    forge.calls.clear()
    got = _merge(forge, gh)

    assert got.ok and got.commit == MERGE_OID, got.reason
    merge_argv = next(c for c in forge.calls if c[1:3] == ["pr", "merge"])
    assert merge_argv[merge_argv.index("--match-head-commit") + 1] == REVIEWED
    assert not forge.auto_allowed


def test_a_plain_merge_that_lands_after_the_auto_refusal_is_merged(gh):
    """The forge's readiness can move between the `--auto` refusal and the plain retry."""
    forge = _Forge(draft=False, auto_allowed=False, ready_now=False)
    real = forge.__call__

    def flip(argv, **kw):
        out = real(argv, **kw)
        if argv[1:3] == ["pr", "merge"] and "--auto" in argv:
            forge.ready_now = True
        return out
    gh(flip)
    got = propose_mod.merge(REPO, "SA-417", "gb/w-1", reviewed=REVIEWED, green={REVIEWED})

    assert got.ok and got.commit == MERGE_OID, got.reason
    assert "auto-merge=disallowed" in got.checked


def test_a_merge_refused_for_another_reason_still_leaves_done(gh):
    from gbfleet import supervisor as sup_mod

    got = _merge(_Forge(draft=False, merge_ok=False), gh)

    assert got.skipped and "gh pr merge failed" in got.reason
    assert sup_mod._should_leave_done(got)


def test_not_clean_is_reported_with_the_status_named(gh):
    """UNKNOWN is what the forge says for a moment after a push; DIRTY is a conflict. Both are
    "not yet", named, and neither is a merge."""
    forge = _Forge(draft=False, status="UNKNOWN")

    got = _merge(forge, gh)

    assert not got.ok and not got.skipped
    assert "UNKNOWN" in got.reason


# ---- the two endings that are not "merged now" -------------------------------------------------

def test_an_already_merged_pr_reports_its_merge_commit(gh):
    """Merged by a person, or by the auto-merge armed on an earlier tick. The trunk has the
    work; the ledger should say so."""
    forge = _Forge(state="MERGED")

    got = _merge(forge, gh)

    assert got.ok and got.commit == MERGE_OID
    assert forge.verbs() == ["pr view"]


def test_auto_merge_that_has_not_landed_is_pending_not_ok(gh):
    forge = _Forge(draft=False, lands=False)

    got = _merge(forge, gh)

    assert got.pending and not got.ok and not got.final
    assert "auto-merge" in got.reason


# ---- what is read from the item ------------------------------------------------------------------

def _att(adapter, commit, *preds):
    return {"kind": "attestation", "adapter": adapter, "commit": commit,
            "predicates": [{"name": n, "passed": p} for n, p in preds]}


def test_the_reviewed_commit_is_the_last_sign_off():
    """Evidence appends. A bounced and re-signed item carries both; the standing review is
    the last one."""
    item = {"evidence": [_att("fleet.sign_off", MOVED, ("independent_review", True)),
                         _att("github-actions", REVIEWED, ("suite_green", True)),
                         _att("fleet.sign_off", REVIEWED, ("independent_review", True))]}

    assert propose_mod.reviewed_commit(item) == REVIEWED


def test_a_ci_attestation_is_not_a_review():
    item = {"evidence": [_att("github-actions", REVIEWED, ("suite_green", True))]}

    assert propose_mod.reviewed_commit(item) == ""


def test_green_commits_ignore_a_receipt_with_a_failing_predicate():
    """Same rule as the server's `valid_attestations`: one failing predicate voids the
    receipt. This reader has no server to ask and must not be laxer than the gate."""
    item = {"evidence": [_att("github-actions", REVIEWED, ("suite_green", True), ("lint", False)),
                         _att("github-actions", MOVED, ("suite_green", True)),
                         _att("fleet.sign_off", MOVED, ("independent_review", True))]}

    assert propose_mod.green_commits(item) == {MOVED}


def test_the_pr_selector_prefers_the_item_pr_then_the_receipt_then_the_branch():
    receipt = {"kind": "url", "url": "https://github.com/o/r/pull/3", "detail": "draft PR"}
    assert propose_mod.pr_selector({"pr": "https://github.com/o/r/pull/7",
                                    "evidence": [receipt], "branch": "gb/w"}).endswith("/7")
    assert propose_mod.pr_selector({"pr": None, "evidence": [receipt], "branch": "gb/w"}).endswith("/3")
    assert propose_mod.pr_selector({"pr": "", "evidence": [], "branch": "gb/w"}) == "gb/w"
    assert propose_mod.pr_selector({}) == ""


def _opened(n: int, branch: str) -> dict:
    """The receipt the server writes for a `pr_opened` observation."""
    return {"kind": "url", "url": f"https://github.com/o/r/pull/{n}",
            "detail": f"draft PR opened by gbfleet for {branch}"}


def test_a_rework_on_a_new_branch_selects_that_branchs_pr_not_the_first(gh):
    """GRPH-1218. Reworked onto `gb/new`, the item carries the old PR's receipt first and the
    new one after it. Signed off at the new PR's head, the merge must check the new PR.

    Sabotage: return the first `/pull/` receipt again — this selects #8 and fails."""
    item = {"pr": None, "branch": "gb/new",
            "evidence": [_opened(8, "gb/old"), _opened(9, "gb/new")]}

    selector = propose_mod.pr_selector(item)
    assert selector.endswith("/pull/9")

    forge = _Forge(draft=True)
    got = _merge(forge, gh, selector=selector)

    assert got.ok and got.commit == MERGE_OID
    assert forge.calls[0][3].endswith("/pull/9"), "viewed the superseded PR"
    assert forge.calls[3][1:3] == ["pr", "merge"] and forge.calls[3][3].endswith("/pull/9")


def test_the_branchs_receipt_wins_even_when_it_is_not_the_latest():
    item = {"branch": "gb/new", "evidence": [_opened(9, "gb/new"), _opened(8, "gb/old")]}

    assert propose_mod.pr_selector(item).endswith("/pull/9")


def test_two_receipts_and_no_branch_selects_the_latest():
    """A signed-off item's `branch` is routinely empty; the newest receipt is the live PR."""
    item = {"branch": "", "evidence": [_opened(8, "gb/old"), _opened(9, "gb/new")]}

    assert propose_mod.pr_selector(item).endswith("/pull/9")


def test_a_branch_with_two_receipts_selects_its_latest_pr():
    """GRPH-1687. After a bounce the drain reuses `gb/w` and opens #9 in place of the closed
    #8, so the branch carries two receipts. The live PR is the later one; a hold that asks
    about #8 waits forever on a PR that will never merge.

    Sabotage: return on the first receipt for the branch again — this selects #8 and fails."""
    item = {"branch": "gb/w", "evidence": [_opened(8, "gb/w"), _opened(9, "gb/w"),
                                           _opened(10, "gb/other")]}

    assert propose_mod.pr_selector(item).endswith("/pull/9")


def test_a_branch_no_receipt_names_falls_back_to_the_latest_receipt():
    item = {"branch": "gb/other", "evidence": [_opened(8, "gb/old"), _opened(9, "gb/new")]}

    assert propose_mod.pr_selector(item).endswith("/pull/9")


# ---- the item's other PR is the reviewed one (GRPH-1219) ------------------------------------

PR_A = "https://github.com/o/r/pull/8"
PR_B = "https://github.com/o/r/pull/9"


class _Forges:
    """A recorded `gh` holding several PRs, keyed by URL, each moved the way `_Forge` moves
    one. `close_ok=False` makes every `pr close` fail."""

    def __init__(self, heads: dict[str, str], *, close_ok=True):
        self.prs = {u: _Forge(draft=False, head=h, url=u) for u, h in heads.items()}
        for u, f in self.prs.items():
            f.pr["number"] = int(u.rsplit("/", 1)[1])
        self.close_ok = close_ok
        self.calls: list[list[str]] = []

    def verbs(self) -> list[str]:
        return [" ".join(c[1:3]) + " #" + c[3].rsplit("/", 1)[-1] for c in self.calls]

    def __call__(self, argv, **kw):
        self.calls.append(argv)
        pr = self.prs[argv[3]]
        if " ".join(argv[1:3]) == "pr close":
            if not self.close_ok:
                return subprocess.CompletedProcess(argv, 1, "", "could not close")
            pr.pr["state"] = "CLOSED"
            return subprocess.CompletedProcess(argv, 0, "", "")
        return pr(argv, **kw)


def _merge_siblings(forges, gh, selector, siblings, green=None):
    gh(forges)
    return propose_mod.merge(REPO, "SA-417", selector, reviewed=REVIEWED,
                             green={REVIEWED} if green is None else green,
                             siblings=siblings)


def test_the_item_pr_receipts_are_every_pull_url_once():
    item = {"pr": PR_B, "evidence": [_opened(8, "gb/old"), _opened(9, "gb/new"),
                                     {"kind": "url", "url": "https://ci/run/1"}]}

    assert propose_mod.pr_receipts(item) == [PR_B, PR_A]


def test_the_sibling_at_the_reviewed_commit_is_merged_instead(gh):
    """Receipts [#8 head MOVED, #9 head REVIEWED], selector picked #8. The sign-off vouches
    for #9; #9 merges, and the receipt says which PR and why.

    Sabotage: drop the sibling lookup in `_merge` — this holds on #8 instead."""
    forges = _Forges({PR_A: MOVED, PR_B: REVIEWED})

    got = _merge_siblings(forges, gh, PR_A, [PR_A, PR_B])

    assert got.ok and got.commit == MERGE_OID, got.reason
    assert got.selector == PR_B and got.url == PR_B
    assert ["pr", "merge", PR_B] == forges.calls[[" ".join(c[1:3]) for c in forges.calls]
                                                 .index("pr merge")][1:4]
    assert not any(c[1:3] == ["pr", "merge"] and c[3] == PR_A for c in forges.calls)
    assert any(c.startswith(f"sibling={PR_B}") and "#8" in c for c in got.checked)


def test_after_the_sibling_merges_the_superseded_pr_is_closed(gh):
    forges = _Forges({PR_A: MOVED, PR_B: REVIEWED})

    got = _merge_siblings(forges, gh, PR_A, [PR_A, PR_B])

    close = [c for c in forges.calls if c[1:3] == ["pr", "close"]]
    assert len(close) == 1 and close[0][3] == PR_A
    assert close[0][close[0].index("--comment") + 1] == "Superseded by #9"
    assert got.closed == ("#8",)


def test_a_failed_close_still_reports_the_merge(gh):
    forges = _Forges({PR_A: MOVED, PR_B: REVIEWED}, close_ok=False)

    got = _merge_siblings(forges, gh, PR_A, [PR_A, PR_B])

    assert got.ok and got.commit == MERGE_OID and got.closed == ()
    assert any(c[1:3] == ["pr", "close"] for c in forges.calls)


def test_no_pr_at_the_reviewed_commit_names_every_pr_and_its_head(gh):
    other = "d" * 40
    forges = _Forges({PR_A: MOVED, PR_B: other})

    got = _merge_siblings(forges, gh, PR_A, [PR_A, PR_B])

    assert not got.ok and not got.skipped
    assert f"#8 head {MOVED[:12]}" in got.reason and f"#9 head {other[:12]}" in got.reason
    assert REVIEWED[:12] in got.reason
    assert not any(c[1:3] in (["pr", "merge"], ["pr", "close"]) for c in forges.calls)


def test_two_prs_at_the_reviewed_commit_is_a_hold_naming_both(gh):
    pr_c = "https://github.com/o/r/pull/10"
    forges = _Forges({PR_A: MOVED, PR_B: REVIEWED, pr_c: REVIEWED})

    got = _merge_siblings(forges, gh, PR_A, [PR_A, PR_B, pr_c])

    assert not got.ok and "2 PRs" in got.reason
    assert "#9 head" in got.reason and "#10 head" in got.reason
    assert not any(c[1:3] == ["pr", "merge"] for c in forges.calls)


def test_a_closed_sibling_at_the_reviewed_commit_is_not_merged(gh):
    forges = _Forges({PR_A: MOVED, PR_B: REVIEWED})
    forges.prs[PR_B].pr["state"] = "CLOSED"

    got = _merge_siblings(forges, gh, PR_A, [PR_A, PR_B])

    assert not got.ok and "#9 head" in got.reason and "(closed)" in got.reason


def test_a_sibling_already_merged_at_the_reviewed_commit_is_recorded(gh):
    """The sibling's `--auto` merge was armed on an earlier tick and has since landed, while
    the selector still picks the stale #8. That is a merge to record, not "the branch moved".

    Sabotage: count only OPEN siblings as hits — this holds with #9 listed as merged."""
    forges = _Forges({PR_A: MOVED, PR_B: REVIEWED})
    forges.prs[PR_B].pr["state"] = "MERGED"
    forges.prs[PR_B].pr["mergeCommit"] = {"oid": MERGE_OID}

    got = _merge_siblings(forges, gh, PR_A, [PR_A, PR_B])

    assert got.ok and got.commit == MERGE_OID, got.reason
    assert got.selector == PR_B and "state=MERGED" in got.checked
    assert not any(c[1:3] == ["pr", "merge"] for c in forges.calls)
    assert got.closed == ("#8",)


def test_a_closed_selection_still_merges_the_sibling_at_the_reviewed_commit(gh):
    forges = _Forges({PR_A: MOVED, PR_B: REVIEWED})
    forges.prs[PR_A].pr["state"] = "CLOSED"

    got = _merge_siblings(forges, gh, PR_A, [PR_A, PR_B])

    assert got.ok and got.selector == PR_B and got.commit == MERGE_OID, got.reason
    assert any(c.startswith(f"sibling={PR_B}") for c in got.checked)
    assert got.closed == ()


def test_the_first_url_is_not_merged_when_the_signed_off_pr_is_the_later_one(gh):
    """GRPH-1577. The item's `pr` is the closed PR on branch A (the first URL the ledger
    stored). Evidence then names the open PR on branch B. Signed off at B's head, the
    merge command targets B.

    Sabotage: return the closed selection without trying siblings — `pr merge` is PR_A,
    or the attempt is skipped, and this fails."""
    item = {
        "pr": PR_A,
        "branch": "gb/b",
        "evidence": [_opened(8, "gb/a"), _opened(9, "gb/b"),
                     _att("fleet.sign_off", REVIEWED, ("independent_review", True)),
                     _att("github-actions", REVIEWED, ("suite_green", True))],
    }
    selector = propose_mod.pr_selector(item)
    siblings = propose_mod.pr_receipts(item)
    assert selector == PR_A, "the stale field is what the merge step has to look past"
    assert siblings[0] == PR_A and PR_B in siblings

    forges = _Forges({PR_A: MOVED, PR_B: REVIEWED})
    forges.prs[PR_A].pr["state"] = "CLOSED"
    forges.prs[PR_A].pr["headRefName"] = "gb/a"
    forges.prs[PR_B].pr["headRefName"] = "gb/b"

    got = _merge_siblings(forges, gh, selector, siblings)

    assert got.ok and got.selector == PR_B and got.commit == MERGE_OID, got.reason
    merges = [c for c in forges.calls if c[1:3] == ["pr", "merge"]]
    assert len(merges) == 1 and merges[0][3] == PR_B
    assert not any(c[1:3] == ["pr", "merge"] and c[3] == PR_A for c in forges.calls)


def test_a_closed_pr_at_the_reviewed_commit_yields_to_the_open_sibling(gh):
    """The closed PR's head IS the signed-off commit, and so is the open sibling's.
    Stopping because the closed head matches leaves the open PR unmerged (GRPH-1577)."""
    forges = _Forges({PR_A: REVIEWED, PR_B: REVIEWED})
    forges.prs[PR_A].pr["state"] = "CLOSED"

    got = _merge_siblings(forges, gh, PR_A, [PR_A, PR_B])

    assert got.ok and got.selector == PR_B, got.reason
    merges = [c for c in forges.calls if c[1:3] == ["pr", "merge"]]
    assert len(merges) == 1 and merges[0][3] == PR_B


def test_a_closed_pr_at_the_reviewed_commit_with_no_matching_sibling_stays_skipped(gh):
    forges = _Forges({PR_A: REVIEWED, PR_B: MOVED})
    forges.prs[PR_A].pr["state"] = "CLOSED"

    got = _merge_siblings(forges, gh, PR_A, [PR_A, PR_B])

    assert got.skipped and not got.ok and "CLOSED, not open" in got.reason
    assert not any(c[1:3] in (["pr", "merge"], ["pr", "close"]) for c in forges.calls)


def test_a_closed_selection_without_a_sibling_at_the_reviewed_commit_stays_skipped(gh):
    forges = _Forges({PR_A: MOVED, PR_B: "d" * 40})
    forges.prs[PR_A].pr["state"] = "CLOSED"

    got = _merge_siblings(forges, gh, PR_A, [PR_A, PR_B])

    assert got.skipped and not got.ok and "CLOSED, not open" in got.reason
    assert not any(c[1:3] in (["pr", "merge"], ["pr", "close"]) for c in forges.calls)


def test_a_right_selection_closes_the_other_open_receipt(gh):
    forges = _Forges({PR_A: MOVED, PR_B: REVIEWED})

    got = _merge_siblings(forges, gh, PR_B, [PR_A, PR_B])

    assert got.ok and got.closed == ("#8",)
    assert not any("sibling=" in c for c in got.checked)


# --- GRPH-869: the receipt must land on the item ----------------------------------------


class _RecordingClient:
    """A client that records observation posts. The supervisor may not call `update_item`."""

    def __init__(self, refuse=False):
        self.refuse = refuse
        self.observations: list[dict] = []

    def call(self, tool, **kwargs):
        return {}

    def post_observation(self, **kwargs):
        if self.refuse:
            from gbfleet.client import ObservationRefused
            raise ObservationRefused("refused")
        self.observations.append(kwargs)
        return {"recorded": True, "item_id": kwargs.get("item_id"), "kind": kwargs.get("kind")}


def test_propose_branch_does_not_open_a_pr_for_a_salvage_subject(
    gh, git_repo, monkeypatch
):
    """GRPH-926: a salvage HEAD is a commit, not a draft PR.

    Sabotage: delete the `is_salvage_subject` return in `propose_branch` and `gh pr create`
    runs with title `WIP: salvaged by gbfleet`.
    """
    from gbfleet.supervisor import Wave, propose_branch
    from gbfleet import propose as propose_mod

    proposed = []
    monkeypatch.setattr(
        propose_mod, "subject",
        lambda *a, **kw: "WIP: salvaged by gbfleet (cursor-agent) items=GRPH-1")
    monkeypatch.setattr(
        propose_mod, "propose",
        lambda *a, **kw: proposed.append("create") or propose_mod.Proposed(
            branch="gb/w-1", ok=True, url="https://github.com/o/r/pull/99"))

    wave = Wave()
    client = _RecordingClient()
    propose_branch(wave, git_repo, "gb/w-1", ["GRPH-1"], client=client)
    assert proposed == [], "gh pr create ran for a salvage subject"
    assert wave.proposed["gb/w-1"].skipped
    assert client.observations, "item was not named"
    obs = client.observations[0]
    assert obs["kind"] == "salvage" and obs["item_id"] == "GRPH-1"
    assert obs["branch"] == "gb/w-1"
    assert "url" not in obs


def test_propose_branch_records_the_pr_url_on_the_item(gh, git_repo, monkeypatch):
    """A successful draft PR posts `pr_opened` with the url. The server composes the receipt.

    Sabotage: pass `client=None` → no receipt lands. Pass a client whose
    `post_observation` raises → the failure is recorded in `wave.failures`.
    """
    from gbfleet.supervisor import Wave, propose_branch
    from gbfleet import propose as propose_mod

    proposed = propose_mod.Proposed(branch="gb/wave-1", ok=True, url="https://github.com/o/r/pull/42")
    monkeypatch.setattr(propose_mod, "subject", lambda *a, **kw: "title")
    monkeypatch.setattr(propose_mod, "describe", lambda *a, **kw: ("title", "body"))
    monkeypatch.setattr(propose_mod, "propose", lambda *a, **kw: proposed)

    wave = Wave()
    client = _RecordingClient()
    propose_branch(wave, git_repo, "gb/wave-1", ["GRPH-1"], client=client)
    assert len(client.observations) == 1, client.observations
    assert client.observations[0]["item_id"] == "GRPH-1"
    assert client.observations[0]["kind"] == "pr_opened"
    assert client.observations[0]["branch"] == "gb/wave-1"
    assert client.observations[0]["url"] == "https://github.com/o/r/pull/42"


def test_propose_branch_with_no_client_opens_the_pr_but_records_nothing(gh, git_repo, monkeypatch):
    """`client=None` is the _reap_all bug: the PR opens, the receipt never lands.

    This pins the CALL — if `_reap_all` passes `client=None` to `_publish`, this test
    documents the consequence: the item has no URL receipt and a reviewer looking at
    the ledger sees nothing.
    """
    from gbfleet.supervisor import Wave, propose_branch
    from gbfleet import propose as propose_mod

    proposed = propose_mod.Proposed(branch="gb/w-1", ok=True, url="https://github.com/o/r/pull/42")
    monkeypatch.setattr(propose_mod, "subject", lambda *a, **kw: "title")
    monkeypatch.setattr(propose_mod, "describe", lambda *a, **kw: ("title", "body"))
    monkeypatch.setattr(propose_mod, "propose", lambda *a, **kw: proposed)

    wave = Wave()
    propose_branch(wave, git_repo, "gb/w-1", ["GRPH-1"], client=None)
    # PR was proposed (it's in wave.proposed), but no client call was made.
    assert "gb/w-1" in wave.proposed


def test_propose_branch_records_a_refused_client_as_a_failure(gh, git_repo, monkeypatch):
    """A client that raises NotPermitted records the failure, does not break the wave."""
    from gbfleet.supervisor import Wave, propose_branch
    from gbfleet import propose as propose_mod

    proposed = propose_mod.Proposed(branch="gb/w-1", ok=True, url="https://github.com/o/r/pull/42")
    monkeypatch.setattr(propose_mod, "subject", lambda *a, **kw: "title")
    monkeypatch.setattr(propose_mod, "describe", lambda *a, **kw: ("title", "body"))
    monkeypatch.setattr(propose_mod, "propose", lambda *a, **kw: proposed)

    wave = Wave()
    client = _RecordingClient(refuse=True)
    propose_branch(wave, git_repo, "gb/w-1", ["GRPH-1"], client=client)
    assert wave.failures, "a refused write should be recorded"
    assert any("not recorded" in f for f in wave.failures), wave.failures


# ---- an abbreviated sign-off names the same commit (2026-09-23) --------------------------------

def test_an_abbreviated_reviewed_commit_that_prefixes_the_head_merges(gh):
    """A reviewer writes `git rev-parse --short`; the forge reports 40 characters. The first
    real wave under `--merge` was refused on exactly this: "PR head d565a6835398 is not the
    reviewed commit d565a683". Same commit. CI attests the full id, so that side must match
    the abbreviation too.

    Sabotage: put `!=` back; this fails with the sentence above."""
    forge = _Forge(draft=True)

    got = _merge(forge, gh, reviewed=REVIEWED[:8], green={REVIEWED})

    assert got.ok, got.reason
    assert "head=reviewed" in got.checked


def test_an_abbreviation_of_a_different_commit_is_still_refused(gh):
    forge = _Forge(draft=True, head=MOVED)

    got = _merge(forge, gh, reviewed=REVIEWED[:8])

    assert not got.ok and "reviewed commit" in got.reason
    assert forge.verbs() == ["pr view"]


def test_a_fragment_too_short_to_name_a_commit_never_matches(gh):
    """`same_commit` must not become "starts with the same letter". Below git's own
    abbreviation floor a prefix names many commits, and a check that exists to refuse the
    wrong commit cannot accept it."""
    forge = _Forge(draft=True)

    got = _merge(forge, gh, reviewed=REVIEWED[:5])

    assert not got.ok and "reviewed commit" in got.reason
    assert forge.verbs() == ["pr view"]
    assert not propose_mod.same_commit("", REVIEWED)
    assert not propose_mod.same_commit(REVIEWED, "")
    assert not propose_mod.same_commit("zzzzzzzz", "zzzzzzzz")  # not hex, not a commit


# ---- a merge into the release ref needs scans_clean on the actual head (GRPH-P57 D6) ---------
#
# The release ref and the verdicts are passed in, the same way `green` is. Nothing here
# reads Stack or calls `scan_status`; a verdict is `ScanVerdict(commit, passed, detail)` in
# the order the ledger returned it.

OLDER = "d" * 40


def _scan(commit, passed, detail=""):
    return propose_mod.ScanVerdict(commit=commit, passed=passed, detail=detail)


def _release_merge(forge, gh, *, release="main", scans=(), reviewed=REVIEWED, green=None):
    gh(forge)
    return propose_mod.merge(REPO, "SA-417", "gb/w-1", reviewed=reviewed,
                             green={REVIEWED} if green is None else green,
                             release=release, scans=list(scans))


def test_an_unset_release_ref_consults_no_scans_and_says_so(gh):
    """AC 12. Unset is the rule not existing — a refusing failed verdict on the head is
    not even read.

    Sabotage: treat an unset ref as `main`, and this fixture (base `main`, failed scan)
    starts refusing."""
    forge = _Forge(draft=False, base="main")

    got = _release_merge(forge, gh, release="", scans=[_scan(REVIEWED, False, "findings")])

    assert got.ok
    assert got.release == "release ref unset, scans_clean not required"
    assert not any("scans_clean" in c for c in got.checked)


def test_the_release_ref_without_a_pass_on_the_head_is_refused(gh):
    """AC 13, the refusal. Sign-off and suite_green on the head are not enough."""
    forge = _Forge(draft=False, base="main")

    got = _release_merge(forge, gh, scans=())

    assert not got.ok and not got.skipped and not got.pending
    assert got.reason == f"CI has not attested scans_clean on {REVIEWED[:12]} (release ref main)"
    assert got.release == "release ref main (project setting)"
    assert "pr merge" not in forge.verbs()
    assert "ci=suite_green" in got.checked, "the earlier preconditions must still read as held"


def test_the_release_ref_with_a_pass_on_the_head_merges(gh):
    """AC 13, the pass — still requiring sign-off and suite_green."""
    forge = _Forge(draft=False, base="main")

    got = _release_merge(forge, gh, scans=[_scan(REVIEWED, True)])

    assert got.ok and "scans_clean=head" in got.checked
    assert got.release == "release ref main (project setting)"


def test_a_scan_pass_does_not_stand_in_for_suite_green(gh):
    forge = _Forge(draft=False, base="main")

    got = _release_merge(forge, gh, scans=[_scan(REVIEWED, True)], green=set())

    assert not got.ok and "suite_green" in got.reason


def test_another_base_merges_on_sign_off_and_suite_green_alone(gh):
    """AC 13, the other ref. A failed scan on the head of a feature PR does not hold it."""
    forge = _Forge(draft=False, base="integration")

    got = _release_merge(forge, gh, scans=[_scan(REVIEWED, False, "failed check bandit fleet/")])

    assert got.ok
    assert got.release == "release ref main (project setting)", "every line names the ref"


def test_a_base_the_forge_did_not_name_is_not_an_exemption(gh):
    forge = _Forge(draft=False, base="")

    got = _release_merge(forge, gh, scans=())

    assert not got.ok and "CI has not attested scans_clean" in got.reason


def test_a_main_merged_head_still_needs_scans_clean_on_the_new_head(gh, git_repo: Path):
    """AC 14. A paths-unchanged head still needs scans_clean on that head. suite_green
    is on the same head: the reviewed commit is not the tree being merged.

    Sabotage: check scans_clean against `reviewed`, and the old pass merges this head."""
    (git_repo / "item.py").write_text("mine\n", encoding="utf-8")
    subprocess.run(["git", "add", "item.py"], cwd=git_repo, check=True)
    subprocess.run(["git", "commit", "-qm", "item"], cwd=git_repo, check=True)
    reviewed = subprocess.run(["git", "rev-parse", "HEAD"], cwd=git_repo,
                              capture_output=True, text=True, check=True).stdout.strip()
    (git_repo / "other.py").write_text("from-main\n", encoding="utf-8")
    subprocess.run(["git", "add", "other.py"], cwd=git_repo, check=True)
    subprocess.run(["git", "commit", "-qm", "main moved"], cwd=git_repo, check=True)
    head = subprocess.run(["git", "rev-parse", "HEAD"], cwd=git_repo,
                          capture_output=True, text=True, check=True).stdout.strip()

    forge = _Forge(draft=False, head=head, base="main")
    gh(_only_gh(forge))
    held = propose_mod.merge(git_repo, "SA-417", "gb/w-1", reviewed=reviewed,
                             green={head}, paths=["item.py"], release="main",
                             scans=[_scan(reviewed, True)])

    assert not held.ok and "paths-unchanged" in held.checked
    assert held.reason == (f"CI has not attested scans_clean on {head[:12]} (release ref main)"
                           f"; latest pass names {reviewed[:12]}")
    assert "pr merge" not in forge.verbs()

    forge = _Forge(draft=False, head=head, base="main")
    gh(_only_gh(forge))
    got = propose_mod.merge(git_repo, "SA-417", "gb/w-1", reviewed=reviewed,
                            green={head}, paths=["item.py"], release="main",
                            scans=[_scan(reviewed, True), _scan(head, True)])

    assert got.ok and "scans_clean=head" in got.checked


def test_fail_then_pass_on_one_head_proceeds(gh):
    """AC 15. A rerun after a transient failure unblocks the merge.

    Sabotage: take the first verdict for the head, and this refuses."""
    forge = _Forge(draft=False, base="main")

    got = _release_merge(forge, gh, scans=[_scan(REVIEWED, False, "never-run pip-audit backend/"),
                                           _scan(REVIEWED, True)])

    assert got.ok


def test_pass_then_fail_on_one_head_refuses_with_the_failure(gh):
    """AC 15. The latest verdict for the head wins, so a later failure is not outvoted.

    Sabotage: union the passes (`attested_predicates`' shape), and this merges."""
    forge = _Forge(draft=False, base="main")

    got = _release_merge(forge, gh, scans=[_scan(REVIEWED, True),
                                           _scan(REVIEWED, False, "failed check bandit fleet/")])

    assert not got.ok
    assert got.reason == (f"scans_clean failed on {REVIEWED[:12]} (release ref main): "
                          "failed check bandit fleet/")


def test_an_older_commit_neither_passes_nor_blocks_the_head(gh):
    """AC 15. Keyed strictly by commit."""
    forge = _Forge(draft=False, base="main")
    blocked = _release_merge(forge, gh, scans=[_scan(OLDER, True)])
    assert not blocked.ok and "CI has not attested" in blocked.reason

    forge = _Forge(draft=False, base="main")
    got = _release_merge(forge, gh, scans=[_scan(REVIEWED, True), _scan(OLDER, False, "x")])
    assert got.ok


def test_ledger_order_wins_over_runner_timestamps():
    """AC 15. The order is the order the ledger returned the evidence; a runner timestamp
    inside the receipt is never read.

    Sabotage: sort by `ran_at`, and the skewed runner's older pass reads as the latest."""
    item = {"evidence": [
        dict(_att("github-actions", REVIEWED, ("scans_clean", False)), ran_at="2026-10-25T12:00:00Z"),
        dict(_att("github-actions", REVIEWED, ("scans_clean", True)), ran_at="2026-10-25T09:00:00Z"),
        dict(_att("github-actions", MOVED, ("scans_clean", True)), ran_at="2026-10-25T08:00:00Z"),
        dict(_att("github-actions", MOVED, ("scans_clean", False)), ran_at="2026-10-24T00:00:00Z"),
    ]}

    got = propose_mod.scans_clean_verdicts(item)

    assert [(v.commit, v.passed) for v in got] == [
        (REVIEWED, False), (REVIEWED, True), (MOVED, True), (MOVED, False)]
    assert propose_mod._scans_refusal(REVIEWED, "main", got) == ""
    assert propose_mod._scans_refusal(MOVED, "main", got).startswith("scans_clean failed on")


def test_verdicts_read_only_the_scans_clean_predicate():
    """Unlike `green_commits`, a receipt's other predicates do not decide the scan — and a
    receipt with no scans_clean predicate contributes nothing."""
    item = {"evidence": [
        _att("github-actions", REVIEWED, ("suite_green", False), ("scans_clean", True)),
        _att("github-actions", MOVED, ("suite_green", True)),
        {"kind": "note", "detail": "scans_clean passed", "commit": OLDER},
        {"kind": "attestation", "adapter": "github-actions", "commit": OLDER,
         "predicates": [{"name": "scans_clean", "passed": "true"}]},
    ]}

    got = propose_mod.scans_clean_verdicts(item)

    assert [(v.commit, v.passed) for v in got] == [(REVIEWED, True), (OLDER, False)], \
        "a string 'true' is not a pass"


def test_the_two_refusals_are_different_strings(gh):
    """AC 16. "Run CI" and "fix the code" read differently, and neither posts to the PR."""
    forge = _Forge(draft=False, base="main")
    missing = _release_merge(forge, gh, scans=[_scan(OLDER, True)])
    forge2 = _Forge(draft=False, base="main")
    failed = _release_merge(forge2, gh, scans=[_scan(REVIEWED, False, "stale semgrep web/")])

    assert missing.reason == (f"CI has not attested scans_clean on {REVIEWED[:12]} "
                              f"(release ref main); latest pass names {OLDER[:12]}")
    assert failed.reason == (f"scans_clean failed on {REVIEWED[:12]} (release ref main): "
                             "stale semgrep web/")
    assert missing.reason != failed.reason
    for f in (forge, forge2):
        assert f.verbs() == ["pr view"], "a refusal touched the PR"


def test_a_forge_block_is_still_skipped_after_a_clean_scan(gh):
    """AC 17. A passing scans_clean does not go around branch protection."""
    forge = _Forge(draft=False, base="main", status="BLOCKED")

    got = _release_merge(forge, gh, scans=[_scan(REVIEWED, True)])

    assert got.skipped and not got.ok and "branch protection" in got.reason
    assert "pr merge" not in forge.verbs()
    assert got.release == "release ref main (project setting)"


def test_the_release_ref_is_read_only_from_a_project_setting():
    """GRPH-1109's `{ref, source}`. Only `project` names a ref; nothing infers `main`."""
    assert propose_mod.release_ref({"release_ref": {"ref": "main", "source": "project"}}) == "main"
    assert propose_mod.release_ref({"release_ref": {"ref": None, "source": "unmeasured"}}) == ""
    assert propose_mod.release_ref({"release_ref": {"ref": None, "source": "unknown"}}) == ""
    assert propose_mod.release_ref({"agents": []}) == "", "a server without the field is unset"
    assert propose_mod.release_ref(None) == ""


def test_a_merge_of_a_repo_with_no_versions_directory_records_heads_none(gh, git_repo: Path):
    """GRPH-1423. A repo with no `backend/alembic/versions` has zero heads; that is `none`,
    not `1` — a check that looked at nothing must not read as a pass.

    Sabotage: go back to appending `alembic-heads=1` whenever heads is not None.
    """
    for ref in ("refs/remotes/origin/main",):
        subprocess.run(["git", "update-ref", ref, "HEAD"], cwd=git_repo, check=True)
    subprocess.run(["git", "symbolic-ref", "refs/remotes/origin/HEAD", "refs/remotes/origin/main"],
                   cwd=git_repo, check=True)
    (git_repo / "item.py").write_text("mine\n", encoding="utf-8")
    subprocess.run(["git", "add", "item.py"], cwd=git_repo, check=True)
    subprocess.run(["git", "commit", "-qm", "item"], cwd=git_repo, check=True)
    head = subprocess.run(["git", "rev-parse", "HEAD"], cwd=git_repo,
                          capture_output=True, text=True, check=True).stdout.strip()
    forge = _Forge(draft=False, head=head)
    gh(_only_gh(forge))
    got = propose_mod.merge(git_repo, "SA-417", "gb/w-1", reviewed=head, green={head})

    assert got.ok and got.commit == MERGE_OID
    assert "alembic-heads=none" in got.checked
    assert "alembic-heads=1" not in got.checked


# ---- GRPH-1920: a forge transient on `gh pr ready` is a hold, not a refusal ----------------

def test_forge_transient_names_github_failures_and_not_refusals():
    transient = [
        "GraphQL: Something went wrong while executing your query. Please include "
        "`E04A:199DC2:1959BEE:4FFF9CF:6B05C41E` when reporting this issue.",
        "HTTP 502: Bad Gateway (https://api.github.com/graphql)",
        "HTTP 503 (https://api.github.com/graphql)",
        "Post \"https://api.github.com/graphql\": net/http: TLS handshake timeout",
        "read tcp 10.0.0.1:5000->140.82.112.6:443: read: connection reset by peer",
    ]
    terminal = [
        "HTTP 403: Resource not accessible by integration (https://api.github.com/graphql)",
        "GraphQL: Pull request Pull request is in clean status (markPullRequestReadyForReview)",
        "could not mark ready",
        "HTTP 404: Not Found",
        "",
    ]
    assert all(propose_mod.forge_transient(t) for t in transient)
    assert not any(propose_mod.forge_transient(t) for t in terminal)


class _ReadyBlip(_Forge):
    def __call__(self, argv, **kw):
        if " ".join(argv[1:3]) == "pr ready":
            self.calls.append(argv)
            return subprocess.CompletedProcess(
                argv, 1, "", "GraphQL: Something went wrong while executing your query.")
        return super().__call__(argv, **kw)


def test_a_graphql_blip_on_pr_ready_is_not_final(gh):
    got = _merge(_ReadyBlip(draft=True), gh)

    assert not got.ok and not got.skipped and not got.final
    assert got.reason.startswith("gh pr ready hit a forge transient")
    assert "gh pr ready failed" not in got.reason


# ---- GRPH-2221: a reused branch name is not the old branch ---------------------------------

_REAL_RUN = subprocess.run


class _GhOverGit(_Gh):
    """`_Gh` for `gh`, the real `git` for `git` — the ancestry question is asked of a repo."""

    def __call__(self, argv, cwd=None, capture_output=True, text=True, timeout=None, **kw):
        if argv[0] == "git":
            return _REAL_RUN(argv, cwd=cwd, capture_output=capture_output, text=text,
                             timeout=timeout, **kw)
        return super().__call__(argv, cwd=cwd, capture_output=capture_output, text=text,
                                timeout=timeout, **kw)


def _git(repo: Path, *args: str) -> str:
    return _REAL_RUN(["git", "-c", "commit.gpgsign=false", *args], cwd=str(repo),
                     capture_output=True, text=True, check=True).stdout.strip()


@pytest.fixture()
def wave_repo(tmp_path):
    """A repo whose `gb/wave-21` has two commits; returns (repo, first, head)."""
    repo = tmp_path / "r"
    repo.mkdir()
    _git(repo, "init", "-q", "-b", "main")
    _git(repo, "config", "user.email", "t@example.com")
    _git(repo, "config", "user.name", "t")
    _git(repo, "commit", "-q", "--allow-empty", "-m", "base")
    _git(repo, "checkout", "-q", "-b", "gb/wave-21")
    _git(repo, "commit", "-q", "--allow-empty", "-m", "first")
    first = _git(repo, "rev-parse", "HEAD")
    _git(repo, "commit", "-q", "--allow-empty", "-m", "second")
    return repo, first, _git(repo, "rev-parse", "HEAD")


UNRELATED = "0123456789abcdef0123456789abcdef01234567"


@pytest.mark.parametrize("with_head", [False, True])
def test_a_merged_pr_from_an_earlier_branch_of_the_same_name_is_not_reused(
        gh, wave_repo, with_head):
    """GRPH-2221. #952 merged in October from an older `gb/wave-21`; the new `gb/wave-21`
    got no PR, so CI never ran. Sabotage: drop the ancestry check — this skips as merged."""
    repo, _, head = wave_repo
    fake = gh(_GhOverGit(listed=[{
        "url": "https://github.com/o/r/pull/952", "state": "MERGED", "number": 952,
        "headRefOid": UNRELATED,
    }]))

    got = propose_mod.propose(repo, "gb/wave-21", "origin/main", title="t", body="b",
                              head=head if with_head else "")

    assert got.ok and got.url.endswith("/pull/7"), got.reason
    assert any(c[1:3] == ["pr", "create"] for c in fake.calls), "reused an unrelated PR"


def test_a_closed_pr_from_an_earlier_branch_of_the_same_name_is_not_reopened(gh, wave_repo):
    repo, _, _ = wave_repo
    fake = gh(_GhOverGit(listed=[{
        "url": "https://github.com/o/r/pull/952", "state": "CLOSED", "number": 952,
        "headRefOid": UNRELATED,
    }]))

    got = propose_mod.propose(repo, "gb/wave-21", "origin/main", title="t", body="b")

    assert got.ok and got.url.endswith("/pull/7"), got.reason
    assert not any(c[1:3] == ["pr", "reopen"] for c in fake.calls), "reopened #952"


def test_a_closed_pr_whose_head_is_in_this_history_is_still_reopened(gh, wave_repo):
    """GRPH-1031 still holds: a bounced item's own closed PR, whose head the branch has
    since moved past, is this branch's PR — reopen it, do not open a sibling."""
    repo, first, _ = wave_repo
    fake = gh(_GhOverGit(listed=[{
        "url": "https://github.com/o/r/pull/3", "state": "CLOSED", "number": 3,
        "headRefOid": first,
    }]))

    got = propose_mod.propose(repo, "gb/wave-21", "origin/main", title="t", body="b")

    assert got.ok and "reopened existing PR #3" in got.reason
    assert not any(c[1:3] == ["pr", "create"] for c in fake.calls), "opened a sibling"


def test_a_merged_pr_whose_head_is_this_head_is_not_given_a_sibling(gh, wave_repo):
    repo, _, head = wave_repo
    fake = gh(_GhOverGit(listed=[{
        "url": "https://github.com/o/r/pull/3", "state": "MERGED", "number": 3,
        "headRefOid": head,
    }]))

    got = propose_mod.propose(repo, "gb/wave-21", "origin/main", title="t", body="b")

    assert got.skipped and "already merged as PR #3" in got.reason
    assert not any(c[1:3] == ["pr", "create"] for c in fake.calls), "opened a sibling"


def test_an_unrelated_old_pr_does_not_hide_this_branchs_own_closed_pr(gh, wave_repo):
    repo, first, _ = wave_repo
    gh(_GhOverGit(listed=[
        {"url": "https://github.com/o/r/pull/952", "state": "CLOSED", "number": 952,
         "headRefOid": UNRELATED},
        {"url": "https://github.com/o/r/pull/3", "state": "CLOSED", "number": 3,
         "headRefOid": first},
    ]))

    got = propose_mod.propose(repo, "gb/wave-21", "origin/main", title="t", body="b")

    assert got.ok and got.url.endswith("/pull/3"), got.reason


# ---- GRPH-2239: the old PR is this branch's only when its head is on this line of work -----

class _GhCompare(_GhOverGit):
    """`_GhOverGit` that also answers the forge's compare endpoint with `status`
    (None: the call fails, as for a commit the forge no longer has)."""

    def __init__(self, *, status=None, **kw):
        super().__init__(**kw)
        self.status = status

    def __call__(self, argv, cwd=None, capture_output=True, text=True, timeout=None, **kw):
        if argv[0] == "gh" and argv[1:2] == ["api"] and "/compare/" in argv[2]:
            self.calls.append(argv)
            if self.status is None:
                return subprocess.CompletedProcess(argv, 1, "", "HTTP 404: Not Found")
            return subprocess.CompletedProcess(argv, 0, f"{self.status}\n", "")
        return super().__call__(argv, cwd=cwd, capture_output=capture_output, text=text,
                                timeout=timeout, **kw)


OLD_HEAD = "8ffdb5f3" + "1" * 32   # #1863's head: on the forge, not in this clone
NEW_HEAD = "5bed6f28" + "2" * 32   # the child's push: on the forge, not in this clone


@pytest.mark.parametrize("status", ["diverged", None])
def test_a_reused_name_whose_head_is_not_in_this_clone_still_gets_a_pr(gh, wave_repo, status):
    """GRPH-2239. `gb/line-2` came back after the prune; #1863 merged from the old one. The
    new head was not readable here, so the ancestry check had no history and the old
    merged PR was taken as this branch's: no PR for 5bed6f28, no CI, 90 minutes in review.
    The forge answers the ancestry question; when it cannot either, a known head that is not
    the old PR's head is not that PR's. Sabotage: restore the name-only match — this skips
    as "already merged"."""
    repo, _, _ = wave_repo
    fake = gh(_GhCompare(status=status, listed=[{
        "url": "https://github.com/o/r/pull/1863", "state": "MERGED", "number": 1863,
        "headRefOid": OLD_HEAD,
    }]))

    got = propose_mod.propose(repo, "gb/line-2", "origin/main", title="t", body="b",
                              head=NEW_HEAD)

    assert got.ok and got.url.endswith("/pull/7"), got.reason
    assert any(c[1:3] == ["pr", "create"] for c in fake.calls), "reused #1863"


def test_a_reused_name_with_a_closed_pr_on_an_unrelated_head_is_not_reopened(gh, wave_repo):
    repo, _, _ = wave_repo
    fake = gh(_GhCompare(status="diverged", listed=[{
        "url": "https://github.com/o/r/pull/1863", "state": "CLOSED", "number": 1863,
        "headRefOid": OLD_HEAD,
    }]))

    got = propose_mod.propose(repo, "gb/line-2", "origin/main", title="t", body="b",
                              head=NEW_HEAD)

    assert got.ok and got.url.endswith("/pull/7"), got.reason
    assert not any(c[1:3] == ["pr", "reopen"] for c in fake.calls), "reopened #1863"
    assert any(c[1:3] == ["pr", "create"] for c in fake.calls)


def test_the_forge_saying_the_old_head_is_an_ancestor_keeps_this_branchs_closed_pr(
        gh, wave_repo):
    """GRPH-1031 through the forge: a bounced item's own closed PR whose head the branch has
    moved past is reopened, even when this clone cannot read the new head."""
    repo, _, _ = wave_repo
    fake = gh(_GhCompare(status="ahead", listed=[{
        "url": "https://github.com/o/r/pull/3", "state": "CLOSED", "number": 3,
        "headRefOid": OLD_HEAD,
    }]))

    got = propose_mod.propose(repo, "gb/line-2", "origin/main", title="t", body="b",
                              head=NEW_HEAD)

    assert got.ok and "reopened existing PR #3" in got.reason
    assert not any(c[1:3] == ["pr", "create"] for c in fake.calls), "opened a sibling"


def test_an_old_head_the_base_already_carries_is_not_this_branchs_pr(gh, tmp_path):
    """An old `gb/line-2` merged with a merge commit is an ancestor of every branch cut
    from the base since. That is the trunk, not this branch's line of work: open a PR.
    Sabotage: drop the base check — this skips as "already merged"."""
    repo = tmp_path / "r"
    repo.mkdir()
    _git(repo, "init", "-q", "-b", "main")
    _git(repo, "config", "user.email", "t@example.com")
    _git(repo, "config", "user.name", "t")
    _git(repo, "commit", "-q", "--allow-empty", "-m", "base")
    _git(repo, "checkout", "-q", "-b", "old")
    _git(repo, "commit", "-q", "--allow-empty", "-m", "old line-2 work")
    old = _git(repo, "rev-parse", "HEAD")
    _git(repo, "checkout", "-q", "main")
    _git(repo, "merge", "-q", "--no-ff", "-m", "Merge #1863", "old")
    _git(repo, "checkout", "-q", "-b", "gb/line-2")
    _git(repo, "commit", "-q", "--allow-empty", "-m", "new line-2 work")
    head = _git(repo, "rev-parse", "HEAD")
    fake = gh(_GhOverGit(listed=[{
        "url": "https://github.com/o/r/pull/1863", "state": "MERGED", "number": 1863,
        "headRefOid": old,
    }]))

    got = propose_mod.propose(repo, "gb/line-2", "main", title="t", body="b", head=head)

    assert got.ok and got.url.endswith("/pull/7"), got.reason
    assert any(c[1:3] == ["pr", "create"] for c in fake.calls), "reused #1863"


# ---- GRPH-3727: the merge check applies the generated-file rule the hold applies ------------

class _RuleClient:
    """Answers `get_rule_toggles` with `build.generated_files` naming `paths`."""

    def __init__(self, paths):
        self.paths = list(paths)

    def call(self, tool, **kw):
        if tool == "get_item_details":
            return {"id": kw["id"], "touchpoints": list(_PATHS)}
        assert tool == "get_rule_toggles", tool
        return {"toggles": [{"rule_id": "build.generated_files",
                             "params": {"value": {"paths": self.paths}}}]}


_PATHS = ["backend/app/x.py"]


def _merge_with_rules(gh, files, client, *, paths=_PATHS):
    forge = _Forge(draft=False, files=files)
    gh(forge)
    return forge, propose_mod.merge(
        REPO, "GRPH-A", "gb/w-1", reviewed=REVIEWED, green={REVIEWED},
        paths=paths, covering=(), client=client)


def test_a_generated_file_outside_touchpoints_merges_and_is_named(gh):
    """GRPH-3720's AGENTS.md: rewritten by the generator, outside the item's touchpoints.

    Sabotage: drop the `split_generated` call from `_outside_files` and this is refused."""
    forge, got = _merge_with_rules(
        gh, _PATHS + ["AGENTS.md"], _RuleClient(["AGENTS.md"]))

    assert got.ok and got.commit == MERGE_OID, got.reason
    assert got.generated == ("AGENTS.md",)
    assert any("AGENTS.md" in c for c in got.checked)
    assert "pr merge" in forge.verbs()


def test_an_undeclared_file_not_on_the_generated_list_is_still_refused_naming_only_it(gh):
    """The refusal names the stray file and not the allowed generated one."""
    _forge, got = _merge_with_rules(
        gh, _PATHS + ["AGENTS.md", "notes/stray.py"], _RuleClient(["AGENTS.md"]))

    assert not got.ok and not got.commit
    assert "notes/stray.py" in got.reason
    assert "AGENTS.md" not in got.reason
    assert got.generated == ("AGENTS.md",)


def test_a_projects_own_generated_list_replaces_the_built_in_one_in_both_checks(
        gh, monkeypatch):
    """A custom list allows its path in the merge and still holds AGENTS.md; the PR-time hold
    partitions the same files the same way (`supervisor.split_generated`)."""
    from gbfleet import observe, supervisor as sup

    client = _RuleClient(["client/generated/**"])
    changed = _PATHS + ["client/generated/api.ts", "AGENTS.md"]
    _forge, got = _merge_with_rules(gh, changed, client)

    assert not got.ok and "AGENTS.md" in got.reason
    assert "client/generated/api.ts" not in got.reason
    assert got.generated == ("client/generated/api.ts",)

    seen = []
    monkeypatch.setattr(observe, "emit", lambda event, **f: seen.append((event, f)))
    wave = sup.Wave()
    wave.touched["gb/w-1"] = changed
    child = type("Child", (), {"branch": "gb/w-1", "held_items": ["GRPH-A"]})()
    sup._note_touchpoints(wave, child, client)
    assert wave.undeclared == {"gb/w-1": ["AGENTS.md"]}
    details = [f["detail"] for e, f in seen if e == "generated_files_allowed"]
    assert details == ["client/generated/api.ts"]


# ---- GRPH-3730: a malformed rollup row is not a pass ----------------------------------------

_ROLLUP_HEAD = "abcdef1234567890"
_ACTIONS_PASS = {
    "name": "fleet-tests", "workflowName": "CI", "status": "COMPLETED",
    "conclusion": "SUCCESS",
}
_ACTIONS_FAIL = {
    "name": "fleet-tests", "workflowName": "CI", "status": "COMPLETED",
    "conclusion": "FAILURE",
}
_ACTIONS_RUNNING = {
    "name": "fleet-tests", "workflowName": "CI", "status": "IN_PROGRESS",
    "conclusion": "",
}


def _rollup(monkeypatch, rows):
    monkeypatch.setattr(propose_mod, "find", lambda: "/usr/bin/gh")
    body = json.dumps({
        "headRefOid": _ROLLUP_HEAD,
        "baseRefName": "main",
        "statusCheckRollup": rows,
    })

    def fake(repo, branch, fields, timeout=60.0):
        return subprocess.CompletedProcess(["gh"], 0, body, "")

    monkeypatch.setattr(propose_mod, "_pr_view", fake)


def test_a_rollup_of_only_malformed_rows_is_unknown(monkeypatch):
    """No row is a dict means no check was read. Green there is an absence read as a pass.

    Sabotage: restore `continue` without recording the malformed row and this returns green.
    """
    _rollup(monkeypatch, ["x", None])

    assert propose_mod.ci_rollup(REPO, "gb/w-1") == ("unknown", _ROLLUP_HEAD, "")


def test_a_passing_check_beside_a_malformed_row_is_unknown(monkeypatch):
    _rollup(monkeypatch, [_ACTIONS_PASS, "x"])

    assert propose_mod.ci_rollup(REPO, "gb/w-1") == ("unknown", _ROLLUP_HEAD, "")


def test_a_failed_actions_job_beside_a_malformed_row_is_still_red(monkeypatch):
    """A readable Actions failure beside a malformed row still bounces the row."""
    _rollup(monkeypatch, [_ACTIONS_FAIL, None])

    assert propose_mod.ci_rollup(REPO, "gb/w-1") == (
        "red", _ROLLUP_HEAD, "fleet-tests")


def test_well_formed_rollups_keep_their_states(monkeypatch):
    _rollup(monkeypatch, [_ACTIONS_PASS])
    assert propose_mod.ci_rollup(REPO, "gb/w-1") == ("green", _ROLLUP_HEAD, "")

    _rollup(monkeypatch, [_ACTIONS_RUNNING])
    assert propose_mod.ci_rollup(REPO, "gb/w-1") == ("pending", _ROLLUP_HEAD, "")

    _rollup(monkeypatch, [_ACTIONS_FAIL])
    assert propose_mod.ci_rollup(REPO, "gb/w-1") == (
        "red", _ROLLUP_HEAD, "fleet-tests")
