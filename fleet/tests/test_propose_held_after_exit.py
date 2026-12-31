"""GRPH-3527 — a review row with no PR gets one, whoever built it and whenever.

Sabotage: drop the `propose_unlinked_reviews` call in `until.run` and the loop test fails;
drop the `_undeclared_on` gate and the still-undeclared test opens a PR; call `_pr_opened`
from the proposal pass with the reviewer shortcut left on and the non-PR-refusal tests
open nothing and log nothing.
"""
from __future__ import annotations

import subprocess
from pathlib import Path
from types import SimpleNamespace

import pytest

from gbfleet import propose as propose_mod
from gbfleet import until
from gbfleet.supervisor import Wave
from gbfleet.until import run
from gbfleet.until_review import propose_unlinked_reviews

from tests.test_supervisor import KEY, _factory
from tests.test_until import _clients

URL = "https://github.com/o/r/pull/9"
# A verdict a reviewer can clear. Not `pr_missing`, so it must not skip the open.
_OTHER_REFUSAL = {"kind": "note", "detail": "refused at `done` (adversarial): nope"}


def _git(repo: Path, *args: str) -> str:
    return subprocess.run(
        ["git", *args], cwd=repo, capture_output=True, text=True, check=True,
    ).stdout.strip()


@pytest.fixture
def pushed(git_repo: Path, tmp_path: Path):
    """`gb/held`: two files changed, pushed to a bare origin. No child, no PR."""
    origin = tmp_path / "origin.git"
    _git(git_repo, "init", "-q", "--bare", str(origin))
    _git(git_repo, "remote", "add", "origin", str(origin))
    base = _git(git_repo, "rev-parse", "--abbrev-ref", "HEAD")
    _git(git_repo, "push", "-q", "origin", base)
    _git(git_repo, "checkout", "-q", "-b", "gb/held")
    for name in ("one.py", "two.py"):
        (git_repo / name).write_text("x = 1\n")
    _git(git_repo, "add", "one.py", "two.py")
    _git(git_repo, "commit", "-q", "-m", "GRPH-1: real work")
    _git(git_repo, "push", "-q", "origin", "gb/held")
    _git(git_repo, "checkout", "-q", base)
    return git_repo, base


@pytest.fixture
def forge(monkeypatch):
    """A forge that answers `prior`, records each PR asked for, and says what it could not."""
    state = SimpleNamespace(prior={}, unread="", opened=[])

    def _propose(repo, branch, base, **kw):
        state.opened.append(branch)
        return propose_mod.Proposed(branch=branch, url=URL, ok=True)

    monkeypatch.setattr(propose_mod, "find", lambda: "/usr/bin/gh")
    monkeypatch.setattr(propose_mod, "on_gitlab", lambda repo: False)
    monkeypatch.setattr(propose_mod, "lookup_pr", lambda *a, **k: (state.prior, state.unread))
    monkeypatch.setattr(propose_mod, "propose", _propose)
    return state


class _Planner:
    allowed = frozenset({"get_item_details"})

    def __init__(self, touchpoints):
        self.touchpoints = touchpoints
        self.posted: list[dict] = []

    def call(self, tool, **kw):
        if tool != "get_item_details":
            return {}
        return {"id": kw["id"], "status": "review", "touchpoints": self.touchpoints}

    def post_observation(self, **kw):
        self.posted.append(kw)


def _row(branch="gb/held"):
    return {"id": "GRPH-1", "status": "review", "branch": branch, "evidence": []}


def _pass(pushed, planner, row, live=(), logged=None, wave=None):
    repo, base = pushed
    return propose_unlinked_reviews(
        planner, wave or Wave(), [row], repo, base, list(live),
        set() if logged is None else logged, [])


def _said(monkeypatch) -> list[str]:
    from gbfleet import observe

    said: list[str] = []
    real = observe.emit

    def capture(event, **fields):
        said.append(str(fields.get("detail") or ""))
        return real(event, **fields)

    monkeypatch.setattr(observe, "emit", capture)
    return said


def test_declared_after_the_builder_exited_opens_the_pr_in_a_run_that_never_saw_it(
        pushed, forge):
    planner = _Planner(["one.py", "two.py"])
    row = _row()

    assert _pass(pushed, planner, row) == set()

    assert forge.opened == ["gb/held"]
    assert [p["kind"] for p in planner.posted] == ["pr_opened"]
    # The link is on the row, so the same poll does not open it twice.
    _pass(pushed, planner, row)
    assert forge.opened == ["gb/held"]


def test_a_branch_only_origin_holds_is_still_proposed(pushed, forge):
    repo, _ = pushed
    _git(repo, "branch", "-D", "gb/held")

    assert _pass(pushed, _Planner(["one.py", "two.py"]), _row()) == set()
    assert forge.opened == ["gb/held"]


def test_a_file_still_undeclared_holds_the_ticket_again_and_names_it(pushed, forge):
    planner = _Planner(["one.py"])

    assert _pass(pushed, planner, _row()) == {"GRPH-1"}

    assert forge.opened == []
    assert [p["kind"] for p in planner.posted] == ["undeclared_held"]
    assert "two.py" in planner.posted[0]["reason"]


@pytest.mark.parametrize("state", ["CLOSED", "MERGED"])
def test_a_merged_or_closed_pr_is_not_proposed_again(pushed, forge, monkeypatch, state):
    forge.prior = {"state": state, "number": 4, "url": URL, "head": "a" * 40}
    said = _said(monkeypatch)

    assert _pass(pushed, _Planner(["one.py", "two.py"]), _row()) == {"GRPH-1"}

    assert forge.opened == []
    assert any(f"already has a {state.lower()} PR #4" in line for line in said), said


def test_an_unaskable_forge_opens_nothing_and_says_so(pushed, forge, monkeypatch):
    forge.unread = "HTTP 502 Bad Gateway"
    said = _said(monkeypatch)

    assert _pass(pushed, _Planner(["one.py", "two.py"]), _row()) == {"GRPH-1"}

    assert forge.opened == []
    assert any("could not be asked" in line and "502" in line for line in said), said


@pytest.mark.parametrize("branch, words", [
    ("", "no branch recorded"),
    ("gb/nowhere", "not in this clone or on origin"),
])
def test_a_ticket_that_cannot_be_proposed_is_named_with_the_reason(
        pushed, forge, monkeypatch, branch, words):
    said = _said(monkeypatch)

    _pass(pushed, _Planner(["one.py"]), _row(branch))

    assert forge.opened == []
    assert any("GRPH-1" in line and words in line for line in said), said


def test_a_live_child_on_the_branch_is_left_alone(pushed, forge):
    child = SimpleNamespace(branch="gb/held", running=True, held_items=[], returncode=None)
    child.poll = lambda: None
    from gbfleet import until_review

    if until_review._exited(child):
        pytest.skip("this double does not read as live")
    _pass(pushed, _Planner(["one.py", "two.py"]), _row(), live=[child])
    assert forge.opened == []


def test_lookup_pr_tells_no_pr_from_a_forge_that_did_not_answer(git_repo, monkeypatch):
    def _answer(code, out="", err=""):
        monkeypatch.setattr(
            propose_mod, "_pr_list_head",
            lambda *a, **k: subprocess.CompletedProcess([], code, out, err))
        return propose_mod.lookup_pr(git_repo, "gb/x")

    monkeypatch.setattr(propose_mod, "on_gitlab", lambda repo: False)
    assert _answer(0, "[]") == ({}, "")
    assert _answer(1, err="HTTP 502") == ({}, "HTTP 502")


def test_an_earlier_non_pr_refusal_still_opens_the_pr(pushed, forge):
    """The reviewer shortcut used to put this row in ready and open nothing."""
    planner = _Planner(["one.py", "two.py"])
    row = {**_row(), "evidence": [_OTHER_REFUSAL]}

    assert _pass(pushed, planner, row) == set()

    assert forge.opened == ["gb/held"]
    assert [p["kind"] for p in planner.posted] == ["pr_opened"]


def test_an_earlier_non_pr_refusal_whose_open_fails_is_named(
        pushed, forge, monkeypatch):
    """A failed open is a wait with a reason, not a silent ready row."""
    def _fail(repo, branch, base, **kw):
        return propose_mod.Proposed(branch=branch, reason="HTTP 502 Bad Gateway")

    monkeypatch.setattr(propose_mod, "propose", _fail)
    said = _said(monkeypatch)
    row = {**_row(), "evidence": [_OTHER_REFUSAL]}

    assert _pass(pushed, _Planner(["one.py", "two.py"]), row) == {"GRPH-1"}

    assert any("GRPH-1" in line and "502" in line for line in said), said


def test_the_drain_opens_a_refused_row_while_it_has_other_work_to_staff(
        pushed, forge, tmp_path, scripts, state, monkeypatch):
    """Same drain as the loop test, with an earlier refusal that is not `pr_missing`."""
    from gbfleet.supervisor import WaveBase

    repo, base = pushed
    monkeypatch.setattr(until, "resolve_wave_base", lambda repo, client=None, *, base_branch="":
                        WaveBase(ref=base, source="head", note="test base"))
    row = {**_row(), "line_id": "GRPH-L1", "touchpoints": ["one.py", "two.py"],
           "claimed_by": "GRPH-A1", "review_claimed_by": "",
           "evidence": [_OTHER_REFUSAL]}
    workspace = tmp_path / "ws"
    planner, supervisor = _clients(
        workspace, review=[row], clusters=1, cluster_items=[["GRPH-2"]], sticky_clusters=True,
        item_details={"GRPH-1": row})

    run(repo, _factory(scripts, "works_then_exits"), planner, supervisor, api_key=KEY,
        server="http://gb.invalid", adapter="fake", state=state, workspace=workspace,
        poll=0, sleep=lambda _: None, empty_ticks=1,
        limits=until.Limits(max_workers=1, max_children=1))

    assert forge.opened[:1] == ["gb/held"], forge.opened


def test_the_drain_opens_it_while_it_has_other_work_to_staff(
        pushed, forge, tmp_path, scripts, state, monkeypatch):
    """`_pr_opened` ran only with no worker wanted, so a busy or capped run never got there."""
    from gbfleet.supervisor import WaveBase

    repo, base = pushed
    monkeypatch.setattr(until, "resolve_wave_base", lambda repo, client=None, *, base_branch="":
                        WaveBase(ref=base, source="head", note="test base"))
    row = {**_row(), "line_id": "GRPH-L1", "touchpoints": ["one.py", "two.py"],
           "claimed_by": "GRPH-A1", "review_claimed_by": ""}
    workspace = tmp_path / "ws"
    planner, supervisor = _clients(
        workspace, review=[row], clusters=1, cluster_items=[["GRPH-2"]], sticky_clusters=True,
        item_details={"GRPH-1": row})

    run(repo, _factory(scripts, "works_then_exits"), planner, supervisor, api_key=KEY,
        server="http://gb.invalid", adapter="fake", state=state, workspace=workspace,
        poll=0, sleep=lambda _: None, empty_ticks=1,
        limits=until.Limits(max_workers=1, max_children=1))

    # Before any child was started: work was still wanted, so only the new pass ran.
    assert forge.opened[:1] == ["gb/held"], forge.opened
