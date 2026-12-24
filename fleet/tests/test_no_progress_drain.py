"""GRPH-2428: a drain that makes no progress for several passes stops and tells a person.

Seen on graphban-control, drain `GBC-P24`, 2026-12-11 23:46 UTC to 2026-12-12 06:40 UTC: about
80 passes in a row with the same summary (`review-unsigned`, `spawned: 3`, every child
`touched: []`) at about $0.45 a pass, while `gbfleet service status` said `running`.
GRPH-2426 fixed that cause. This is the backstop for any cause: a pass with no commit, no
sign-off, no merge and no status change counts one, any of those resets the count, and at
three the drain stops spawning for the items involved, writes the reason on each, raises one
notice with the spend of those passes, and reads `stalled`.

Sabotage (each fails `test_three_no_progress_passes_raise_one_notice_and_no_fourth_spawn`):
- drop the counter (`until._count_pass` returns `record` before `note_pass`): no notice, no
  blocker, and the fourth pass spawns reviewers again.
- `drain_outcome.note_pass` never answers `stalled` (`count < after` always true): the same.
"""
from __future__ import annotations

import json
from pathlib import Path

import pytest

from gbfleet import drain_outcome, service, until
from gbfleet.drain_outcome import NO_PROGRESS_AFTER, NO_PROGRESS_MARK, PassFacts, note_pass
from gbfleet.supervisor import Limits, Wave
from gbfleet.until import run

from tests.test_supervisor import KEY, _factory
from tests.test_until import _clients

ROW_ID = "GRPH-9"
#: What the server told the reviewers, as the ledger records it on the row.
REFUSAL = "refused at `done` (pr_ci_not_green): the pull request's CI has not passed"
NEEDS_PERSON = "review_skipped: blocked by a person-only step: "


@pytest.fixture(autouse=True)
def _fresh_repeats():
    until._refusals_said.clear()
    until._stale_holds.clear()
    until._contention.clear()
    yield
    until._refusals_said.clear()
    until._stale_holds.clear()
    until._contention.clear()


class _Server:
    """The mock Graphban of `tests.test_until`, plus the one thing this item needs it to
    remember: a blocker written with `update_item` is on the row the next read returns, and a
    blocked review row is one `claim_review` withholds (`review_needs_person`)."""

    def __init__(self, workspace: Path, *, refuse_blocker: bool = False):
        self.row = {"id": ROW_ID, "status": "review", "claimed_by": "GRPH-A0",
                    "review_claimed_by": "", "branch": "gb/nine", "evidence": []}
        self.details = {ROW_ID: {
            "status": "review", "review_claimed_by": "", "blocker": "",
            "evidence": [{"kind": "note", "detail": REFUSAL}]}}
        self.updates: list[dict] = []
        self.minted: list[dict] = []
        self.refuse_blocker = refuse_blocker
        self.refused: list[dict] = []
        self.planner, self.supervisor = _clients(
            workspace, review=[self.row], item_details=self.details,
            updates=self.updates, minted_args=self.minted)
        real = self.planner.call

        def call(tool, **kw):
            if tool == "update_item" and "blocker" in kw:
                if self.refuse_blocker:
                    self.refused.append(dict(kw))
                    raise until.ToolFailed("update_item", "conflict", "the write was refused")
                got = real(tool, **kw)
                self.set_blocker(kw["blocker"])
                return {**got, "status": "review"}
            return real(tool, **kw)

        self.planner.call = call

    def set_blocker(self, text: str) -> None:
        self.details[ROW_ID]["blocker"] = text
        self.row["blocker"] = text
        if text:
            self.row["review_needs_person"] = NEEDS_PERSON + text[:300]
        else:
            self.row.pop("review_needs_person", None)


def _pass(server: _Server, git_repo, scripts, state, workspace, notices, *,
          child: str = "exits_immediately"):
    """One `until` process, as the service starts it: reviewers that exit holding nothing."""
    return run(
        git_repo, _factory(scripts, child), server.planner, server.supervisor,
        api_key=KEY, server="http://gb.invalid", adapter="fake", state=state,
        workspace=workspace, poll=0, sleep=lambda _: None, empty_ticks=3,
        limits=Limits(max_workers=1), on_notice=notices.append,
    )


# --- the regression ------------------------------------------------------------------------

def test_three_no_progress_passes_raise_one_notice_and_no_fourth_spawn(
    git_repo: Path, tmp_path: Path, scripts, state: Path, monkeypatch,
):
    """THE REGRESSION. Three identical passes — reviewers spawned, nothing committed, signed
    off, merged or moved — then: one notice with the refusal and the spend, the reason on
    the item, `stalled` on the service, and a fourth pass that spawns nothing."""
    monkeypatch.setenv(until._SERVICE_NAME_ENV, "drain")
    monkeypatch.setenv(until._SERVICE_EVERY_ENV, "300")
    workspace = tmp_path / "ws"
    server = _Server(workspace)
    notices: list[dict] = []
    spawned = []
    for n in (1, 2, 3):
        result = _pass(server, git_repo, scripts, state, workspace, notices)
        assert result.reason == "review-unsigned", result.detail
        assert result.spawned > 0
        spawned.append(result.spawned)
        if n < NO_PROGRESS_AFTER:
            assert result.no_progress == {"count": n, "stalled": False, "reason": "",
                                          "stopped": []}
            assert notices == [] and server.updates == []
            assert service.last_no_progress("drain") is None

    # One notice, through the channel a drain's waits reach a person by.
    assert len(notices) == 1, notices
    notice = notices[0]
    assert notice["outcome"] == drain_outcome.STALLED
    assert [row["item"] for row in notice["open"]] == [ROW_ID]
    # ... with the refusal text the children got ...
    assert REFUSAL in notice["no_progress"]["refusals"][0]
    assert "pr_ci_not_green" in notice["reason"]
    # ... and the spend of the no-progress passes, totalled.
    spend = notice["no_progress"]["spend"]
    assert notice["no_progress"]["count"] == NO_PROGRESS_AFTER
    assert spend["children"] == sum(spawned)
    assert spend["unreported"] == sum(spawned) and spend["tokens"] == 0
    assert f"spent 0 tokens over {sum(spawned)} children" in notice["reason"]

    # The reason is on the item, in a form the server takes: it names a person.
    assert [u["id"] for u in server.updates] == [ROW_ID]
    blocker = server.updates[0]["blocker"]
    assert NO_PROGRESS_MARK in blocker and "waits on a person" in blocker
    assert f"no progress for {NO_PROGRESS_AFTER} passes in a row" in blocker
    assert result.no_progress["stalled"] is True
    assert result.no_progress["stopped"] == [ROW_ID]
    assert result.as_json()["no_progress"]["stalled"] is True

    # `gbfleet service status` says stalled, with the count and the reason — running or not.
    stall = service.last_no_progress("drain")
    assert stall and stall["count"] == NO_PROGRESS_AFTER
    for running in (True, False):
        line = service.Status(name="drain", kind="launchd", installed=True, running=running,
                              last_exit=None if running else 1, unit_path=Path("/u"),
                              no_progress=stall).line()
        assert line.startswith(
            f"drain: stalled: no progress for {NO_PROGRESS_AFTER} passes in a row"), line
        assert "pr_ci_not_green" in line and "running" not in line
    assert service.last_notice("drain")["no_progress"]["count"] == NO_PROGRESS_AFTER

    # The fourth pass spawns nothing and says nothing new.
    minted = len(server.minted)
    fourth = _pass(server, git_repo, scripts, state, workspace, notices)
    assert fourth.spawned == 0, fourth.as_json()
    assert len(server.minted) == minted
    assert fourth.reason == "review-needs-person", fourth.reason
    assert len(notices) == 1 and len(server.updates) == 1
    assert service.last_no_progress("drain")["count"] == NO_PROGRESS_AFTER


def test_the_stop_holds_in_the_drain_when_the_blocker_could_not_be_written(
    git_repo: Path, tmp_path: Path, scripts, state: Path,
):
    """The server refuses the blocker: the row is still reviewable there, and the drain
    still spawns nothing for it. The write is tried again on the next pass."""
    workspace = tmp_path / "ws"
    server = _Server(workspace, refuse_blocker=True)
    notices: list[dict] = []
    for _ in range(NO_PROGRESS_AFTER):
        _pass(server, git_repo, scripts, state, workspace, notices)
    assert len(notices) == 1 and len(server.refused) == 1
    assert "review_needs_person" not in server.row

    fourth = _pass(server, git_repo, scripts, state, workspace, notices)
    assert fourth.spawned == 0, fourth.as_json()
    assert fourth.reason == "review-needs-person"
    assert fourth.detail.startswith(f"{ROW_ID}: stopped: no progress for"), fourth.detail
    assert ROW_ID in fourth.review
    assert len(notices) == 1
    assert len(server.refused) == 2          # tried again

    # Once the server takes it, the stop is the blocker's.
    server.refuse_blocker = False
    fifth = _pass(server, git_repo, scripts, state, workspace, notices)
    assert fifth.spawned == 0 and len(server.updates) == 1
    assert NO_PROGRESS_MARK in server.details[ROW_ID]["blocker"]


def test_a_person_clearing_the_blocker_lets_the_drain_try_again_from_zero(
    git_repo: Path, tmp_path: Path, scripts, state: Path, monkeypatch,
):
    monkeypatch.setenv(until._SERVICE_NAME_ENV, "drain")
    monkeypatch.setenv(until._SERVICE_EVERY_ENV, "300")
    workspace = tmp_path / "ws"
    server = _Server(workspace)
    notices: list[dict] = []
    for _ in range(NO_PROGRESS_AFTER):
        _pass(server, git_repo, scripts, state, workspace, notices)
    assert service.last_no_progress("drain") is not None

    server.set_blocker("")                     # the person lets it go
    again = _pass(server, git_repo, scripts, state, workspace, notices)
    assert again.spawned > 0
    assert again.no_progress == {"count": 1, "stalled": False, "reason": "", "stopped": []}
    assert service.last_no_progress("drain") is None
    assert len(notices) == 1

    # And it stalls again, with a second notice, if it still goes nowhere.
    for _ in range(NO_PROGRESS_AFTER - 1):
        _pass(server, git_repo, scripts, state, workspace, notices)
    assert len(notices) == 2 and len(server.updates) == 2


def test_a_pass_whose_child_changed_a_file_is_progress_and_never_stalls(
    git_repo: Path, tmp_path: Path, scripts, state: Path,
):
    """`touched` is not empty: that is a commit to publish, and the count stays at zero."""
    workspace = tmp_path / "ws"
    server = _Server(workspace)
    notices: list[dict] = []
    for _ in range(NO_PROGRESS_AFTER + 1):
        result = _pass(server, git_repo, scripts, state, workspace, notices,
                       child="works_then_exits")
        assert result.spawned > 0
        assert result.no_progress["count"] == 0 and not result.no_progress["stalled"]
    assert notices == [] and server.updates == []


# --- the counter ---------------------------------------------------------------------------

def _nothing(**kw) -> PassFacts:
    base = dict(spawned=3, items=("A",), before={"A": "review"}, after={"A": "review"},
                refusals=("A: depends on B, which is not done",), tokens=1000, unreported=1)
    return PassFacts(**{**base, **kw})


def test_a_pass_with_no_commit_sign_off_merge_or_status_change_adds_one():
    record, event = note_pass(None, _nothing())
    assert (record["count"], event) == (1, "counted")
    record, event = note_pass(record, _nothing())
    assert (record["count"], event) == (2, "counted")
    assert record["items"] == ["A"]
    assert record["spend"] == {"tokens": 2000, "children": 6, "unreported": 2}


@pytest.mark.parametrize("moved, kind", [
    (dict(commits=1), "commit"),
    (dict(merges=1), "merge"),
    (dict(after={"A": "done"}), "status"),          # a sign-off
    (dict(after={"A": "next"}), "status"),          # a bounce
    (dict(build_claims=1), "status"),               # next -> in_progress
])
def test_any_progress_resets_the_count(moved, kind):
    two, _ = note_pass(note_pass(None, _nothing())[0], _nothing())
    assert drain_outcome.progress_of(_nothing(**moved)) == [kind]
    record, event = note_pass(two, _nothing(**moved))
    assert (record, event) == ({"count": 0}, "progress")
    # ... so two more passes are counted from one again, and do not stall.
    record, event = note_pass(note_pass(record, _nothing())[0], _nothing())
    assert (record["count"], event) == (2, "counted")


def test_the_pass_that_reaches_the_limit_stalls_once_and_totals_the_spend():
    record = None
    for _ in range(NO_PROGRESS_AFTER - 1):
        record, event = note_pass(record, _nothing())
        assert event == "counted"
    record, event = note_pass(record, _nothing(items=("A", "C"), after={"A": "review",
                                                                         "C": "next"}))
    assert event == "stalled"
    stall = record["stall"]
    assert stall["count"] == NO_PROGRESS_AFTER and stall["items"] == ["A", "C"]
    assert stall["spend"] == {"tokens": 3000, "children": 9, "unreported": 3}
    assert stall["reason"] == (
        f"no progress for {NO_PROGRESS_AFTER} passes in a row (no commit, sign-off, merge or "
        "status change); spent 3000 tokens over 9 children (3 did not report); the children "
        "were told: A: depends on B, which is not done")
    # The count starts again, so the next passes are not "stalled" a second time each ...
    assert record["count"] == 0
    record["stopped"] = {"A": {"marked": True, "reason": stall["reason"]}}
    nxt, event = note_pass(record, _nothing(items=("D",), before={}, after={"D": "next"}))
    assert event == "counted" and nxt["count"] == 1
    # ... the stall and the stopped items stay until something moves ...
    assert nxt["stall"] == stall and nxt["stopped"] == record["stopped"]
    # ... and progress elsewhere ends the stall but does not lift a stop a person holds.
    moved, event = note_pass(nxt, _nothing(commits=1))
    assert event == "progress"
    assert moved == {"count": 0, "stopped": record["stopped"]}


def test_a_pass_that_spawned_nothing_or_could_not_be_read_is_not_counted():
    one, _ = note_pass(None, _nothing())
    assert note_pass(one, _nothing(spawned=0)) == (one, "unchanged")
    assert note_pass(one, _nothing(items=())) == (one, "unchanged")
    # A status that could not be read afterwards is unknown, never "unchanged".
    assert note_pass(one, _nothing(after={})) == (one, "unchanged")
    assert note_pass(one, _nothing(items=("A", "C"))) == (one, "unchanged")


def test_the_blocker_names_a_person_and_is_not_read_as_a_builders_ci_wait():
    """`refuse_unnamed_blocker` on the server takes a blocker naming a person, and never
    turns one into a dependency on the keys its quoted refusals mention. The quoted text
    may name CI: the drain must not then "un-block" it as a builder's CI mistake."""
    text = drain_outcome.no_progress_blocker(
        {"reason": "no progress for 3 passes in a row; the children were told: GRPH-9: "
                   "refused at `done` (pr_ci_not_green): CI has not passed"})
    assert " person" in text and text.endswith(NO_PROGRESS_MARK)
    assert drain_outcome.is_no_progress_blocker(text)
    assert not drain_outcome.is_no_progress_blocker("needs GRPH-12")
    assert until.is_builder_ci_blocker("blocked: CI has no Postgres here")
    assert not until.is_builder_ci_blocker(text)


# --- measuring a pass ----------------------------------------------------------------------

class _Planner:
    def __init__(self, rows: dict):
        self.rows = rows
        self.calls: list[tuple] = []

    def call(self, tool, **kw):
        self.calls.append((tool, kw))
        if tool == "get_item_details":
            row = self.rows.get(kw["id"])
            if row is None:
                raise until.ServerUnreachable("get_item_details", "timeout")
            return {"id": kw["id"], **row}
        if tool == "update_item":
            self.rows[kw["id"]]["blocker"] = kw["blocker"]
            return {"id": kw["id"], "status": "blocked"}
        if tool == "search_items":  # the review rows' `blocked_by`, in one page (GRPH-2791)
            return {"results": [{"id": k, "blocked_by": []} for k in self.rows]}
        raise AssertionError(tool)


class _Kid:
    def __init__(self, ever_held=()):
        self.ever_held = list(ever_held)


def _wave(children=3, **kw) -> Wave:
    wave = Wave()
    wave.spawned.extend(_Kid() for _ in range(children))
    for key, value in kw.items():
        setattr(wave, key, value)
    return wave


def test_a_sign_off_a_commit_a_merge_and_a_build_claim_each_reset_a_recorded_count(tmp_path):
    path = tmp_path / "np.json"
    two = {"count": 2, "items": ["A"], "statuses": {"A": "review"}}
    seen = {"items": {"A": "review"}}

    class _Merged:
        ok = True

    signed = until._count_pass(_Planner({"A": {"status": "done"}}), _wave(), path, two, seen)
    assert signed == {"count": 0}
    still = {"A": {"status": "review"}}
    assert until._count_pass(_Planner(still), _wave(touched={"gb/x": ["a.py"]}),
                             path, two, seen) == {"count": 0}
    assert until._count_pass(_Planner(still), _wave(merged={"A": _Merged()}),
                             path, two, seen) == {"count": 0}
    claimed = _wave()
    claimed.spawned[0].ever_held.append("B")
    assert until._count_pass(_Planner(still), claimed, path, two, seen) == {"count": 0}
    # Nothing of the kind: the third pass, and the item is stopped with the reason on it.
    planner = _Planner({"A": {"status": "review", "blocker": ""}})
    stalled = until._count_pass(planner, _wave(touched={"gb/x": []}), path, two, seen)
    assert stalled["stall"]["count"] == 3
    assert stalled["stopped"]["A"]["marked"] is True
    assert NO_PROGRESS_MARK in planner.rows["A"]["blocker"]
    assert json.loads(path.read_text()) == stalled


def test_an_unreadable_status_leaves_the_count_where_it_was(tmp_path):
    two = {"count": 2, "items": ["A"], "statuses": {"A": "review"}}
    got = until._count_pass(_Planner({}), _wave(), tmp_path / "np.json", two,
                            {"items": {"A": "review"}})
    assert got == two


def test_a_blocker_somebody_else_wrote_is_left_alone_and_the_item_is_still_stopped(tmp_path):
    planner = _Planner({"A": {"status": "review", "blocker": "waits on a decision by Dana"}})
    two = {"count": 2, "items": ["A"], "statuses": {"A": "review"}}
    got = until._count_pass(planner, _wave(), tmp_path / "np.json", two,
                            {"items": {"A": "review"}})
    assert planner.rows["A"]["blocker"] == "waits on a decision by Dana"
    assert got["stopped"]["A"]["marked"] is False
    assert list(drain_outcome.stopped_items(got)) == ["A"]
    # Their blocker changing is a person acting on the item: the stop is lifted.
    planner.rows["A"]["blocker"] = ""
    assert until._recheck_no_progress_stop(planner, got, tmp_path / "np.json") == {"count": 0}


def test_a_stopped_item_that_cannot_be_read_stays_stopped(tmp_path):
    record = {"count": 0, "stall": {"count": 3, "reason": "r"},
              "stopped": {"A": {"marked": True, "status": "review", "reason": "r"}}}
    assert until._recheck_no_progress_stop(_Planner({}), record, tmp_path / "np.json") == record
    done = _Planner({"A": {"status": "done", "blocker": ""}})
    assert until._recheck_no_progress_stop(done, record, tmp_path / "np.json") == {"count": 0}


def test_the_record_is_kept_per_repository_and_scope(git_repo: Path, state: Path):
    a = until.no_progress_path(git_repo, state, scope="GRPH-P24")
    b = until.no_progress_path(git_repo, state, scope="GRPH-L1")
    assert a != b and a.parent == b.parent == state
    assert until.no_progress_path(git_repo, state).name == "no-progress.all.json"
    assert until.no_progress_record(a) == {}
    a.write_text("not json")
    assert until.no_progress_record(a) == {}


# --- service status ------------------------------------------------------------------------

def test_service_status_reads_stalled_instead_of_running_idle_or_unsettled():
    stall = {"count": 3, "reason": "no progress for 3 passes in a row (no commit, sign-off, "
                                   "merge or status change); spent 9 tokens over 9 children; "
                                   "the children were told: nothing the supervisor could read"}
    # The line prints the unit path as the host writes it: `\u` on Windows.
    unit = Path("/u")
    common = dict(name="drain", kind="systemd", installed=True, unit_path=unit)
    running = service.Status(**common, running=True, no_progress=stall)
    assert running.line() == f"drain: stalled: {stall['reason']} (systemd, {unit})"
    assert service.Status(**common, running=True).line() == f"drain: running (systemd, {unit})"
    # Between cycles it is not "idle between runs": exited 0, and not settled.
    between = service.Status(**common, running=False, last_exit=0,
                             run_reason="review-needs-person", no_progress=stall)
    assert between.line().startswith("drain: stalled: no progress for 3 passes")
    assert between.idle is False and between.unsettled is True
    assert service.Status(**common, running=False, last_exit=0,
                          run_reason="review-needs-person").idle is True
    # A start-up refusal or a crash is still said as that.
    dead = service.Status(**common, running=False, last_exit=2, reason="config",
                          no_progress=stall)
    assert dead.line().startswith("drain: NOT running, last exit 2")


def test_the_stall_is_its_own_record_and_a_later_notice_does_not_erase_it():
    assert service.last_no_progress("np-drain") is None
    service.record_no_progress("np-drain", {"count": 3, "reason": "r"})
    service.record_notice("np-drain", {"outcome": "working", "open": []})
    assert service.last_no_progress("np-drain") == {"count": 3, "reason": "r"}
    service.clear_no_progress("np-drain")
    service.clear_no_progress("np-drain")          # twice is not an error
    assert service.last_no_progress("np-drain") is None


def test_the_last_notice_prints_the_passes_and_what_they_cost():
    lines = service.notice_lines({
        "outcome": "stalled", "sent_at": "2026-12-12T06:40:00+00:00",
        "open": [{"item": "GRPH-9", "reason": "no progress for 3 passes in a row"}],
        "no_progress": {"count": 3, "spend": {"tokens": 4200, "children": 9}}})
    assert lines == [
        "  last notice: stalled (held), sent 2026-12-12T06:40:00+00:00",
        "    no progress for 3 passes; spent 4200 tokens over 9 children",
        "    GRPH-9: no progress for 3 passes in a row"]
