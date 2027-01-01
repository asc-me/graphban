"""A reviewer starts only once the ledger has a passing `suite_green` on the head (GRPH-2486).

GitHub's rollup reading green is not the gate a reviewer meets: `sign_off` needs the
ledger's `suite_green` on the head. A row CI attests waits as CI until that lands, gets a
reviewer once it passes, and goes back to its builder when it fails.

The wait has no release: not after a number of reads and not on a timer. A reviewer started
without `suite_green` on the head is refused at `sign_off` whatever it finds, so it can only
say NOT YET and exit.

Sabotage: make `_ledger_gate` return `(state, head, job)` unchanged (drop the green check)
and `test_no_passing_suite_green_starts_no_reviewer` fails: the row is spawnable. The loop
test fails with it: a reviewer is minted before the attestation lands.
"""
from __future__ import annotations

import subprocess
from pathlib import Path

from gbfleet import until, until_merge
from gbfleet.supervisor import Limits
from gbfleet.until import _ci_attested, run
from gbfleet.until_review import ledger_ci
from tests.test_supervisor import KEY, _factory
from tests.test_until import _clients

HEAD = "abcdef1234567890"


def _att(preds, commit=HEAD, adapter="ci"):
    return {"kind": "attestation", "commit": commit, "adapter": adapter,
            "predicates": preds}


RUNNING = _att([{"name": "ci_in_progress", "passed": True}])
GREEN = _att([{"name": "suite_green", "passed": True}])
RED = _att([{"name": "suite_green", "passed": False,
             "detail": "failing jobs: fleet-tests; run 42"}])


def _row(*evidence, **extra):
    return {"id": "GRPH-1", "branch": "gb/x", "head_commit": HEAD,
            "evidence": list(evidence), **extra}


def _rollup(monkeypatch, state="green", head=HEAD):
    monkeypatch.setattr(until_merge, "ci_verdict", lambda *a: (state, head, ""))


def _events(monkeypatch):
    seen = []
    monkeypatch.setattr(until.observe, "emit", lambda ev, **kw: seen.append((ev, kw)))
    return seen


class _Planner:
    def __init__(self):
        self.calls: list[tuple[str, dict]] = []

    def call(self, tool, /, **args):
        self.calls.append((tool, args))
        return {}

    def post_observation(self, **payload):
        self.calls.append(("post_observation", payload))
        return {"recorded": True}


# --- reading the ledger -------------------------------------------------------------------


def test_ledger_reads_the_head_only():
    assert ledger_ci(_row()) == ("", "")
    assert ledger_ci(_row(RUNNING))[0] == "waiting"
    assert ledger_ci(_row(RUNNING, GREEN))[0] == "green"
    assert ledger_ci(_row(RED)) == ("red", "failing jobs: fleet-tests; run 42")
    assert ledger_ci(_row(RED, GREEN))[0] == "green"  # a green rerun is enough
    # An old head's green does not answer for the new one.
    old_green = _att([{"name": "suite_green", "passed": True}], commit="0123456789abcdef")
    assert ledger_ci(_row(old_green))[0] == "waiting"
    # A reviewer's sign-off receipt is not CI's attestation.
    signoff = _att([{"name": "suite_green", "passed": True}], adapter="fleet.sign_off")
    assert ledger_ci(_row(signoff)) == ("", "")


# --- the three acceptance cases -----------------------------------------------------------


def test_no_passing_suite_green_starts_no_reviewer(monkeypatch):
    """GitHub reads green, the ledger has only `ci_in_progress`: the row waits on CI."""
    _rollup(monkeypatch, "green")
    seen = _events(monkeypatch)
    row = _row(RUNNING)
    assert _ci_attested([row], Path("."), set(), planner=_Planner()) == ([], [row], [])
    (event, kw), = seen
    assert event == "review_waits_on_ci" and kw["commit"] == HEAD
    assert "no suite_green" in kw["detail"] and "green" in kw["detail"]


def test_unknown_rollup_with_no_ledger_answer_waits_too(monkeypatch):
    """No checks registered yet (just pushed), but this row is attested by CI: wait.

    The head is the row's own, since GitHub named none."""
    _rollup(monkeypatch, "unknown", head="")
    seen = _events(monkeypatch)
    row = _row(RUNNING)
    assert _ci_attested([row], Path("."), set()) == ([], [row], [])
    (event, kw), = seen
    assert event == "review_waits_on_ci" and kw["commit"] == HEAD


def test_the_wait_is_never_released_by_reads(monkeypatch):
    """The bounce on the first build: 20 reads at a 1 s poll released the row to a reviewer
    while CI was still running. However often the head is read, it waits, and says so once."""
    for state, head in (("green", HEAD), ("unknown", "")):
        _rollup(monkeypatch, state, head=head)
        seen = _events(monkeypatch)
        row = _row(RUNNING)
        logged: set = set()
        for _ in range(500):
            assert _ci_attested([row], Path("."), logged) == ([], [row], [])
        assert [e for e, _ in seen] == ["review_waits_on_ci"]  # once per head
        # The answer landing is what releases it.
        done = _row(RUNNING, GREEN)
        assert _ci_attested([done], Path("."), logged) == ([done], [], [])


def test_a_new_head_waits_on_its_own_run(monkeypatch):
    """A push after a green run: the old head's `suite_green` does not start a reviewer."""
    new = "fedcba9876543210"
    _rollup(monkeypatch, "unknown", head="")
    seen = _events(monkeypatch)
    row = _row(RUNNING, GREEN, head_commit=new)
    logged: set = set()
    assert _ci_attested([row], Path("."), logged) == ([], [row], [])
    assert seen[0][1]["commit"] == new
    started = _att([{"name": "ci_in_progress", "passed": True}], commit=new)
    row = _row(RUNNING, GREEN, started, head_commit=new)
    assert _ci_attested([row], Path("."), logged) == ([], [row], [])
    passed = _att([{"name": "suite_green", "passed": True}], commit=new)
    row = _row(RUNNING, GREEN, started, passed, head_commit=new)
    assert _ci_attested([row], Path("."), logged) == ([row], [], [])
    assert len(seen) == 1


def test_passing_suite_green_starts_one_reviewer(monkeypatch):
    _rollup(monkeypatch, "green")
    seen = _events(monkeypatch)
    row = _row(RUNNING, GREEN)
    assert _ci_attested([row], Path("."), set(), planner=_Planner()) == ([row], [], [])
    assert seen == []


def test_failing_suite_green_goes_back_to_the_builder(monkeypatch):
    _rollup(monkeypatch, "green")
    monkeypatch.setattr(until_merge, "failed_test_summary", lambda *a: "")
    seen = _events(monkeypatch)
    planner = _Planner()
    row = _row(RUNNING, RED, bounce_reason="")
    got = _ci_attested([row], Path("."), set(), planner=planner, agent_id="GRPH-P1")
    assert got == ([], [], [row])  # no reviewer
    (tool, args), = [c for c in planner.calls if c[0] == "bounce"]
    assert args["id"] == "GRPH-1" and "fleet-tests" in args["reason"]
    assert "review_ci_red_bounced" in [e for e, _ in seen]


# --- not wedging --------------------------------------------------------------------------


def test_a_row_with_no_ci_attestation_keeps_the_rollup_rule(monkeypatch):
    _rollup(monkeypatch, "green")
    assert _ci_attested([_row()], Path("."), set()) == ([_row()], [], [])
    _rollup(monkeypatch, "unknown", head="")
    assert _ci_attested([_row()], Path("."), set()) == ([_row()], [], [])


# --- the loop -----------------------------------------------------------------------------


def test_the_loop_starts_no_reviewer_until_suite_green_lands(
    git_repo: Path, tmp_path: Path, scripts, state: Path, monkeypatch,
):
    """GitHub reads green from the first pass. The drain polls, starting nobody, until the
    ledger carries `suite_green` on the head; the next pass starts the reviewer."""
    monkeypatch.setattr(until_merge, "ci_verdict", lambda *a: ("green", HEAD, ""))
    row = {"id": "GRPH-9", "status": "review", "branch": "gb/p-9", "head_commit": HEAD,
           "claimed_by": "GRPH-A1", "review_claimed_by": "", "evidence": [RUNNING]}
    order: list[str] = []
    workspace = tmp_path / "ws"
    planner, supervisor = _clients(workspace, review=[row],
                                   on_mint=lambda role: order.append("mint"))

    def sleep(_seconds):
        order.append("sleep")
        if order.count("sleep") == 30 and GREEN not in row["evidence"]:
            row["evidence"].append(GREEN)
            order.append("green")

    result = run(
        git_repo, _factory(scripts, "works_then_exits"),
        planner, supervisor, api_key=KEY, server="http://gb.invalid", adapter="fake",
        state=state, workspace=workspace, poll=0, sleep=sleep, empty_ticks=3,
        limits=Limits(max_workers=1),
    )
    assert "mint" in order, order
    landed = order.index("green")
    assert "mint" not in order[:landed], order       # nobody while CI had not answered
    assert order[landed + 1] == "mint", order        # one reviewer on the next pass
    assert order[:landed].count("sleep") == 30       # it waited, rather than exiting
    assert result.spawned >= 1


# --- a bounced head's green is not the rework's (GRPH-2777) -------------------------------


def _git(root: Path, *args: str) -> str:
    return subprocess.run(["git", "-C", str(root), *args], capture_output=True,
                          text=True, check=True).stdout.strip()


def _commit(repo: Path, name: str, msg: str) -> str:
    (repo / name).write_text(msg + "\n", encoding="utf-8")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-qm", msg)
    return _git(repo, "rev-parse", "HEAD")


def _origin_at(repo: Path, tmp_path: Path, branch: str, sha: str) -> Path:
    """A bare `origin` whose `branch` ends at `sha`: the head the PR and CI know."""
    bare = tmp_path / "origin.git"
    _git(tmp_path, "init", "-q", "--bare", "-b", "main", str(bare))
    _git(repo, "remote", "add", "origin", str(bare))
    _git(repo, "push", "-q", "origin", "main", f"{sha}:refs/heads/{branch}")
    return bare

def test_a_bounced_heads_green_starts_no_reviewer_while_the_rework_is_local(
        git_repo: Path, tmp_path: Path, monkeypatch):
    """The incident: the item bounced at a head with a passing `suite_green`; the rework
    child committed locally and moved the item to review while GitHub still named the
    bounced head. The gate read that head's old green and started a reviewer against work
    that was not pushed.

    Sabotage: drop the moved-past check in `_ledger_gate` (let `ledger != "waiting"`
    return the green unchanged) and this fails: the row is spawnable.

    The drain publishes the rework itself now (GRPH-3623). GitHub still names the
    bounced head until CI answers the push, and that is the window this covers.
    """
    _git(git_repo, "checkout", "-qb", "gb/x")
    bounced = _commit(git_repo, "first.py", "the bounced build")
    rework = _commit(git_repo, "fix.py", "the rework, local only")
    bare = _origin_at(git_repo, tmp_path, "gb/x", bounced)
    _rollup(monkeypatch, "green", head=bounced)
    seen = _events(monkeypatch)
    row = _row(_att([{"name": "ci_in_progress", "passed": True}], commit=bounced),
               _att([{"name": "suite_green", "passed": True}], commit=bounced),
               head_commit=bounced)
    logged: set = set()
    assert _ci_attested([row], git_repo, logged, planner=_Planner(),
                        base="main") == ([], [row], [])
    assert _git(bare, "rev-parse", "refs/heads/gb/x") == rework
    (pushed, _), (event, kw) = seen
    assert pushed == "review_head_pushed"
    assert event == "review_waits_on_ci" and kw["commit"] == rework
    assert bounced[:12] in kw["detail"]
    # However often it is polled, the old green never releases it, and it says so once.
    for _ in range(20):
        assert _ci_attested([row], git_repo, logged, planner=_Planner(),
                            base="main") == ([], [row], [])
    assert len(seen) == 2
    # The push and CI's answer on the rework are what release it.
    _rollup(monkeypatch, "green", head=rework)
    row["evidence"].append(_att([{"name": "suite_green", "passed": True}], commit=rework))
    row["head_commit"] = rework
    assert _ci_attested([row], git_repo, logged, planner=_Planner()) == ([row], [], [])


def test_no_reviewer_while_the_reworks_supervisor_is_still_proposing(
        git_repo: Path, monkeypatch):
    """The supervisor's merge of main before pushing is local too: the tip moves past the
    attested head again, and the gate still waits (the 14:10:48 merge in GRPH-2777)."""
    _git(git_repo, "checkout", "-qb", "gb/x")
    bounced = _commit(git_repo, "first.py", "the bounced build")
    _commit(git_repo, "fix.py", "the rework")
    _git(git_repo, "checkout", "-q", "main")
    _commit(git_repo, "trunk.py", "main moves on")
    _git(git_repo, "checkout", "-q", "gb/x")
    _git(git_repo, "merge", "-q", "--no-edit", "main")
    merged = _git(git_repo, "rev-parse", "HEAD")
    _rollup(monkeypatch, "green", head=bounced)
    seen = _events(monkeypatch)
    row = _row(_att([{"name": "suite_green", "passed": True}], commit=bounced),
               head_commit=bounced)
    assert _ci_attested([row], git_repo, set(), planner=_Planner()) == ([], [row], [])
    assert seen[0][1]["commit"] == merged


def test_the_attested_head_at_the_branch_tip_still_starts_a_reviewer(
        git_repo: Path, monkeypatch):
    """The control: a real branch whose tip IS the attested head is the normal case, and
    the moved-past check must not hold it."""
    _git(git_repo, "checkout", "-qb", "gb/x")
    head = _commit(git_repo, "first.py", "the build")
    _rollup(monkeypatch, "green", head=head)
    row = _row(_att([{"name": "suite_green", "passed": True}], commit=head),
               head_commit=head)
    assert _ci_attested([row], git_repo, set(), planner=_Planner()) == ([row], [], [])


def test_a_local_branch_behind_the_pushed_head_is_not_a_wait(
        git_repo: Path, monkeypatch):
    """GitHub ahead of this clone is the pushed, attested work — the green answers for it.
    Only a tip that descends PAST the attested head is unpushed work."""
    _git(git_repo, "checkout", "-qb", "gb/x")
    _commit(git_repo, "first.py", "the bounced build")
    _git(git_repo, "checkout", "-qb", "pushed")
    pushed = _commit(git_repo, "fix.py", "the rework, pushed")
    _git(git_repo, "checkout", "-q", "gb/x")
    _rollup(monkeypatch, "green", head=pushed)
    row = _row(_att([{"name": "suite_green", "passed": True}], commit=pushed),
               head_commit=pushed)
    assert _ci_attested([row], git_repo, set(), planner=_Planner()) == ([row], [], [])


def test_the_loop_starts_no_reviewer_on_a_bounced_heads_green(
    git_repo: Path, tmp_path: Path, scripts, state: Path, monkeypatch,
):
    """The whole order through `run`: bounced head green in the ledger, rework commit
    local only, item in review. Nobody is minted until the rework is pushed and CI
    attests it; the next pass starts the reviewer."""
    _git(git_repo, "checkout", "-qb", "gb/p-9")
    bounced = _commit(git_repo, "first.py", "the bounced build")
    rework = _commit(git_repo, "fix.py", "the rework, local only")
    _git(git_repo, "checkout", "-q", "main")
    monkeypatch.setattr(until_merge, "ci_verdict", lambda *a: ("green", bounced, ""))
    green_old = _att([{"name": "suite_green", "passed": True}], commit=bounced)
    green_new = _att([{"name": "suite_green", "passed": True}], commit=rework)
    row = {"id": "GRPH-9", "status": "review", "branch": "gb/p-9",
           "head_commit": bounced, "claimed_by": "GRPH-A1", "review_claimed_by": "",
           "evidence": [green_old]}
    order: list[str] = []
    workspace = tmp_path / "ws"
    planner, supervisor = _clients(workspace, review=[row],
                                   on_mint=lambda role: order.append("mint"))

    def sleep(_seconds):
        order.append("sleep")
        if order.count("sleep") == 30 and green_new not in row["evidence"]:
            # The supervisor pushed the rework and CI answered on it.
            monkeypatch.setattr(until_merge, "ci_verdict",
                                lambda *a: ("green", rework, ""))
            row["evidence"].append(green_new)
            row["head_commit"] = rework
            order.append("pushed")

    result = run(
        git_repo, _factory(scripts, "works_then_exits"),
        planner, supervisor, api_key=KEY, server="http://gb.invalid", adapter="fake",
        state=state, workspace=workspace, poll=0, sleep=sleep, empty_ticks=3,
        limits=Limits(max_workers=1),
    )
    assert "pushed" in order, order
    landed = order.index("pushed")
    assert "mint" not in order[:landed], order       # nobody on the bounced head's green
    assert order[landed + 1] == "mint", order        # one reviewer once the rework is green
    assert result.spawned >= 1
