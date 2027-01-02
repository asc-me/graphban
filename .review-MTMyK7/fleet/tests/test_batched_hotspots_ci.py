"""GRPH-2454 (GRPH-P125, Batched hotspots part 5). "If CI fails on one item in a batch, only
that item goes back, to the same worker if its session is still warm; the other items in the
batch carry on through review and merge."

Red CI is read per review row, on that row's own branch, so a red head on one batch item
bounces that item and no other. What a batch changed is what the drain knew about the items
that are NOT the seed: nothing tied them to the worker that holds them, and the worker's
session was only ever recorded on the seed. Three things are pinned here:

- the two-item story: the drain batches A and B onto one worker, CI fails on B, B alone is
  bounced and A is handed to a reviewer; when the worker has exited, B's rework names the
  worker's own session and resumes it;
- a mate sent back while its worker is still building the next item is not seated on a
  second child, and is released with the seed when the worker exits (`_follow_batch`);
- the exit report records the worker's session on every mate THAT WORKER claimed, and on no
  item it never held (`supervisor._report_batch_sessions`); a second rework naming a session
  a live child is already resuming waits for that child (`_session_holder`).

Each batch item is built on a branch of its own (GRPH-2453), which is why CI can answer
for one item and not the other. These tests ask `_delegate_next` for a cap by name, and the
loop test sets the constant (`BATCH_CAP`), so they do not depend on the default.

Sabotage, each run against this file:
- In `_delegate_next`, drop the `batch_mates` call ("disable batching"): the two-item test
  fails (no batch, so no second item for CI to fail on), and with it the live-worker test
  and the loop test.
- In `until_merge._ci_attested`, bounce every row of the list once one is red: the two-item
  test fails (A is sent back with B).
- In `supervisor._report_exits`, drop the `_report_batch_sessions` call: the two-item test
  fails (B's attempt record never gets the worker's session, so its rework would start
  fresh), and the three exit-report tests.
- In `_report_batch_sessions`, drop the `item not in claimed` check: the exit-report test
  fails (a session is recorded on an item the worker never held).
- In `_report_batch_sessions`, take the batch's first item as the one the exit post
  covered (`own = batch[0][0]`): the own-roster-row test fails (the seed gets no session).
- In `_follow_batch`, drop `owners[item] = child`: the live-worker test fails (the mate is
  released when some other child exits, then seated on a second child while its worker
  runs), and the two-item and loop tests.
- In `until._loop`'s `failover`, drop the `_follow_batch` call: the loop test fails.
- In `_delegate_next`, drop the `_session_holder` check: the one-writer test fails.
- In `_spawn_one`, drop the `resumed_session` mark: the resumed-child test fails.
"""
from __future__ import annotations

from datetime import timedelta
from pathlib import Path
from types import SimpleNamespace

from gbfleet import observe, until, until_delegate, until_merge, warm
from gbfleet.seat import Seat
from gbfleet.supervisor import Limits, _report_exits
from gbfleet.until import _ci_attested, _delegate_next
from gbfleet.until_delegate import _follow_batch, _release_delegated
from gbfleet.until_merge import CI_RED_BOUNCE

from tests.test_batched_hotspots import _Planner, _drain, _item
from tests.test_warm_rework import NOW, SESSION, _Drain, _rework, fake  # noqa: F401

F1 = "fleet/src/gbfleet/until.py"
F2 = "fleet/src/gbfleet/warm.py"
HEADS = {"A": "a" * 40, "B": "b" * 40}


class _Ledger(_Planner):
    """The batch planner, plus the writes the red-CI path and the exit report make."""

    def __init__(self, clusters, details):
        super().__init__(clusters, details)
        self.writes: list[tuple[str, dict]] = []
        self.posts: list[dict] = []
        self.roster: list[dict] = []

    def call(self, tool, **kw):
        if tool == "bounce":
            self.writes.append((tool, dict(kw)))
            self.details[kw["id"]].update(status="next", bounce_reason=kw["reason"])
            return {}
        if tool == "update_item":
            self.writes.append((tool, dict(kw)))
            return {}
        return super().call(tool, **kw)

    def fleet_status(self, **_kw):
        return {"agents": list(self.roster)}

    def post_attempt(self, **payload):
        """What the server does with an exit post under a delegation: the session is on that
        delegation's item, and the item's brief hands it back."""
        self.posts.append(dict(payload))
        item = str(payload.get("delegation_id") or "").removeprefix("dlg_")
        if item in self.details and payload.get("session_id"):
            self.details[item]["brief"]["session"] = {
                "attempt_id": f"at_{item}", "session_id": payload["session_id"],
                "adapter": payload.get("adapter"), "last_turn_at": payload["last_turn_at"],
                "resumes": 0, "context_full": bool(payload.get("context_full"))}
        return {"id": f"at_{item}"}


def _pass(planner, delegated, *, cap=3, live=None, owners=None):
    flags: dict = {}
    seed, code, _want = _delegate_next(planner, "GRPH-P1", "w", delegated, None,
                                       repo=Path("."), base="", bound_out=flags,
                                       live=live, owners=owners, batch_cap=cap)
    return seed, code, flags


class _Worker:
    """The one child a batch seat starts: the roster shows it under the seed's seat."""

    def __init__(self, worktree: Path, *, item="A", branch="gb/w-a", running=True,
                 stdout="done"):
        self.running = running
        self.reported = False
        self.process = SimpleNamespace(poll=lambda: 0)
        self.stdout_text = lambda: stdout
        self.tail = lambda *a, **k: ""
        self.adapter, self.model, self.binary_version = "fake", "", ""
        self.seat_id, self.agent_id = "seat-A", "GRPH-A1"
        self.started_at, self.turn_budget, self.diff_shape = 0.0, None, None
        self.stopped_because = None
        self.branch, self.worktree = branch, worktree
        self.held_items, self.ever_held = [item], [item]
        self.assigned = {"item": item, "state": "claimed"}
        self.batch: tuple = ()
        self.resumed_session = ""


def _worker(tmp_path: Path, **kw) -> _Worker:
    return _Worker(tmp_path, **kw)


def _att(commit: str) -> dict:
    return {"kind": "attestation", "commit": commit, "adapter": "ci",
            "predicates": [{"name": "suite_green", "passed": True}]}


def _review_row(item: str, **extra) -> dict:
    return {"id": item, "status": "review", "branch": f"gb/w-{item.lower()}",
            "head_commit": HEADS[item], "evidence": [], **extra}


# ---- the two-item story ----------------------------------------------------------------------

def test_red_ci_on_one_batch_item_sends_only_that_item_back(tmp_path: Path, monkeypatch, fake):
    """A and B share a file and go to ONE worker. CI fails on B's branch and passes on A's:
    B is bounced, A goes to a reviewer, and nothing is written about A. When the worker has
    exited, B's rework is its own session, resumed."""
    monkeypatch.setattr(warm, "_now", lambda: NOW.timestamp())
    ledger = _Ledger([{"items": ["A", "B"]}], {"A": _item("A"), "B": _item("B")})
    delegated: set[str] = set()
    seed, code, flags = _pass(ledger, delegated, cap=2)
    assert [i for i, _code in flags["batch"]] == ["A", "B"], "one worker, two items"
    assert flags["batch_delegations"] == {"A": "dlg_A", "B": "dlg_B"}

    # The loop's half: the seat it builds, the child it starts, and who owns what.
    seat = Seat(code=code, server_url="http://s", api_key="k", item=seed,
                batch=tuple(tuple(pair) for pair in flags["batch"]))
    worker = _worker(tmp_path)
    owners: dict = {seed: worker}
    assert _follow_batch(worker, seat, flags, owners) == ["B"]
    assert worker.batch == (("A", "dlg_A"), ("B", "dlg_B"))
    assert owners == {"A": worker, "B": worker}

    # Built one after the other, each on its own branch, both in review. CI answers per
    # branch: red on B's head, green and attested on A's.
    for item in ("A", "B"):
        ledger.details[item].update(status="review", branch=f"gb/w-{item.lower()}")
    row_a = _review_row("A", evidence=[_att(HEADS["A"])])
    row_b = _review_row("B")
    verdicts = {"gb/w-a": ("green", HEADS["A"], ""), "gb/w-b": ("red", HEADS["B"], "fleet-tests")}
    monkeypatch.setattr(until_merge, "ci_verdict", lambda _repo, branch: verdicts[branch])
    monkeypatch.setattr(until_merge, "_rerun_transport_flake", lambda *a: False)
    monkeypatch.setattr(until_merge, "failed_test_summary",
                        lambda *a: "FAILED tests/test_b.py::test_it - AssertionError")
    ready, waiting, blocked = _ci_attested([row_a, row_b], tmp_path, set(),
                                           planner=ledger, agent_id="GRPH-P1")
    assert (ready, waiting, blocked) == ([row_a], [], [row_b]), "A is reviewable, B went back"
    assert [(tool, kw["id"]) for tool, kw in ledger.writes] == [("bounce", "B")]
    reason = ledger.writes[0][1]["reason"]
    assert reason.startswith(CI_RED_BOUNCE) and "tests/test_b.py::test_it" in reason
    assert ledger.details["A"]["status"] == "review" and not ledger.details["A"].get("bounce_reason")

    # The worker is done: the roster holds one row per seat it redeemed, from one worktree.
    worker.running = False
    ledger.roster = [
        {"id": "GRPH-A1", "worktree": str(tmp_path), "assigned": {"item": "A", "state": "claimed"}},
        {"id": "GRPH-A2", "worktree": str(tmp_path), "assigned": {"item": "B", "state": "claimed"}},
    ]
    _report_exits([worker], ledger)
    _release_delegated(delegated, owners, [worker], {})
    assert [p.get("delegation_id") for p in ledger.posts] == [None, "dlg_B"]
    mate = ledger.posts[1]
    assert (mate["session_id"], mate["adapter"]) == (SESSION, "fake") and mate["last_turn_at"]
    assert set(mate) == {"delegation_id", "adapter", "session_id", "last_turn_at",
                         "session_host"}, \
        "the run's cost and exit are reported once, on the worker's own row"

    # A has merged; B is offered again, alone, and its rework is the worker's session.
    ledger.details["A"]["status"] = "done"
    ledger.clusters = [{"items": ["B"]}]
    seed, _code, flags = _pass(ledger, delegated, cap=2, live=[], owners=owners)
    assert seed == "B" and "batch" not in flags
    rework = flags["rework"]
    assert rework.reason == reason and rework.session["session_id"] == SESSION
    decision = warm.decide(rework, "fake")
    assert decision.resume and decision.session_id == SESSION


# ---- the drain follows each mate's seat ------------------------------------------------------

def test_a_mate_sent_back_stays_with_its_worker_while_that_worker_runs(tmp_path: Path):
    """A, B and C on one worker: B and C each share a file with A and none with each other.
    A has merged, B came back on red CI, and the worker is still building C. B is not
    seated on a second child, not even when some other child exits; it is released, with the
    rest of the batch, when its worker does."""
    ledger = _Ledger([{"items": ["A", "B", "C"]}],
                     {"A": _item("A", tps=(F1, F2)), "B": _item("B", tps=(F1,)),
                      "C": _item("C", tps=(F2,))})
    delegated: set[str] = set()
    seed, code, flags = _pass(ledger, delegated)
    assert [i for i, _c in flags["batch"]] == ["A", "B", "C"]
    seat = Seat(code=code, server_url="http://s", api_key="k", item=seed,
                batch=tuple(tuple(pair) for pair in flags["batch"]))
    worker = _worker(tmp_path)
    owners: dict = {seed: worker}
    assert _follow_batch(worker, seat, flags, owners) == ["B", "C"]
    assert worker.batch == (("A", "dlg_A"), ("B", "dlg_B"), ("C", "dlg_C"))

    ledger.details["A"]["status"] = "done"
    ledger.details["B"].update(status="next", branch="gb/w-b",
                               bounce_reason=f"{CI_RED_BOUNCE} CI red at bbbbbbbbbbbb")
    ledger.details["C"].update(status="in_progress", branch="gb/w-c")
    ledger.clusters = [{"items": ["B", "C"]}]
    before = len(ledger.delegations)

    other = SimpleNamespace(running=False, branch="gb/w-other")
    _release_delegated(delegated, owners, [other], {})
    assert {"B", "C"} <= delegated, "another child's exit does not release this worker's items"
    assert _pass(ledger, delegated, live=[worker], owners=owners)[0] is None
    assert len(ledger.delegations) == before, "B is not seated on a second child"

    worker.running = False
    _release_delegated(delegated, owners, [worker], {})
    assert not delegated and not owners
    seed, _code, flags = _pass(ledger, delegated, live=[], owners=owners)
    assert seed == "B" and flags["rework"].reason.startswith(CI_RED_BOUNCE)


def test_a_seat_that_is_not_a_batch_is_followed_as_before(tmp_path: Path):
    worker = _worker(tmp_path)
    owners: dict = {"A": worker}
    plain = Seat(code="WORKER-A", server_url="http://s", api_key="k", item="A")
    assert _follow_batch(worker, plain, {}, owners) == []
    only = Seat(code="WORKER-A", server_url="http://s", api_key="k", item="A", bound_only=True,
                batch=(("A", "WORKER-A"), ("B", "WORKER-B")))
    assert _follow_batch(worker, only, {"batch_delegations": {"B": "dlg_B"}}, owners) == []
    assert worker.batch == () and owners == {"A": worker}


def test_the_loop_ties_the_mate_to_the_one_child(git_repo: Path, tmp_path: Path, scripts,
                                                 state: Path, monkeypatch):
    """Through `until.run`: the child started on the batch seat owns BOTH items, and carries
    the mate with the delegation its attempt record is addressed by."""
    monkeypatch.setattr(until_delegate, "BATCH_CAP", 2)
    seen: list = []
    real = until_delegate._follow_batch

    def spy(child, seat, flags, owners):
        got = real(child, seat, flags, owners)
        seen.append((got, child.batch, {k: v is child for k, v in owners.items()}))
        return got

    monkeypatch.setattr(until, "_follow_batch", spy)
    result, delegations, captured = _drain(git_repo, tmp_path, scripts, state)
    assert result.spawned == 1 and len(captured) == 1, result.detail
    assert len(seen) == 1
    mates, batch, owned = seen[0]
    assert mates == ["GRPH-8"] and [item for item, _d in batch] == ["GRPH-7", "GRPH-8"]
    assert owned == {"GRPH-7": True, "GRPH-8": True}


# ---- the worker's session, on every item it built --------------------------------------------

def test_the_exit_report_records_the_session_only_on_mates_this_worker_claimed(
        tmp_path: Path, monkeypatch, fake):
    """B was claimed from this worker's worktree. C's seat was told `taken`, D was claimed
    from some other worktree, and E's seat carried no delegation id: none of the three gets
    a record of a session that never worked on it, and each silence is said."""
    events: list[tuple[str, dict]] = []
    monkeypatch.setattr(observe, "emit", lambda name, **kw: events.append((name, kw)))
    ledger = _Ledger([], {})
    ledger.roster = [
        {"id": "GRPH-A1", "worktree": str(tmp_path), "assigned": {"item": "A", "state": "claimed"}},
        {"id": "GRPH-A2", "worktree": str(tmp_path), "assigned": {"item": "B", "state": "claimed"}},
        {"id": "GRPH-A3", "worktree": str(tmp_path), "assigned": {"item": "C", "state": "taken"}},
        {"id": "GRPH-A4", "worktree": str(tmp_path / "elsewhere"),
         "assigned": {"item": "D", "state": "claimed"}},
    ]
    worker = _worker(tmp_path, running=False)
    worker.batch = (("A", "dlg_A"), ("B", "dlg_B"), ("C", "dlg_C"), ("D", "dlg_D"), ("E", ""))
    _report_exits([worker], ledger)
    assert [p.get("delegation_id") for p in ledger.posts] == [None, "dlg_B"]
    assert ledger.posts[0]["enrolment_id"] == "seat-A" and ledger.posts[0]["session_id"] == SESSION
    assert ledger.posts[1]["session_id"] == SESSION
    assert [kw["item"] for name, kw in events if name == "batch_session_recorded"] == ["B"]
    quiet = [(kw["item"], kw["detail"]) for name, kw in events
             if name == "batch_session_unrecorded"]
    assert [item for item, _why in quiet] == ["C", "D", "E"]
    assert "no delegation id" in quiet[2][1]

    # Reported once: a second pass over the same exited child posts nothing.
    _report_exits([worker], ledger)
    assert len(ledger.posts) == 2


def test_the_item_the_exit_post_covered_is_read_from_the_childs_own_roster_row(
        tmp_path: Path, monkeypatch, fake):
    """Every seat of a batch registers from one worktree, and the roster matches a child on
    its worktree: the row it is matched under can be a mate's. The exit post then lands on
    B's seat, and it is A, the seed, that needs the session under its delegation."""
    ledger = _Ledger([], {})
    ledger.roster = [
        {"id": "GRPH-A1", "worktree": str(tmp_path), "assigned": {"item": "A", "state": "claimed"}},
        {"id": "GRPH-A2", "worktree": str(tmp_path), "assigned": {"item": "B", "state": "claimed"}},
    ]
    worker = _worker(tmp_path, running=False)
    worker.agent_id, worker.seat_id = "GRPH-A2", "seat-B"
    worker.assigned = {"item": "B", "state": "claimed"}
    worker.batch = (("A", "dlg_A"), ("B", "dlg_B"))
    _report_exits([worker], ledger)
    assert [(p.get("enrolment_id"), p.get("delegation_id")) for p in ledger.posts] == [
        ("seat-B", None), (None, "dlg_A")]

    # A roster that names no item for the child: the seat it was started on is the seed's.
    ledger.posts.clear()
    for row in ledger.roster:
        row["id"] = "somebody-else"
    worker = _worker(tmp_path, running=False)
    worker.assigned = None
    worker.batch = (("A", "dlg_A"), ("B", "dlg_B"))
    _report_exits([worker], ledger)
    assert [p.get("delegation_id") for p in ledger.posts] == [None, "dlg_B"]


def test_no_session_or_no_roster_records_nothing_on_the_mates(tmp_path: Path, monkeypatch, fake):
    from gbfleet.client import ServerUnreachable
    events: list[tuple[str, dict]] = []
    monkeypatch.setattr(observe, "emit", lambda name, **kw: events.append((name, kw)))
    ledger = _Ledger([], {})
    # The adapter reported no session: there is nothing to resume, for the seed or a mate.
    quiet = _worker(tmp_path, running=False, stdout="")
    quiet.batch = (("A", "dlg_A"), ("B", "dlg_B"))
    _report_exits([quiet], ledger)
    assert len(ledger.posts) == 1 and "session_id" not in ledger.posts[0]

    def down(**_kw):
        raise ServerUnreachable("roster read timed out")

    ledger.fleet_status = down
    worker = _worker(tmp_path, running=False)
    worker.batch = (("A", "dlg_A"), ("B", "dlg_B"))
    _report_exits([worker], ledger)
    assert [p.get("delegation_id") for p in ledger.posts] == [None, None]
    said = [kw["detail"] for name, kw in events if name == "batch_session_unrecorded"]
    assert len(said) == 1 and "could not be read" in said[0] and "B" in said[0]


# ---- one session, one writer -----------------------------------------------------------------

def _sent_back(item: str, *, session: str = SESSION, bounced: bool = True) -> dict:
    row = _item(item)
    row["brief"]["session"] = {"attempt_id": "at_1", "session_id": session, "adapter": "fake",
                               "last_turn_at": (NOW - timedelta(minutes=5)).isoformat(),
                               "resumes": 0, "context_full": False}
    if bounced:
        row["bounce_reason"] = "the downgrade drops the wrong column"
    return row


def test_a_second_rework_waits_while_a_live_child_is_resuming_the_same_session(monkeypatch):
    """A and B were built in one session and sent back at different times. A's rework is
    already running in that session; B's would resume it too. B waits, unmarked, and is
    seated the pass after that child exits."""
    events: list[tuple[str, dict]] = []
    monkeypatch.setattr(observe, "emit", lambda name, **kw: events.append((name, kw)))
    ledger = _Ledger([{"items": ["B"]}], {"B": _sent_back("B")})
    delegated: set[str] = set()
    resuming = SimpleNamespace(running=True, branch="gb/w-9", resumed_session=SESSION)
    assert _pass(ledger, delegated, live=[resuming])[0] is None
    assert not ledger.delegations and not delegated, "offered again on a later pass"
    said = [kw for name, kw in events if name == "redelegate_skipped_live_session"]
    assert len(said) == 1 and said[0]["item"] == "B" and "gb/w-9" in said[0]["detail"]

    resuming.running = False
    assert _pass(ledger, delegated, live=[resuming])[0] == "B"


def test_only_a_rework_of_that_session_waits(monkeypatch):
    live = [SimpleNamespace(running=True, branch="gb/w-9", resumed_session=SESSION)]
    for row in (_sent_back("B", session="another-session"), _sent_back("B", bounced=False),
                _item("B")):
        ledger = _Ledger([{"items": ["B"]}], {"B": row})
        assert _pass(ledger, set(), live=live)[0] == "B"
    # A fresh child resumes nothing, so it holds no session.
    fresh = [SimpleNamespace(running=True, branch="gb/w-9", resumed_session="")]
    ledger = _Ledger([{"items": ["B"]}], {"B": _sent_back("B")})
    assert _pass(ledger, set(), live=fresh)[0] == "B"


def test_a_resumed_child_carries_the_session_it_runs_in(tmp_path: Path, monkeypatch, fake):
    """`_spawn_one` marks the child a resume started, and no other: a fresh child, and the
    fresh child that follows a resume that started nothing, carry no session."""
    drain = _Drain(tmp_path, monkeypatch)
    children: list = []
    spawn = lambda rework: until._spawn_one(  # noqa: E731
        drain.wave, children, set(), lambda: None, drain.seat, drain._inner, tmp_path,
        tmp_path, "w", None, Limits(max_workers=1), drain.planner, False, rework=rework)
    spawn(_rework())
    assert children[-1].resumed_session == SESSION
    spawn(None)
    assert getattr(children[-1], "resumed_session", "") == ""

    gone = _Drain(tmp_path, monkeypatch, gone=True)
    children = []
    until._spawn_one(gone.wave, children, set(), lambda: None, gone.seat, gone._inner,
                     tmp_path, tmp_path, "w", None, Limits(max_workers=1), gone.planner,
                     False, rework=_rework())
    assert len(children) == 1 and getattr(children[-1], "resumed_session", "") == ""
