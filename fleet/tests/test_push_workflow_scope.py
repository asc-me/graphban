"""A push refused for the token's missing `workflow` scope blocks the item (GRPH-2824).

GRPH-2822's whole deliverable was an edit to `.github/workflows/ci.yml`. GitHub refused the
push, the stored reason was cut before the cause, `gh pr create` ran on the unpushed branch
and the item went back to its builder. The token refuses every such push, so a person acts.
"""
from __future__ import annotations

import subprocess
from pathlib import Path

import pytest

from gbfleet import doctor, propose, supervisor, until_merge
from gbfleet import worktree as wt
from gbfleet.client import NotPermitted
from gbfleet.supervisor import blocker_left_alone

BRANCH = "gb/line-56d5b834de2faf0750f0df496cc867e8-11"
CAUSE = ("refusing to allow a Personal Access Token to create or update workflow "
         "`.github/workflows/ci.yml` without `workflow` scope")
#: GRPH-2822's refusal, with a credential in the URL that must not reach the item.
STDERR = (f"To https://x-access-token:SECRET@github.com/asc-me/graphban.git\n"
          f" ! [remote rejected] {BRANCH} -> {BRANCH} ({CAUSE})\n"
          "error: failed to push some refs to "
          "'https://x-access-token:SECRET@github.com/asc-me/graphban.git'")
GIT_ERROR = (f"git push -q origin {BRANCH}:{BRANCH} failed in /home/alex/drain/graphban (1): "
             + STDERR)


class _Planner:
    allowed = frozenset({"update_item", "search_items"})

    def __init__(self, *, refuse: bool = False, review=("GRPH-1",)):
        self.refuse = refuse
        self.review = review
        self.calls: list[tuple[str, dict]] = []
        self.posts: list[dict] = []

    def call(self, tool, /, **kw):
        if tool == "search_items":
            return {"results": [{"id": i} for i in self.review]}
        self.calls.append((tool, kw))
        if self.refuse:
            raise NotPermitted(tool)
        return {}

    def post_observation(self, **payload):
        self.posts.append(payload)


@pytest.fixture
def repo(git_repo: Path, tmp_path: Path, monkeypatch) -> Path:
    """A clone with one local-only branch, whose remote refuses workflow edits. The refusal
    is made by `_git`, so the real `push_branch` turns it into the stored reason."""
    def git(*args):
        subprocess.run(["git", "-C", str(git_repo), *args], check=True, capture_output=True)

    bare = tmp_path / "origin.git"
    subprocess.run(["git", "init", "-q", "--bare", str(bare)], check=True)
    git("remote", "add", "origin", str(bare))
    git("branch", "trunk")
    git("checkout", "-q", "-b", BRANCH)
    (git_repo / "ci.yml").write_text("on: push\n", encoding="utf-8")
    git("add", "-A")
    git("commit", "-qm", "GRPH-1: edit the workflow")

    real = wt._git

    def _git(cwd, *args, check=True):
        if args[0] == "push":
            raise wt.GitError(GIT_ERROR)
        return real(cwd, *args, check=check)

    monkeypatch.setattr(wt, "_git", _git)
    return git_repo


@pytest.fixture
def creates(monkeypatch) -> list:
    """Every `propose` call: the only road to `gh pr create` from `_pr_opened`."""
    made: list = []

    def fake(repo, branch, base, **kw):
        made.append(branch)
        return propose.Proposed(branch=branch, reason="No commits between main and x")

    monkeypatch.setattr(propose, "propose", fake)
    return made


def _open(row, repo, planner, logged=None):
    return until_merge._pr_opened([row], repo, "trunk", set() if logged is None else logged,
                                  planner=planner, agent_id="P1")


# ---- the classifier --------------------------------------------------------------------------


@pytest.mark.parametrize("text", [
    STDERR,
    GIT_ERROR,
    STDERR.replace("a Personal Access Token", "an OAuth App"),
    STDERR.replace("a Personal Access Token", "a GitHub App")
          .replace("`workflow` scope", "`workflows` permission"),
])
def test_the_refusal_is_its_own_cause_and_echoes_no_git_text(text):
    got = doctor.explain_push(1, text)

    assert got.cause == doctor.PUSH_WORKFLOW_SCOPE
    assert (got.detail, got.remedy) == (doctor.WORKFLOW_SCOPE_DETAIL,
                                        doctor.WORKFLOW_SCOPE_REMEDY)
    assert "`workflow` scope" in got.remedy and "person push the branch" in got.remedy
    assert "SECRET" not in got.detail + got.remedy and BRANCH not in got.detail + got.remedy


@pytest.mark.parametrize("text", [
    "! [remote rejected] a -> a (pre-receive hook declined)",
    "ERROR: Permission to o/r.git denied to deploy key",
    "! [rejected] workflow -> workflow (fetch first)",
])
def test_another_refusal_is_not_this_cause(text):
    assert doctor.explain_push(1, text).cause != doctor.PUSH_WORKFLOW_SCOPE


# ---- the stored reason -----------------------------------------------------------------------


def test_the_stored_reason_keeps_the_cause_and_drops_the_url(repo):
    for pushed in (wt.push_branch(repo, BRANCH, "trunk"), wt.push_commit(repo, "HEAD", BRANCH)):
        assert pushed.reason == f"push refused: [remote rejected] ({CAUSE})"
        assert not pushed.ok and not pushed.rejected


def test_a_remote_message_is_kept_beside_a_bare_cause():
    got = wt.push_refusal("remote: error: file big.bin is 120 MB\nTo https://h/r.git\n"
                          " ! [remote rejected] a -> a (pre-receive hook declined)\n")
    assert got == ("[remote rejected] (pre-receive hook declined) "
                   "remote: error: file big.bin is 120 MB")


def test_a_non_fast_forward_reason_still_reads_as_rejected():
    got = wt.push_refusal("To /r\n ! [rejected]  a -> a (non-fast-forward)\nhint: pull first")
    assert wt.push_rejected(got)


# ---- the drain -------------------------------------------------------------------------------
# Sabotage: drop the `block_unpushable` call from `_pr_opened`; the row waits and this fails.


def test_the_item_is_blocked_for_a_person_and_not_bounced(repo, creates):
    planner = _Planner()

    ready, waiting = _open({"id": "GRPH-1", "branch": BRANCH}, repo, planner)

    assert ready == [] and waiting == []
    assert [tool for tool, _ in planner.calls] == ["update_item"]
    args = planner.calls[0][1]
    assert args["id"] == "GRPH-1" and args["status"] == "blocked" and args["agent_id"] == "P1"
    assert doctor.WORKFLOW_SCOPE_DETAIL in args["blocker"]
    assert doctor.WORKFLOW_SCOPE_REMEDY in args["blocker"]
    assert "SECRET" not in str(args) + str(planner.posts)
    assert creates == []
    # The ledger keeps the remote's own words beside the fixed sentence.
    assert [p["kind"] for p in planner.posts] == ["unpushed"]
    assert CAUSE in planner.posts[0]["reason"]


def test_no_sweep_of_the_drain_reopens_the_block(repo, creates):
    """A blocker that reads as a CI wait, or names no person, is cleared by the drain."""
    planner = _Planner()
    _open({"id": "GRPH-1", "branch": BRANCH}, repo, planner)
    blocker = planner.calls[0][1]["blocker"]

    assert not until_merge.is_builder_ci_blocker(blocker)
    assert blocker_left_alone(blocker, [])
    assert blocker.endswith("[gbfleet push hold]")  # `delegation.PUSH_HOLD_MARK`, server side


def test_a_refused_block_waits_and_is_written_on_the_next_poll(repo, creates):
    planner, logged = _Planner(refuse=True), set()
    row = {"id": "GRPH-1", "branch": BRANCH}

    assert _open(row, repo, planner, logged) == ([], [row])
    planner.refuse = False
    assert _open(row, repo, planner, logged) == ([], [])
    assert len(planner.calls) == 2 and creates == []


# ---- `gh pr create` after a refused push -----------------------------------------------------
# Sabotage: return "" for an unknown remote in `_publish_if_local_only`; both go red.


def test_a_remote_that_stops_answering_does_not_open_a_pr(repo, creates, monkeypatch):
    monkeypatch.setattr(wt, "push_branch", lambda r, b, base: wt.Pushed(
        branch=b, reason="push refused: denied"))
    logged: set = set()
    row = {"id": "GRPH-1", "branch": BRANCH}
    assert _open(row, repo, _Planner(), logged) == ([], [row])

    monkeypatch.setattr(wt, "remote_name",
                        lambda r, b: wt.RemoteName(known=False, exists=False))
    assert _open(row, repo, _Planner(), logged) == ([], [row])
    assert creates == []


@pytest.mark.parametrize("on_remote", [False, True])
def test_a_refusal_noted_by_another_drain_holds_until_the_remote_has_the_branch(
        repo, creates, monkeypatch, on_remote):
    """This clone does not have the branch. The note on the item says its push was refused."""
    monkeypatch.setattr(wt, "branch_exists", lambda r, b: False)
    monkeypatch.setattr(wt, "remote_name",
                        lambda r, b: wt.RemoteName(known=True, exists=on_remote))
    row = {"id": "GRPH-1", "branch": BRANCH, "evidence": [{"kind": "note", "detail": (
        f"gbfleet: `{BRANCH}` was never pushed and the push failed; not proposed as a PR — x")}]}

    _open(row, repo, _Planner())

    assert creates == ([BRANCH] if on_remote else [])


def test_a_move_to_a_free_name_refused_for_scope_blocks_too(repo, creates, monkeypatch):
    """The name carries another item's commits, so git answers non-fast-forward first. The
    scope refusal only shows on the push under the free name."""
    monkeypatch.setattr(wt, "push_branch", lambda r, b, base: wt.Pushed(
        branch=b, reason="push refused: [rejected] (non-fast-forward)", rejected=True))
    monkeypatch.setattr(wt, "move_to_free_name", lambda r, b, item: wt.Pushed(
        branch=f"{b}--moved", reason=f"push refused: [remote rejected] ({CAUSE})"))
    planner = _Planner()

    assert _open({"id": "GRPH-1", "branch": BRANCH}, repo, planner) == ([], [])
    assert [kw["status"] for _, kw in planner.calls] == ["blocked"] and creates == []


# ---- the supervisor --------------------------------------------------------------------------
# Sabotage: drop `_block_unpushable` from `_publish`; the first case fails.


@pytest.mark.parametrize("review, blocked", [(("GRPH-1",), True), ((), False)])
def test_a_reap_blocks_only_an_item_in_review(repo, monkeypatch, review, blocked):
    """A rework whose item already has a PR never reaches `_pr_opened`'s push."""
    planner = _Planner(review=review)
    wave = supervisor.Wave()
    tree = wt.Worktree(path=repo, branch=BRANCH, base="trunk", repo=repo)
    monkeypatch.setattr(supervisor, "_salvage_items", lambda child: ["GRPH-1"])
    monkeypatch.setattr(supervisor, "_first_item_tip", lambda *a: ("", "", []))
    monkeypatch.setattr(supervisor, "_push_target", lambda *a, **k: (BRANCH, ""))

    assert supervisor._publish(wave, tree, client=planner, child=object()) == ""

    assert [kw["status"] for _, kw in planner.calls] == (["blocked"] if blocked else [])
    assert any(CAUSE in f for f in wave.failures)


def test_a_running_childs_review_push_blocks_the_item(repo, monkeypatch):
    from types import SimpleNamespace
    planner = _Planner()
    wave = supervisor.Wave()
    child = SimpleNamespace(running=True, base="trunk", branch=BRANCH, worktree=repo,
                            held_items=["GRPH-1"], seat_id="s")
    monkeypatch.setattr(supervisor, "_repo_of", lambda c: repo)
    monkeypatch.setattr(supervisor, "_batch_mate_branches", lambda c, r: {})
    monkeypatch.setattr(supervisor, "_held_for_undeclared", lambda *a: False)
    monkeypatch.setattr(supervisor, "_salvage_items", lambda c: ["GRPH-1"])
    monkeypatch.setattr(supervisor, "_first_item_tip", lambda *a: ("", "", []))
    monkeypatch.setattr(supervisor, "_push_target", lambda *a, **k: (BRANCH, ""))

    supervisor._publish_in_review(wave, [child], planner)

    assert [kw["status"] for _, kw in planner.calls] == ["blocked"]
