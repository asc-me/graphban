from gbfleet.drain_outcome import DRAINED, STALLED, WORKING, OpenItem, classify


def test_all_done_is_drained():
    items = [OpenItem("A", status="done"), OpenItem("W", status="next", walk=True)]
    assert classify("idle", items).state == DRAINED


def test_exit_reasons_drained():
    items = [OpenItem("A")]
    assert classify("no-open-items", items).state == DRAINED
    assert classify("prd-closed", items).state == DRAINED


def test_dependency_cycle_is_stalled_and_named():
    out = classify("idle", [OpenItem("A")],
                   dependency_holds=[{"item": "A", "waiting_on": "cycle A -> B -> A"}])
    assert out.state == STALLED
    assert "cycle" in out.reasons["A"]


def test_review_with_no_reviewer_is_stalled():
    out = classify("review-unsigned", [OpenItem("A", status="review")])
    assert out.state == STALLED
    assert out.reasons["A"] == "in review, no live reviewer"


def test_review_wait_line_used():
    out = classify("review-unsigned", [OpenItem("A", status="review")],
                   review_waits=["A: review_waits_on_ci (run 1)"])
    assert out.reasons["A"].startswith("review_waits_on_ci")


def test_delegated_or_live_is_working():
    assert classify("idle", [OpenItem("A")], spawned=1).state == WORKING
    assert classify("idle", [OpenItem("A", live=True)]).state == WORKING


def test_refused_delegation_is_stalled():
    out = classify("stalled", [OpenItem("A", ready=True)],
                   delegate_refused=[{"item": "A", "reason": "no room"}])
    assert out.state == STALLED
    assert out.reasons["A"] == "delegate refused: no room"


def test_held_reason():
    out = classify("idle", [OpenItem("A")],
                   held=[{"items": ["A"], "held_by": ["SA-1"], "because": ["x.py"]}])
    assert out.reasons["A"] == "held by SA-1 (x.py)"


def test_a_blocked_item_names_its_blocker():
    # GRPH-1945. The stall notice says what clears the item, not only its status.
    out = classify("idle", [OpenItem("A", status="blocked",
                                     blocker="Needs a person:\n  check staging")])
    assert out.state == STALLED
    assert out.reasons["A"] == "not ready: blocked: Needs a person: check staging"


def test_a_long_blocker_is_cut_to_the_limit():
    out = classify("idle", [OpenItem("A", status="blocked", blocker="x" * 500)])
    assert out.state == STALLED
    prefix = "not ready: blocked: "
    reason = out.reasons["A"]
    assert reason.startswith(prefix)
    part = reason[len(prefix):]
    assert len(part) <= 200 and part.endswith("…")


def test_no_blocker_keeps_the_status_reason():
    out = classify("idle", [OpenItem("A", status="blocked", blocker="  ")])
    assert out.reasons["A"] == "not ready: status blocked"


# GRPH-2104: a review item whose head has a FAILED suite_green needs a bounce, not a reviewer.
from gbfleet.drain_outcome import ci_red_on_head  # noqa: E402

HEAD = "b31c6f17254fa0c1d2e3"
OLD = "0123456789abcdef0123"


def _att(commit, name, passed, detail=""):
    return {"kind": "attestation", "adapter": "github-actions", "commit": commit,
            "predicates": [{"name": name, "passed": passed, "detail": detail}]}


def _failed(commit, jobs="windows"):
    return _att(commit, "suite_green", False,
                f"CI failed on gb/p106d-1 at {commit[:12]} — failing jobs: {jobs}")


def _review(row):
    return OpenItem("A", status="review", ci_red=ci_red_on_head(row))


def test_review_with_red_head_names_ci_and_bounce():
    row = {"evidence": [_att(HEAD, "ci_in_progress", True), _failed(HEAD)]}
    out = classify("review-unsigned", [_review(row)])
    assert out.state == STALLED
    why = out.reasons["A"]
    assert "CI red" in why and HEAD[:12] in why and "windows" in why and "bounce" in why
    assert "no live reviewer" not in why


def test_review_without_attestation_keeps_reviewer_reason():
    out = classify("review-unsigned", [_review({"evidence": []})])
    assert out.reasons["A"] == "in review, no live reviewer"


def test_review_with_green_head_keeps_reviewer_reason():
    row = {"evidence": [_failed(HEAD), _att(HEAD, "suite_green", True, "CI passed")]}
    assert ci_red_on_head(row) == ""
    out = classify("review-unsigned", [_review(row)])
    assert out.reasons["A"] == "in review, no live reviewer"


def test_red_on_older_commit_is_not_the_head():
    # A push after the red run: CI announced the new head, which has no verdict yet.
    row = {"evidence": [_failed(OLD), _att(HEAD, "ci_in_progress", True)]}
    assert ci_red_on_head(row) == ""
    assert _review(row).ci_red == ""
    # A served head_commit wins over the evidence order.
    assert ci_red_on_head({"head_commit": HEAD, "evidence": [_failed(OLD)]}) == ""
    assert classify("review-unsigned", [_review(row)]).reasons["A"] \
        == "in review, no live reviewer"


def test_red_head_beats_generic_wait_line_but_not_needs_person():
    item = _review({"evidence": [_failed(HEAD)]})
    assert "CI red" in classify("review-unsigned", [item],
                                review_waits=["A: review_waits_on_ci"]).reasons["A"]
    out = classify("review-unsigned", [item], review_waits=["review-needs-person: A: ask"])
    assert out.reasons["A"].startswith("needs a person")


def test_until_reads_ci_red_from_the_listing_rows():
    """`until` fills `ci_red` from the same `search_items` rows the notice uses: one read."""
    from gbfleet import until as until_mod

    calls = []

    class Planner:
        def call(self, tool, /, **kw):
            calls.append(tool)
            return {"results": [
                {"id": "A", "status": "review", "tags": [], "evidence": [_failed(HEAD)]},
                {"id": "B", "status": "review", "tags": [],
                 "evidence": [_failed(OLD), _att(HEAD, "ci_in_progress", True)]}]}

    items = {i.id: i for i in until_mod._prd_open_items(Planner(), "P")}
    assert calls == ["search_items"]
    assert items["A"].ci_red == f"{HEAD[:12]}: failing jobs: windows"
    assert items["B"].ci_red == ""
    reasons = classify("review-unsigned", list(items.values())).reasons
    assert "bounce" in reasons["A"] and reasons["B"] == "in review, no live reviewer"
