"""GRPH-3528 — a review PR whose migration number main has taken is renumbered by the drain.

Sabotage: drop the `migration_turns` call in `until.run` and the drain test fails; make the
pass renumber every clashing row and the three-PR test fails; let a test's name stand in
for its message in `_clash_explains` and the mixed-run test fails.

`HEADS_LOG` is what this repo's SQLite job printed for a duplicated 0359 on 2026-12-31
(`CI=true pytest` on the three head tests), with the revision changed to the fixture's.
"""
from __future__ import annotations

import json
import subprocess
from pathlib import Path
from types import SimpleNamespace

import pytest

from gbfleet import propose as propose_mod
from gbfleet import until, until_merge
from gbfleet.supervisor import Wave
from gbfleet.until_merge import MIGRATION_WAIT, MigrationTurns, migration_turns

from tests.test_migration_renumber import _V, _commit, _git, _init, _mig, _push
from tests.test_supervisor import KEY, _factory
from tests.test_until import _clients

ITEMS = ("GRPH-1", "GRPH-2", "GRPH-3")
_ALEMBIC = ("alembic.util.exc.CommandError: Multiple head revisions are present for given "
            "argument 'head'; please specify a specific target revision, '<branchname>@head' "
            "to narrow to a specific head, or 'heads' for all heads")
#: The Postgres job: every test errors while the schema is migrated.
CLASH_LOG = (
    f"E   {_ALEMBIC}\n"
    f"ERROR tests/a.py::test_a - {_ALEMBIC}\n"
    "FAILED tests/b.py::test_b - alembic.script.revision.MultipleHeads: Multiple heads are "
    "present for given argument 'head'; 0002, 0002\n"
    "FAILED tests/c.py::test_c - CommandError: The script directory has multiple heads "
    "(due to branching).Please use get_heads(), or merge the branches using alembic merge.\n"
    "2 failed, 1 passed, 1 error in 1.00s\n")
#: The SQLite job: only the tests that read the heads fail, and none prints Alembic's error.
HEADS_LOG = (
    "FAILED tests/test_stack_app_record.py::test_alembic_stays_single_head_with_0140_in_the_chain"
    " - AssertionError: assert ['0002', '0002'] == ['0002']\n"
    "FAILED tests/test_project_sync_outbox.py::test_alembic_head_is_the_proposal_migration"
    " - AssertionError: assert ['0002', '0002'] == ['0002']\n"
    "FAILED tests/test_test_setup_speed.py::test_the_script_heads_are_the_real_alembic_heads"
    " - AssertionError: assert (('0002', '0002') == ('0002', '0002')\n"
    "3 failed, 83 passed, 1 skipped in 11.23s\n")
_SINGLE_HEAD = "tests/test_project_fill.py::test_revision_is_the_single_head_after_0220"
OTHER_FAILURES = (
    "FAILED tests/c.py::test_c - AssertionError: nope\n",
    "FAILED tests/test_api.py::test_create - AssertionError: Multiple heads expected\n",
    # A test named for the single head that fails on something else: its name explains nothing.
    f"FAILED {_SINGLE_HEAD} - AssertionError: wrong parent\n",
    f"FAILED {_SINGLE_HEAD} - AssertionError: assert '0219' == '0220'\n",
    f"FAILED {_SINGLE_HEAD}\n",
    "FAILED tests/x.py::test_MultipleHeads_is_raised - AssertionError: nope\n",
    # Cut short, it could be the start of another message.
    "ERROR tests/b.py::test_b - alembic.util.exc.CommandError: Mul...\n",
    # Two heads, but not this clash's revisions.
    "FAILED tests/x.py::test_single_head - AssertionError: assert ['0007', '0008'] == ['0008']\n",
    "FAILED tests/x.py::test_quotes - AssertionError: assert 'Multiple head revisions are present' in ''\n",
)


@pytest.fixture
def clashing(tmp_path: Path):
    """main took 0002 after three branches each added their own 0002."""
    repo, versions = _init(tmp_path)
    (versions / "0001.py").write_text(_mig("0001", None))
    _commit(repo, "0001")
    _push(repo, "main")
    for n in (1, 2, 3):
        _git(repo, "checkout", "-q", "-b", f"gb/w-{n}", "main")
        versions.mkdir(parents=True, exist_ok=True)
        (versions / f"0002_pr{n}.py").write_text(_mig("0002", "0001"))
        _commit(repo, f"pr{n}")
        _push(repo, f"gb/w-{n}")
    _git(repo, "checkout", "-q", "main")
    (versions / "0002_first.py").write_text(_mig("0002", "0001"))
    _commit(repo, "first landed")
    _push(repo, "main")
    return repo, versions


@pytest.fixture
def forge(monkeypatch):
    """Per branch: the CI state, the job log behind a red one, and the PR state."""
    state = SimpleNamespace(ci={}, logs={}, pr={}, repo=None)

    def _tip(branch):
        return _git(state.repo, "ls-remote", "origin", f"refs/heads/{branch}").split()[0]

    def _verdict(repo, branch):
        got = state.ci.get(branch, "pending")
        return got, _tip(branch), "backend-sqlite" if got == "red" else ""

    def _view(repo, selector, fields, *a, **k):
        branch = selector
        rollup = [{"conclusion": "FAILURE", "name": "backend-sqlite",
                   "detailsUrl": f"https://github.com/o/r/actions/runs/1/job/{branch[-1]}"}]
        return subprocess.CompletedProcess([], 0, json.dumps({"statusCheckRollup": rollup}), "")

    monkeypatch.setattr(until_merge, "ci_verdict", _verdict)
    monkeypatch.setattr(propose_mod, "_pr_view", _view)
    monkeypatch.setattr(until_merge, "read_job_log", lambda repo, job: subprocess.CompletedProcess(
        [], 0, state.logs.get(f"gb/w-{job}", CLASH_LOG), ""))
    monkeypatch.setattr(propose_mod, "view", lambda repo, url: (
        {"state": state.pr.get(url, "OPEN"), "headRefName": ""}, ""))
    return state


class _Planner:
    def __init__(self, status=None):
        self.calls: list[tuple[str, dict]] = []
        self.status = status or {}

    def call(self, tool, /, **args):
        self.calls.append((tool, args))
        if tool == "get_item_details":
            return {"id": args["id"], "status": self.status.get(args["id"], "review")}
        return {}

    def bounced(self):
        return [a for t, a in self.calls if t == "bounce"]


def _rows(*items):
    return [{"id": i, "status": "review", "branch": f"gb/w-{i[-1]}",
             "pr": f"https://github.com/o/r/pull/{i[-1]}", "evidence": []}
            for i in (items or ITEMS)]


def _pass(clashing, forge, rows, turns=None, planner=None, live=(), **kw):
    repo, _ = clashing
    forge.repo = repo
    kw.setdefault("stopped", {})
    return migration_turns(
        planner or _Planner(), repo, "origin/main", "origin", rows,
        turns=turns or MigrationTurns(), live=list(live), under_review=set(),
        review_spawn_open=False, logged=set(), **kw)


def _heads(repo: Path) -> dict[str, str]:
    return {f"gb/w-{n}": _git(repo, "ls-remote", "origin", f"refs/heads/gb/w-{n}").split()[0]
            for n in (1, 2, 3)}


def _moved(repo: Path, before: dict[str, str]) -> list[str]:
    return sorted(b for b, sha in _heads(repo).items() if sha != before[b])


@pytest.mark.parametrize("ci, log", [("pending", ""), ("red", CLASH_LOG), ("red", HEADS_LOG),
                                     ("red", HEADS_LOG + CLASH_LOG)])
def test_one_of_three_is_renumbered_and_the_others_wait_by_name(clashing, forge, ci, log):
    """Before CI has failed, or after: the first in review order, and only it."""
    repo, _ = clashing
    forge.ci = {f"gb/w-{n}": ci for n in (1, 2, 3)}
    forge.logs = {f"gb/w-{n}": log for n in (1, 2, 3)}
    before, planner, rows = _heads(repo), _Planner(), _rows()

    turns = _pass(clashing, forge, rows, planner=planner)

    assert _moved(repo, before) == ["gb/w-1"]
    assert planner.bounced() == []
    assert [r["id"] for r in turns.held] == list(ITEMS)
    assert turns.poll == ["GRPH-1"]
    assert turns.waits == [
        f"{i}: {MIGRATION_WAIT}; GRPH-1 (https://github.com/o/r/pull/1) has it"
        for i in ("GRPH-2", "GRPH-3")]

    # The next pass: the renumbered head has the turn, and nothing else is rewritten.
    again = _heads(repo)
    forge.ci["gb/w-1"] = "pending"
    turns = _pass(clashing, forge, rows, turns=turns, planner=planner)
    assert _moved(repo, again) == []
    assert [r["id"] for r in turns.held] == ["GRPH-2", "GRPH-3"]


def test_a_signed_off_holder_keeps_the_turn_until_main_moves(clashing, forge):
    repo, versions = clashing
    planner = _Planner({"GRPH-1": "done"})
    turns = _pass(clashing, forge, _rows(), planner=planner)
    before = _heads(repo)

    turns = _pass(clashing, forge, _rows("GRPH-2", "GRPH-3"), turns=turns, planner=planner)
    assert _moved(repo, before) == []

    # A commit that does not move the Alembic head. The signed-off holder is not in
    # these rows; the turn stays with that holder until the head itself changes.
    (repo / "README.md").write_text("unrelated change")
    _commit(repo, "unrelated")
    _push(repo, "main")
    turns = _pass(clashing, forge, _rows("GRPH-2", "GRPH-3"), turns=turns, planner=planner)
    assert _moved(repo, before) == []

    (versions / "0003_more.py").write_text(_mig("0003", "0002"))
    _commit(repo, "main moved")
    _push(repo, "main")
    _pass(clashing, forge, _rows("GRPH-2", "GRPH-3"), turns=turns, planner=planner)
    assert _moved(repo, before) == ["gb/w-2"]


@pytest.mark.parametrize("how", ["sent back", "closed", "blocked"])
def test_the_turn_passes_on(clashing, forge, how):
    repo, _ = clashing
    planner = _Planner({"GRPH-1": "next"} if how == "sent back" else {})
    turns = _pass(clashing, forge, _rows(), planner=planner)
    before = _heads(repo)
    rows = _rows("GRPH-2", "GRPH-3") if how == "sent back" else _rows()
    if how == "closed":
        forge.pr[rows[0]["pr"]] = "CLOSED"
    if how == "blocked":
        rows[0]["blocker"] = "needs a person"

    _pass(clashing, forge, rows, turns=turns, planner=planner)

    assert _moved(repo, before) == ["gb/w-2"]


@pytest.mark.parametrize("clash", [CLASH_LOG, HEADS_LOG])
@pytest.mark.parametrize("tail", OTHER_FAILURES)
def test_a_red_run_with_another_failure_is_left_to_be_sent_back(
        clashing, forge, monkeypatch, clash, tail):
    """The clash and one more failure: no renumber, and the ordinary send-back for red CI."""
    repo, _ = clashing
    forge.ci = {"gb/w-1": "red"}
    forge.logs = {"gb/w-1": clash + tail}
    before, planner, rows = _heads(repo), _Planner(), _rows("GRPH-1")

    turns = _pass(clashing, forge, rows, planner=planner)

    assert turns.held == [] and _moved(repo, before) == []
    monkeypatch.setattr(until_merge, "failed_test_summary", lambda *a: "")
    _ready, _waiting, blocked = until_merge._ci_attested(
        rows, repo, set(), planner=planner, base="origin/main")
    assert [r["id"] for r in blocked] == ["GRPH-1"]
    assert [b["id"] for b in planner.bounced()] == ["GRPH-1"]


def test_a_red_job_that_names_no_test_and_no_alembic_error_is_not_the_clash(clashing, forge):
    repo, _ = clashing
    forge.ci = {"gb/w-1": "red"}
    forge.logs = {"gb/w-1": "collected 3 items\ntests/test_x.py::test_single_head PASSED\n"
                            "Error: Process completed with exit code 1.\n"}
    before = _heads(repo)

    turns = _pass(clashing, forge, _rows("GRPH-1"))

    assert turns.held == [] and _moved(repo, before) == []


def _merged_heads(repo: Path, branch: str) -> list[str]:
    """The Alembic heads of `branch` merged into main, as CI would test it."""
    from gbfleet import migration_renumber

    _git(repo, "fetch", "-q", "origin")
    tree = _git(repo, "merge-tree", "--write-tree", "origin/main", f"origin/{branch}")
    files = migration_renumber.versions_at(repo, tree.splitlines()[0])
    return migration_renumber.heads_of(files)


def _main_takes_the_path(repo: Path, versions: Path, extra: str) -> None:
    """main's 0002 is renamed to the path gb/w-1 added its own 0002 at."""
    _git(repo, "mv", f"{_V}/0002_first.py", f"{_V}/0002_pr1.py")
    (versions / "0002_pr1.py").write_text(_mig("0002", "0001", extra))
    _commit(repo, "main's 0002 at the same path")
    _push(repo, "main")


def test_a_migration_main_also_added_at_the_same_path_is_renumbered(clashing, forge):
    """Both sides added `0002_pr1.py` with different contents: the branch's is still its own."""
    repo, versions = clashing
    _main_takes_the_path(repo, versions, "# main's\n")
    before, planner = _heads(repo), _Planner()

    turns = _pass(clashing, forge, _rows("GRPH-1"), planner=planner)

    assert _moved(repo, before) == ["gb/w-1"] and planner.bounced() == []
    assert turns.poll == ["GRPH-1"]
    names = _git(repo, "ls-tree", "-r", "--name-only", "origin/gb/w-1", "--", _V).split()
    assert names == [f"{_V}/0001.py", f"{_V}/0003_pr1.py"]
    assert _merged_heads(repo, "gb/w-1") == ["0003"]
    # main's file at that path is main's own, untouched by the merge.
    assert "# main's" in _git(repo, "show", f"origin/main:{_V}/0002_pr1.py")

    # The next pass: it fits main's head and is not rewritten again.
    again = _heads(repo)
    turns = _pass(clashing, forge, _rows("GRPH-1"), turns=turns, planner=planner)
    assert _moved(repo, again) == [] and turns.item == "GRPH-1"


def test_the_same_bytes_at_the_same_path_are_one_migration(clashing, forge):
    """main's file is byte for byte the branch's: nothing clashes, and the turn goes on."""
    repo, versions = clashing
    _main_takes_the_path(repo, versions, "")
    before = _heads(repo)

    turns = _pass(clashing, forge, _rows())

    # gb/w-1 merges as it is, with one head. gb/w-2 is the first that clashes.
    assert _merged_heads(repo, "gb/w-1") == ["0002"]
    assert _moved(repo, before) == ["gb/w-2"]
    assert [r["id"] for r in turns.held] == ["GRPH-2", "GRPH-3"]


def test_a_same_path_file_the_merge_base_has_is_an_edit_not_an_addition():
    from gbfleet import migration_renumber as renumber

    path = f"{_V}/0002_x.py"
    fork = {f"{_V}/0001.py": _mig("0001", None), path: _mig("0002", "0001")}
    base = {**fork, f"{_V}/0003_y.py": _mig("0003", "0002")}
    head = {**fork, path: _mig("0002", "0001", "# edited\n"),
            f"{_V}/0003_z.py": _mig("0003", "0002")}

    assert renumber.new_on_branch(base, head, fork) == [f"{_V}/0003_z.py"]
    where, planned = renumber.standing(base, head, fork)
    assert where == "clashes" and planned.refused.startswith(renumber.REFUSE_PREFIX)
    # Without the merge-base nothing is called new that the base has: the rule before.
    assert renumber.new_on_branch(base, {**base, path: head[path]}) == []


def test_the_same_body_on_another_parent_is_the_bases_migration_not_a_new_one():
    from gbfleet import migration_renumber as renumber

    path = f"{_V}/0003_x.py"
    fork = {f"{_V}/0001.py": _mig("0001", None)}
    base = {**fork, f"{_V}/0002_y.py": _mig("0002", "0001"), path: _mig("0003", "0002")}
    head = {**fork, path: _mig("0003", "0001")}

    assert renumber.new_on_branch(base, head, fork) == []
    assert renumber.standing(base, head, fork) == ("none", None)


def test_a_same_path_file_with_no_number_is_left_to_the_merge_check():
    from gbfleet import migration_renumber as renumber

    fork = {f"{_V}/0001.py": _mig("0001", None)}
    base = {**fork, f"{_V}/abc.py": _mig("abc", "0001", "# main's\n")}
    head = {**fork, f"{_V}/abc.py": _mig("abc", "0001")}

    assert renumber.standing(base, head, fork) == ("unknown", None)


def test_a_refused_renumber_goes_back_with_its_reason(clashing, forge):
    repo, versions = clashing
    _git(repo, "checkout", "-q", "gb/w-1")
    (versions / "0001.py").write_text(_mig("0001", None, "# edited\n"))
    _commit(repo, "edit an old one")
    _push(repo, "gb/w-1")
    _git(repo, "checkout", "-q", "main")
    before, planner = _heads(repo), _Planner()

    _pass(clashing, forge, _rows(), planner=planner)

    [bounce] = planner.bounced()
    assert bounce["id"] == "GRPH-1"
    assert bounce["reason"].startswith("migration could not be renumbered")
    assert _moved(repo, before) == ["gb/w-2"]


@pytest.mark.parametrize("who", ["builder", "reviewer"])
def test_a_branch_somebody_is_on_is_not_rewritten(clashing, forge, who):
    repo, _ = clashing
    before, rows, live = _heads(repo), _rows(), []
    if who == "builder":
        live = [SimpleNamespace(branch="gb/w-1", held_items=[])]
    else:
        rows[0]["review_claimed_by"] = "GRPH-A9"

    turns = _pass(clashing, forge, rows, live=live)

    assert _moved(repo, before) == []
    assert [r["id"] for r in turns.held] == list(ITEMS)


def test_the_drain_renumbers_a_review_row_on_a_pass(
        clashing, forge, tmp_path, scripts, state, monkeypatch):
    from gbfleet.supervisor import WaveBase

    repo, _ = clashing
    forge.repo = repo
    forge.ci = {f"gb/w-{n}": "red" for n in (1, 2, 3)}
    monkeypatch.setattr(until, "resolve_wave_base", lambda repo, client=None, *, base_branch="":
                        WaveBase(ref="origin/main", source="head", note="test base"))
    monkeypatch.setattr(propose_mod, "find", lambda: None)
    rows = [{**r, "line_id": "GRPH-L1", "claimed_by": "GRPH-A1", "review_claimed_by": ""}
            for r in _rows()]
    workspace = tmp_path / "ws"
    planner, supervisor = _clients(
        workspace, review=rows, clusters=1, cluster_items=[["GRPH-9"]], sticky_clusters=True,
        item_details={r["id"]: r for r in rows})
    before = _heads(repo)
    passes: list[Wave] = []
    real = until_merge.migration_turns

    def _once(*a, **k):
        got = real(*a, **k)
        passes.append(got.waits)
        return got

    monkeypatch.setattr(until, "migration_turns", _once)

    until.run(repo, _factory(scripts, "works_then_exits"), planner, supervisor, api_key=KEY,
              server="http://gb.invalid", adapter="fake", state=state, workspace=workspace,
              poll=0, sleep=lambda _: None, empty_ticks=1,
              limits=until.Limits(max_workers=1, max_children=1))

    assert _moved(repo, before) == ["gb/w-1"]
    assert any("GRPH-1" in line for waits in passes for line in waits)
