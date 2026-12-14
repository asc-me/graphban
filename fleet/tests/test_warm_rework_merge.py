"""GRPH-2448 (P125 Warm rework, part 2) — before resuming, the drain merges main.

The acceptance, on a real repository and through `until.run` (the whole loop, so the call
that makes the merge and the call that lists the files are both in the test):

- Before resuming, main is merged into the item's branch, and the resume turn lists the
  files main changed since the session's last turn.
- A merge of main that conflicts is never forced: the session is resumed and the resume
  turn names the conflicting files.

The history every test starts from, with T the session's last turn:

    main:    first -- seen.py (T-60m) ------- early.py (T-40m) -- late.py (T+10m) -- later.py (T+20m)
    branch:              \\-- work.py (T-50m) ------------------------------ M (T+15m)

`M` is the merge the drain makes before it proposes a branch, AFTER the session's last
turn. It is why "since the session's last turn" cannot be today's merge base: that would
hide `early.py` and `late.py`, which the session never had. And `early.py` landed on main
before T, so listing main's commits newer than T would miss it too.

Sabotage, each run against this file:
- `warm.factory` passes no `changed=` to `resume_turn`: the acceptance test fails (no list).
- `resume_bounced` returns before `git merge`: the acceptance test fails (main is not in the tree).
- `trunk_seen_at` takes the merge base of today's head: the acceptance test and the
  seen-at test fail (only `later.py` is listed).
- `resume_bounced` drops its `if conflicts:` return: the conflict test fails (not resumed).
"""
from __future__ import annotations

import os
import subprocess
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from gbfleet import adapters, observe, until as until_mod, warm, worktree as wt_mod
from gbfleet.worktree import Worktree
from tests.test_warm_rework import NOTES, REASON, SESSION, _Fake

T = datetime(2026, 12, 1, 17, 30, tzinfo=timezone.utc)   # the session's last turn
NOW = T + timedelta(minutes=30)                          # the rework, inside the window
BRANCH = "gb/old-3"
ITEM = "GRPH-7"


def _git(root: Path, *args: str, when: datetime | None = None) -> str:
    env = dict(os.environ)
    if when is not None:
        env["GIT_AUTHOR_DATE"] = env["GIT_COMMITTER_DATE"] = when.isoformat()
    return subprocess.run(["git", *args], cwd=root, capture_output=True, text=True,
                          check=True, env=env).stdout.strip()


def _commit(repo: Path, name: str, text: str, minutes: int) -> str:
    """Write `name` and commit it on whatever is checked out, `minutes` from T."""
    (repo / name).write_text(text, encoding="utf-8")
    _git(repo, "add", name)
    _git(repo, "commit", "-qm", f"change {name}", when=T + timedelta(minutes=minutes))
    return _git(repo, "rev-parse", "HEAD")


def _history(repo: Path, *, conflict: bool = False, proposed: bool = True) -> dict[str, str]:
    """The history in the module docstring. Returns the commits a test names."""
    shas: dict[str, str] = {}
    _commit(repo, "shared.py", "base\n", -70)
    shas["seen"] = _commit(repo, "seen.py", "1\n", -60)
    _git(repo, "checkout", "-q", "-b", BRANCH)
    _commit(repo, "work.py", "the session's own work\n", -50)
    if conflict:
        _commit(repo, "shared.py", "the session's edit\n", -45)
    _git(repo, "checkout", "-q", "main")
    shas["early"] = _commit(repo, "early.py", "1\n", -40)
    _commit(repo, "late.py", "1\n", 10)
    if proposed and not conflict:
        _git(repo, "checkout", "-q", BRANCH)
        _git(repo, "merge", "-q", "--no-ff", "-m",
             f"Merge main into {BRANCH} before proposing (gbfleet)", "main",
             when=T + timedelta(minutes=15))
        _git(repo, "checkout", "-q", "main")
    shas["main"] = _commit(repo, "later.py", "1\n", 20)
    if conflict:
        shas["main"] = _commit(repo, "shared.py", "main's edit\n", 21)
    shas["branch"] = _git(repo, "rev-parse", BRANCH)
    return shas


class _Probe(_Fake):
    """The resuming adapter, which also records the worktree as it stood AT the resume."""

    def __init__(self) -> None:
        super().__init__()
        self.head = ""
        self.parents: list[str] = []
        self.porcelain = ""
        self.merging = False

    def resume(self, launch, session_id, cwd):
        cwd = Path(cwd)
        self.head = _git(cwd, "rev-parse", "HEAD")
        self.parents = _git(cwd, "rev-list", "--parents", "-1", "HEAD").split()[1:]
        self.porcelain = _git(cwd, "status", "--porcelain", "--untracked-files=no")
        self.merging = bool(subprocess.run(
            ["git", "rev-parse", "-q", "--verify", "MERGE_HEAD"], cwd=cwd,
            capture_output=True, text=True).stdout.strip())
        return super().resume(launch, session_id, cwd)


@pytest.fixture
def probe(monkeypatch):
    impl = _Probe()
    monkeypatch.setitem(adapters.ADAPTERS, "fake", impl)
    monkeypatch.delenv("GBFLEET_RESUME_WINDOW", raising=False)
    monkeypatch.setattr(warm, "_now", lambda: NOW.timestamp())
    real = observe.emit
    impl.resumed = []   # every `warm_resume` the drain logged
    monkeypatch.setattr(observe, "emit", lambda name, **kw: (
        impl.resumed.append(kw) if name == "warm_resume" else None, real(name, **kw))[1])
    return impl


def _session() -> dict:
    return {"attempt_id": "at_1", "session_id": SESSION, "adapter": "fake",
            "last_turn_at": T.isoformat(), "resumes": 0, "context_full": False}


def _drain(git_repo: Path, tmp_path: Path, scripts, state, monkeypatch) -> str:
    """Run the drain on the bounced item and return the turn its resumed session was handed."""
    from tests.test_until import KEY, _clients, _factory

    turns: list[str] = []
    real = warm._rewrite
    monkeypatch.setattr(warm, "_rewrite",
                        lambda path, text: (turns.append(text), real(path, text))[1])
    workspace = tmp_path / "ws"
    planner, supervisor_client = _clients(
        workspace, clusters=1, cluster_items=[[ITEM]], delegations=[], bound_seats=True,
        # What `item_status` reads: the bounce and the branch the next spawn resumes.
        item_rows=[{"id": ITEM, "status": "next", "bounce_reason": REASON, "branch": BRANCH}],
        item_details={ITEM: {
            "bounce_reason": REASON,
            "evidence": [{"kind": "note", "detail": NOTES[0]}],
            "brief": {"lane": {"value": "backend", "basis": []},
                      "tier": {"value": "cheap", "basis": "none"}, "text": "Item seed",
                      "attempts": [{"outcome": "bounced"}], "session": _session()},
        }},
    )
    result = until_mod.run(
        git_repo, _factory(scripts, "works_then_exits"), planner, supervisor_client,
        api_key=KEY, server="http://gb.invalid", adapter="fake", state=state,
        workspace=workspace, poll=0, sleep=lambda _: None, empty_ticks=1,
    )
    assert result.spawned == 1, result.detail
    (turn,) = turns
    return turn


# ---- the acceptance ---------------------------------------------------------------------------

def test_main_is_merged_before_the_resume_and_the_turn_lists_what_main_changed(
        git_repo, tmp_path, scripts, state, monkeypatch, probe):
    """Acceptance 1, both halves. At the moment the adapter is asked to resume, main is in
    the worktree as a real merge commit, and the turn lists the three files main changed
    that the session never had — not the one it had, and not its own."""
    shas = _history(git_repo)

    turn = _drain(git_repo, tmp_path, scripts, state, monkeypatch)

    assert [sid for sid, _cwd in probe.calls] == [SESSION]
    # Merged: a merge commit of the branch as it was and main as it is, on a clean tree.
    assert probe.parents == [shas["branch"], shas["main"]]
    assert wt_mod.is_ancestor(git_repo, shas["main"], probe.head)
    assert probe.porcelain == "" and not probe.merging
    # Listed: paths only, after the bounce.
    assert "was merged into your branch before this turn" in turn
    assert "- early.py\n- late.py\n- later.py\n" in turn
    assert "seen.py" not in turn, "main changed it before the session's tree was cut"
    assert "work.py" not in turn, "the session's own file, not one main changed"
    assert turn.index(REASON) < turn.index("- early.py") < turn.index("enrolment_code=")
    assert "the merge conflict" not in turn
    assert [kw["changed"] for kw in probe.resumed] == [3], "and the count is in the log"


def test_a_conflicting_merge_is_never_forced_and_the_resumed_turn_names_the_files(
        git_repo, tmp_path, scripts, state, monkeypatch, probe):
    """Acceptance 2. main and the branch both edited `shared.py`. The branch is left
    exactly where it was — no merge commit, no half-merged tree — the session is resumed
    all the same, and its turn names the conflicting file before the bounce."""
    shas = _history(git_repo, conflict=True)

    turn = _drain(git_repo, tmp_path, scripts, state, monkeypatch)

    assert [sid for sid, _cwd in probe.calls] == [SESSION], "resumed, conflict or not"
    assert probe.head == shas["branch"], "the branch was not moved"
    assert probe.porcelain == "" and not probe.merging, "and no merge was left half done"
    assert not wt_mod.is_ancestor(git_repo, shas["main"], probe.head)
    conflict, bounce = turn.index("1. First, the merge conflict"), turn.index(
        "2. Then, the bounce")
    assert conflict < turn.index("- shared.py") < bounce < turn.index(REASON)
    assert "so it was not merged" in turn and "no rebase, no force-push" in turn
    # What main changed is still listed, and said to be not in the tree yet.
    changed = turn.index("is not merged into your branch yet")
    assert turn.index(REASON) < changed < turn.index("- early.py")
    assert "- early.py\n- late.py\n- later.py\n- shared.py\n" in turn[changed:]


# ---- what "since the session's last turn" means ------------------------------------------------

def test_what_the_session_last_held_is_not_todays_merge_base(git_repo):
    """The drain's own merge before proposing came after the last turn, so main as the
    session held it is where the branch was cut, however much has been merged since."""
    shas = _history(git_repo)
    assert _git(git_repo, "merge-base", BRANCH, "main") != shas["seen"], "the trap is set"

    seen = wt_mod.trunk_seen_at(git_repo, shas["branch"], shas["main"], T.timestamp())

    assert seen == shas["seen"]
    assert wt_mod.changed_paths(git_repo, seen, shas["main"]) == [
        "early.py", "late.py", "later.py"]


def test_a_merge_the_session_made_itself_counts_as_seen(git_repo):
    """The same merge, made BEFORE the last turn, is one the session did have."""
    shas = _history(git_repo, proposed=False)
    _git(git_repo, "checkout", "-q", BRANCH)
    _git(git_repo, "merge", "-q", "--no-ff", "-m", "merge main", shas["early"],
         when=T - timedelta(minutes=30))
    head = _git(git_repo, "rev-parse", "HEAD")
    _git(git_repo, "checkout", "-q", "main")

    seen = wt_mod.trunk_seen_at(git_repo, head, shas["main"], T.timestamp())

    assert seen == shas["early"]
    assert wt_mod.changed_paths(git_repo, seen, shas["main"]) == ["late.py", "later.py"]


def test_a_file_main_changed_and_changed_back_is_not_listed(git_repo):
    shas = _history(git_repo)
    _commit(git_repo, "seen.py", "2\n", 22)
    tip = _commit(git_repo, "seen.py", "1\n", 23)
    seen = wt_mod.trunk_seen_at(git_repo, shas["branch"], tip, T.timestamp())
    assert "seen.py" not in wt_mod.changed_paths(git_repo, seen, tip)


@pytest.mark.parametrize("head, trunk, when", [
    ("", "main", T.timestamp()),
    (BRANCH, "", T.timestamp()),
    (BRANCH, "main", 0),
    ("no-such-branch", "main", T.timestamp()),
    (BRANCH, "no-such-ref", T.timestamp()),
    # Older than the repository's first commit: the branch did not exist then.
    (BRANCH, "main", (T - timedelta(days=365)).timestamp()),
])
def test_what_git_cannot_answer_is_not_a_commit(git_repo, head, trunk, when):
    _history(git_repo)
    assert wt_mod.trunk_seen_at(git_repo, head, trunk, when) == ""


# ---- three answers, and the turn says each one differently --------------------------------------

def _tree(git_repo: Path, tmp_path: Path) -> Worktree:
    return wt_mod.resume_bounced(git_repo, tmp_path / "wt", BRANCH, base="main")


def test_a_resumed_tree_answers_with_the_paths_and_the_two_commits(git_repo, tmp_path):
    shas = _history(git_repo)
    tree = _tree(git_repo, tmp_path)
    assert tree.resumed_head == shas["branch"], "the head before main was merged in"

    changed = warm.changed_since(tree, _session())

    assert changed == warm.Changed(ref="main", paths=("early.py", "late.py", "later.py"),
                                   unmerged=False, since=shas["seen"], until=shas["main"])


def test_main_unchanged_since_the_last_turn_is_said_not_left_out(git_repo, tmp_path):
    """Looked, and nothing: the turn says so rather than saying nothing."""
    _history(git_repo)
    tree = _tree(git_repo, tmp_path)
    later = {**_session(), "last_turn_at": NOW.isoformat()}
    # The session's last turn is now after the merge that brought everything in.
    _git(tree.path, "commit", "-q", "--allow-empty", "-m", "a later turn",
         when=NOW - timedelta(minutes=1))
    again = Worktree(path=tree.path, branch=BRANCH, repo=git_repo, base=tree.base,
                     merged_ref="main", merged_ref_sha=tree.merged_ref_sha,
                     resumed_head=_git(tree.path, "rev-parse", "HEAD"))

    changed = warm.changed_since(again, later)

    assert changed is not None and changed.paths == ()
    turn = warm.resume_turn(warm.Rework(item=ITEM, reason=REASON), worktree="/w", branch=BRANCH,
                            changed=changed)
    assert "main was merged into your branch before this turn. It changed no files since " \
           "your last turn." in turn


@pytest.mark.parametrize("session", [
    {"session_id": SESSION},                                 # no last-turn time
    {"session_id": SESSION, "last_turn_at": "not a time"},
    None,
])
def test_when_git_cannot_say_the_turn_says_so(git_repo, tmp_path, session):
    """Not measured is not "nothing changed": the paths are None and the turn says it could
    not be worked out. The same for a tree whose head before the merge is unknown."""
    _history(git_repo)
    tree = _tree(git_repo, tmp_path)

    changed = warm.changed_since(tree, session)

    assert changed is not None and changed.paths is None
    turn = warm.resume_turn(warm.Rework(item=ITEM, reason=REASON), worktree="/w", branch=BRANCH,
                            changed=changed)
    assert "could not be worked out" in turn and "changed no files" not in turn

    headless = Worktree(path=tree.path, branch=BRANCH, repo=git_repo, base=tree.base,
                        merged_ref="main", merged_ref_sha=tree.merged_ref_sha)
    assert warm.changed_since(headless, _session()).paths is None


def test_a_tree_with_no_base_merged_into_it_gets_no_list(tmp_path):
    """A first cut or a salvage resume: the drain merged nothing and tried nothing, so the
    turn has nothing to say about what main changed."""
    plain = Worktree(path=tmp_path, branch="gb/w-1", repo=tmp_path, base="abc")
    assert warm.changed_since(plain, _session()) is None
    turn = warm.resume_turn(warm.Rework(item=ITEM, reason=REASON), worktree="/w",
                            branch="gb/w-1", changed=None)
    assert "since your last turn" not in turn


def test_a_long_list_is_cut_and_names_the_command_that_lists_the_rest():
    paths = tuple(f"src/f{i:04d}.py" for i in range(warm.CHANGED_MAX + 7))
    turn = warm.resume_turn(
        warm.Rework(item=ITEM, reason=REASON), worktree="/w", branch=BRANCH,
        changed=warm.Changed(ref="origin/main", paths=paths, since="a" * 40, until="b" * 40))
    assert f"- {paths[warm.CHANGED_MAX - 1]}\n" in turn
    assert paths[warm.CHANGED_MAX] not in turn
    assert f"(and 7 more; `git diff --name-only {'a' * 12} {'b' * 12}` lists them all)" in turn
