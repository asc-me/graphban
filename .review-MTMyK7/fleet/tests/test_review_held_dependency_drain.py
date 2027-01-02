"""GRPH-2426: a review row the server will not release takes no reviewer slot.

Seen on graphban-control, drain GBC-P24 (`until --prd GBC-P24 --merge --max-workers 3`):
GBC-405 sat in `review` with a dependency on GBC-485 (`backlog`). `claim_review` answered
`claimed=false` for it every time ("depends on GBC-485, which isn't done"). Every pass logged
`review_hold_stale`, spawned three review-only children that each exited holding nothing,
and ended `review-unsigned` — about 82M tokens over 120 passes — while nine ready items of
the PRD were never delegated: GBC-405's review occupation held their clusters, so `need`
read 0 and the reviewer branch was the only spawner.

Sabotage (each fails the first test):
- `_review_refused_rows` returns `{}` (drop the held-reason record): a review-only seat is
  minted for GRPH-405 and the run ends `review-unsigned`.
- `review_refusal` returns "": the same.
"""
from __future__ import annotations

import json
from pathlib import Path

import pytest

from gbfleet import drain_outcome, until
from gbfleet.supervisor import Limits
from gbfleet.until import run

from tests.test_supervisor import KEY, _factory
from tests.test_until import _clients

HELD = "GRPH-405"
DEP = "GRPH-485"
READY = ("GRPH-404", "GRPH-406")
WHY = f"dependencies_open: depends on {DEP}, which is not done"

HELD_ROW = {"id": HELD, "status": "review", "claimed_by": "GRPH-A0",
            "review_claimed_by": "", "branch": "gb/held", "evidence": []}


def _held_details(blocked_by=(DEP,)):
    return {"status": "review", "review_claimed_by": "", "blocker": "",
            "brief": {"lane": {"value": "backend", "basis": []},
                      "tier": {"value": "cheap", "basis": "none"},
                      "text": "held", "blocked_by": list(blocked_by)}}


@pytest.fixture(autouse=True)
def _fresh_repeats():
    until._refusals_said.clear()
    until._stale_holds.clear()
    until._contention.clear()
    yield
    until._refusals_said.clear()
    until._stale_holds.clear()
    until._contention.clear()


@pytest.fixture
def events(monkeypatch):
    seen: list[tuple[str, dict]] = []
    real = until.observe.emit

    def emit(name, **f):
        seen.append((name, f))
        return real(name, **f)

    monkeypatch.setattr(until.observe, "emit", emit)
    return seen


def test_a_dependency_held_review_row_builds_the_ready_items_and_spawns_no_reviewer(
    git_repo: Path, tmp_path: Path, scripts, state: Path, events,
):
    """THE REGRESSION. One dependency-held review row and two ready items, three slots: both
    ready items are delegated, no review-only seat is minted, and the exit names the
    server's reason instead of `review-unsigned`."""
    workspace = tmp_path / "ws"
    delegations: list[dict] = []
    minted: list[dict] = []
    planner, supervisor = _clients(
        workspace, clusters=2, cluster_items=[[READY[0]], [READY[1]]],
        sticky_clusters=True, drop_delegated=True, delegations=delegations,
        review=[dict(HELD_ROW)], item_details={HELD: _held_details()}, minted_args=minted,
    )
    result = run(
        git_repo, _factory(scripts, "works_then_exits"), planner, supervisor,
        api_key=KEY, server="http://gb.invalid", adapter="fake", state=state,
        workspace=workspace, poll=0, sleep=lambda _: None, empty_ticks=3,
        limits=Limits(max_workers=3, max_children=6),
    )
    assert sorted(d["id"] for d in delegations) == sorted(READY), delegations
    assert not [m for m in minted if m.get("review_only")], minted
    assert result.reason != "review-unsigned", result.detail
    line = until.withheld_line(HELD, WHY)
    assert line in (result.waits or []), result.waits
    assert line in result.wave.review_waits
    # Recorded once, with its reason — not once per poll.
    said = [f["detail"] for n, f in events if n == "review_withheld"]
    assert said == [f"no reviewer for: {HELD} ({WHY})"], said


def test_the_reason_is_read_once_and_again_only_after_the_recheck_interval():
    """Recorded once as held; no further read (and no reviewer) until the interval passes,
    and a re-read that finds the dependency done gives the row back to review."""
    reads: list[str] = []
    state = {"blocked_by": [DEP]}

    class _P:
        def call(self, tool, **kw):
            assert tool == "get_item_details"
            reads.append(kw["id"])
            return {"id": kw["id"], **_held_details(state["blocked_by"])}

    memo: dict = {}
    t = [1000.0]
    got = until._review_refused_rows(_P(), [dict(HELD_ROW)], memo, now=lambda: t[0])
    assert got == {HELD: WHY} and reads == [HELD]

    t[0] += until.HOLD_RECHECK_SECONDS - 1
    assert until._review_refused_rows(_P(), [dict(HELD_ROW)], memo, now=lambda: t[0]) == {
        HELD: WHY}
    assert reads == [HELD]

    state["blocked_by"] = []
    t[0] += 2
    assert until._review_refused_rows(_P(), [dict(HELD_ROW)], memo, now=lambda: t[0]) == {}
    assert reads == [HELD, HELD]


def test_a_row_somebody_is_reviewing_or_that_says_nothing_is_reviewable():
    assert until.review_refusal({**_held_details(), "review_claimed_by": "GRPH-A3"}) == ""
    assert until.review_refusal({**_held_details(), "brief": {}}) == ""
    assert until.review_refusal({**_held_details(), "status": "next"}) == ""
    assert until.review_refusal(_held_details()) == WHY

    class _Down:
        def call(self, tool, **kw):
            raise until.ServerUnreachable("get_item_details", "timeout")

    assert until._review_refused_rows(_Down(), [dict(HELD_ROW)], {}) == {}


# --- the hold: a withheld review row does not keep ready siblings from being built --------

class _HeldCluster:
    """GBC-P24's shape: the server's cluster is held by GRPH-405's review occupation and
    `held` names the ready siblings it stripped."""

    def __init__(self, blocked_by=(DEP,)):
        self.blocked_by = list(blocked_by)
        self.delegated: list[str] = []

    def call(self, tool, **kw):
        if tool == "collision_clusters":
            return {"clusters": [{
                "items": [HELD], "held_by": ["review"],
                "held_because": [{"reserved": "review", "by": HELD,
                                  "holds": ["fleet/x.py"], "held": list(READY),
                                  "live_holder": None, "lapse": "age", "lapses_in": None}],
            }], "total": 1}
        if tool == "get_item_details":
            if kw["id"] == HELD:
                return {"id": HELD, "claimed_by": "", "touchpoints": ["fleet/x.py"],
                        **_held_details(self.blocked_by)}
            return {"id": kw["id"], "status": "next", "blocker": "", "claimed_by": "",
                    "review_claimed_by": "", "touchpoints": ["fleet/x.py"],
                    "brief": {"lane": {"value": "backend"}, "tier": {"value": "cheap"},
                              "blocked_by": []}}
        if tool == "related_work":
            return {"results": []}
        if tool == "delegate":
            self.delegated.append(kw["id"])
            return {"enrolment_code": "WORKER-X", "bound_only": True}
        if tool == "fleet_status":
            return {"agents": []}
        raise AssertionError(tool)


def test_a_withheld_review_hold_frees_its_siblings_and_leaves_itself_out(tmp_path, events):
    server = _HeldCluster()
    got = until._lift_stale_review_holds(server, server.call("collision_clusters"))
    (freed,) = got["clusters"]
    assert "held_by" not in freed
    assert freed["items"] == list(READY)

    assert until._wanted_workers(server, server, live_n=0, max_workers=3) == 1
    seed, _code, _want = until._delegate_next(
        server, "GRPH-A1", "w", set(), None, repo=tmp_path, base="", bound_out={})
    assert seed in READY and server.delegated == [seed]
    stale = [f["detail"] for n, f in events if n == "review_hold_stale"]
    assert stale and "withheld from every reviewer" in stale[0] and DEP in stale[0]


def test_an_unstaffed_review_hold_with_no_refusal_stays_held(events):
    """The GRPH-1832 arm is unchanged: a review row anyone may take keeps its occupation."""
    server = _HeldCluster(blocked_by=())
    assert until._wanted_workers(server, server, live_n=0, max_workers=3) == 0
    got = until._lift_stale_review_holds(server, server.call("collision_clusters"))
    assert got["clusters"][0]["held_by"] == ["review"]
    assert got["clusters"][0]["review_unstaffed"] is True


# --- the summary names the reason ----------------------------------------------------------

def test_the_drain_notice_names_the_refusal_not_only_review_unsigned():
    out = drain_outcome.classify(
        "idle-with-waits", [drain_outcome.OpenItem(id=HELD, status="review")],
        review_waits=[until.withheld_line(HELD, WHY)])
    assert out.state == drain_outcome.STALLED
    assert out.reasons[HELD] == f"review withheld by the server ({WHY})"


# --- backing off ---------------------------------------------------------------------------

def test_reviewer_retries_and_fruitless_passes_back_off_longer_each_time():
    retry = [until.review_retry_backoff(n) for n in range(0, 6)]
    assert retry[0] == 0 and retry[1] < retry[2] < retry[3]
    assert retry[-1] == until.REVIEW_RETRY_BACKOFF_MAX_S
    passes = [until.fruitless_backoff(n) for n in range(0, 8)]
    assert passes[0] == 0 and passes[1] < passes[2] < passes[3]
    assert passes[-1] == until.FRUITLESS_BACKOFF_MAX_S


def test_fruitless_passes_count_up_and_any_claim_resets(tmp_path):
    path = tmp_path / "fruitless-passes.json"
    assert until.fruitless_passes(path) == 0
    assert until.record_pass(path, spawned=3, claimed=False) == 1
    assert until.record_pass(path, spawned=3, claimed=False) == 2
    assert until.fruitless_passes(path) == 2
    assert until.record_pass(path, spawned=1, claimed=True) == 0
    assert until.record_pass(path, spawned=2, claimed=False) == 1
    assert until.record_pass(path, spawned=0, claimed=False) == 0
    path.write_text("not json")
    assert until.fruitless_passes(path) == 0


def test_a_pass_after_fruitless_passes_waits_before_it_starts(
    git_repo: Path, tmp_path: Path, scripts, state: Path, events,
):
    """Two fruitless passes recorded: the next run sleeps `fruitless_backoff(2)` before its
    loop, says so, and — spawning nothing — resets the count."""
    path = until.fruitless_path(git_repo, state)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps({"count": 2}))
    workspace = tmp_path / "ws"
    planner, supervisor = _clients(workspace)
    slept: list[float] = []
    run(git_repo, _factory(scripts, "works_then_exits"), planner, supervisor,
        api_key=KEY, server="http://gb.invalid", adapter="fake", state=state,
        workspace=workspace, poll=0, sleep=slept.append, empty_ticks=1)
    assert until.fruitless_backoff(2) in slept, slept
    assert [n for n, _ in events if n == "fruitless_backoff"]
    assert until.fruitless_passes(path) == 0


def test_a_pass_whose_reviewers_all_claim_nothing_is_recorded_fruitless(
    git_repo: Path, tmp_path: Path, scripts, state: Path,
):
    """Reviewers spawned for a reviewable row that each exit holding nothing: the run ends
    `review-unsigned`, each retry after the first waited longer, and the pass is counted."""
    workspace = tmp_path / "ws"
    row = dict(HELD_ROW, id="GRPH-9")
    planner, supervisor = _clients(workspace, review=[row])
    slept: list[float] = []
    result = run(git_repo, _factory(scripts, "works_then_exits"), planner, supervisor,
                 api_key=KEY, server="http://gb.invalid", adapter="fake", state=state,
                 workspace=workspace, poll=0, sleep=slept.append, empty_ticks=3,
                 limits=Limits(max_workers=1))
    assert result.reason == "review-unsigned", result.detail
    backoffs = [s for s in slept if s >= until.REVIEW_RETRY_BACKOFF_S]
    assert backoffs and backoffs == sorted(backoffs), slept
    assert until.fruitless_passes(until.fruitless_path(git_repo, state)) == 1
