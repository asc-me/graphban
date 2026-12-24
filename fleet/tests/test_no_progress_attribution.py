"""GRPH-2487: a no-progress hold quotes only its own item, and reads as no progress.

GRPH-2408 (a review-only item) was held with `review_skipped: blocked by a person-only step`,
and its hold said "the children were told: GRPH-2432: bound_seat_refused (reach)". GRPH-2432
was a different item, whose delegation the drain's reach check refused. Nothing on GRPH-2408
needed a person, yet the line drain stopped on `review-needs-person` every pass.

Sabotage:
- `until_notices.item_stall_reason` returns `stall["reason"]` (every item's refusals): the
  attribution test fails, A's blocker names B.
- `until_review.review_needs_person` returns the server's text unconditionally: both label
  tests fail.
"""
from __future__ import annotations

from gbfleet import until, until_notices, until_review
from gbfleet.drain_outcome import NO_PROGRESS_MARK, no_progress_blocker
from gbfleet.supervisor import Wave

A, B = "GRPH-2408", "GRPH-2432"
SERVER_HOLD = "review_skipped: blocked by a person-only step: "
B_REFUSAL = "bound_seat_refused (reach)"
A_REFUSAL = "refused at `done` (pr_ci_not_green): the pull request's CI has not passed"


class _Planner:
    def __init__(self, rows: dict):
        self.rows = rows

    def call(self, tool, **kw):
        if tool == "get_item_details":
            return {"id": kw["id"], **self.rows[kw["id"]]}
        if tool == "update_item":
            self.rows[kw["id"]]["blocker"] = kw["blocker"]
            return {"id": kw["id"], "status": "review"}
        if tool == "search_items":  # the review rows' `blocked_by`, in one page (GRPH-2791)
            return {"results": [{"id": k, "blocked_by": []} for k in self.rows]}
        raise AssertionError(tool)


class _Kid:
    ever_held: list = []


def _wave() -> Wave:
    wave = Wave()
    wave.spawned.extend(_Kid() for _ in range(2))
    # The same pass refused B's delegation (the reach check).
    wave.delegate_refused.append({"item": B, "reason": B_REFUSAL})
    wave.spawn_failed.append("slot_stall: no slot; kept_unique 0")
    return wave


def test_a_refusal_on_item_b_is_never_quoted_on_item_a(tmp_path):
    """THE REGRESSION. A pass refuses B and holds A for no progress: A's blocker names A's
    own refusal and not B's."""
    planner = _Planner({
        A: {"status": "review", "blocker": "",
            "evidence": [{"kind": "note", "detail": A_REFUSAL}]},
        B: {"status": "next", "blocker": ""},
    })
    two = {"count": 2, "items": [A, B], "statuses": {A: "review", B: "next"}}
    got = until._count_pass(planner, _wave(), tmp_path / "np.json", two,
                            {"items": {A: "review", B: "next"}})
    assert got["stall"]["count"] == 3
    # The notice still quotes the whole pass.
    assert any(B_REFUSAL in r for r in got["stall"]["refusals"])
    a_blocker = planner.rows[A]["blocker"]
    assert NO_PROGRESS_MARK in a_blocker
    assert B not in a_blocker and B_REFUSAL not in a_blocker
    assert "slot_stall" not in a_blocker
    assert B not in got["stopped"][A]["reason"]
    # B's own stop does carry its own refusal.
    assert B_REFUSAL in planner.rows[B]["blocker"]
    assert A not in planner.rows[B]["blocker"]


def test_refusals_about_reads_the_leading_item_only():
    lines = [f"{A}: {A_REFUSAL}", f"{B}: {B_REFUSAL}",
             f"review-needs-person: {A}: waits", f"{B}: depends on {A}", "slot_stall: x"]
    assert until_notices.refusals_about(A, lines) == [lines[0], lines[2]]
    assert until_notices.refusals_about(B, lines) == [lines[1], lines[3]]
    assert until_notices.item_stall_reason({"count": 3, "refusals": [lines[1]]}, A).endswith(
        "the children were told: nothing the supervisor could read")


def _held(tags=(), **extra) -> dict:
    blocker = no_progress_blocker({"reason": "no progress for 3 passes in a row"})
    return {"id": A, "status": "review", "tags": list(tags), "blocker": blocker,
            "review_needs_person": SERVER_HOLD + blocker[:300], **extra}


def test_a_no_progress_hold_reads_as_no_progress_not_a_person_only_step():
    row = _held()
    why = until_review.review_needs_person(row)
    assert why.startswith(f"{until_review.REVIEW_NO_PROGRESS}: ")
    assert "person-only step" not in why
    assert "person-only step" not in until_review.needs_person_line(row)
    # Still withheld from review: the blocker holds it until a person clears it.
    assert until_review.review_hold_withheld(row)


def test_a_real_person_only_step_keeps_the_servers_label():
    for row in (_held(tags=["human-only"]), _held(tags=["wait:merge"]),
                _held(tags=["wait:decision"], decision={"answer": ""})):
        why = until_review.review_needs_person(row)
        assert why.startswith(SERVER_HOLD), row["tags"]
    # A person's own blocker is a person's hold.
    mine = {"id": A, "status": "review", "blocker": "waits on Dana",
            "review_needs_person": SERVER_HOLD + "waits on Dana"}
    assert until_review.review_needs_person(mine) == SERVER_HOLD + "waits on Dana"


def test_the_backstops_own_hold_is_not_quoted_as_what_children_were_told():
    wave = Wave()
    said = until_notices._pass_refusals(wave, {A: _held()})
    assert not any(NO_PROGRESS_MARK in s or "person-only" in s for s in said), said
