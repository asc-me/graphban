"""GRPH-3528 — a review PR whose migration number main has taken is renumbered by the drain.

Sabotage: drop the `migration_turns` call in `until.run` and the drain test fails; make the
pass renumber every clashing row and the three-PR test fails.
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
CLASH_LOG = (
    "E   alembic.util.exc.CommandError: Multiple head revisions are present for 'head'\n"
    "FAILED tests/a.py::test_a - alembic.util.exc.CommandError: Multiple head revisions\n"
    "ERROR tests/b.py::test_b - alembic.util.exc.CommandError: Mul...\n"
    "2 failed, 1 passed in 1.00s\n")
OTHER_FAILURES = (
    "FAILED tests/c.py::test_c - AssertionError: nope\n",
    "FAILED tests/test_api.py::test_create - AssertionError: Multiple heads expected\n",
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


@pytest.mark.parametrize("ci", ["pending", "red"])
def test_one_of_three_is_renumbered_and_the_others_wait_by_name(clashing, forge, ci):
    """Before CI has failed, or after: the first in review order, and only it."""
    repo, _ = clashing
    forge.ci = {f"gb/w-{n}": ci for n in (1, 2, 3)}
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


@pytest.mark.parametrize("tail", OTHER_FAILURES)
def test_a_red_run_with_another_failure_is_left_to_be_sent_back(clashing, forge, monkeypatch, tail):
    repo, _ = clashing
    forge.ci = {"gb/w-1": "red"}
    forge.logs = {"gb/w-1": CLASH_LOG + tail}
    before, planner, rows = _heads(repo), _Planner(), _rows("GRPH-1")

    turns = _pass(clashing, forge, rows, planner=planner)

    assert turns.held == [] and _moved(repo, before) == []
    monkeypatch.setattr(until_merge, "failed_test_summary", lambda *a: "")
    _ready, _waiting, blocked = until_merge._ci_attested(
        rows, repo, set(), planner=planner, base="origin/main")
    assert [r["id"] for r in blocked] == ["GRPH-1"]
    assert [b["id"] for b in planner.bounced()] == ["GRPH-1"]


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
