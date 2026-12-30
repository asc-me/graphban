"""GRPH-1830 — the review queue stops re-issuing an item no agent review can move on.

GRPH-1825 sat in `review` on one unchanged head while ~52 reviewer seats were handed it. Every
one wrote NOT YET ("needs a person"), the 8th also set `blocker`, and `claim_review` kept giving
it out. Two holes, both pinned here:

1. an item in `review` with a `blocker` is withheld (`needs_person`), and the reason names it;
2. two independent NOT YET verdicts on one head and one acceptance withhold it
   (`not_yet_unchanged`) until a new head, an acceptance edit, or a person's
   `review requeued` note.
"""
from __future__ import annotations

from app.services import fleet as fleet_svc
from app.services import items as items_svc
from tests.test_delegation import (  # noqa: F401 — fixtures
    _agent, _mcp, _ok, _stored, db, key, proj)
from tests.test_pr_unlinked_review import _reviewer, _to_review

HEAD = "a" * 40
NEW_HEAD = "b" * 40


def _ready(client, key, db) -> tuple[str, str]:
    planner = _agent(client, key, "planner", capabilities={"vendor": "anthropic"})
    item = _to_review(client, key, planner, title="post-release check", branch="gb/p95")
    row = _stored(db, item)
    row.github_url = "https://github.com/o/r/pull/9"
    row.head_commit = HEAD
    row.description = "## Acceptance\n\n- a live check after the release"
    db.commit()
    return planner, item


def _not_yet(client, key, item, reviewer) -> None:
    got = _ok(_mcp(client, key, "claim_review", {"agent_id": reviewer}))
    assert got["claimed"] and got["item"]["id"] == item, got
    _ok(_mcp(client, key, "release_item", {
        "id": item, "agent_id": reviewer,
        "reason": "the live clause needs a person after release"}))


def _rules(db, reviewer, proj) -> list[tuple[str, str]]:
    return [(w["item"], w["rule"])
            for w in fleet_svc.review_withheld(db, agent_id=reviewer, project_id=proj)]


def test_a_review_row_with_a_blocker_is_withheld_and_named(client, key, proj, db):
    """Sabotage: drop the `blocker` check in `review_needs_person`. The reviewer is handed it."""
    planner, item = _ready(client, key, db)
    row = _stored(db, item)
    row.blocker = "Needs a person: verify the release on the live box"
    db.commit()

    reviewer = _reviewer(client, key, proj, db, planner, "reviewer")
    got = _ok(_mcp(client, key, "claim_review", {"agent_id": reviewer}))
    assert not got["claimed"], got
    withheld = fleet_svc.review_withheld(db, agent_id=reviewer, project_id=proj)
    assert [(w["item"], w["rule"]) for w in withheld] == [
        (item, fleet_svc.WITHHELD_NEEDS_PERSON)]
    assert withheld[0]["reason"].startswith(
        "review_skipped: blocked by a person-only step: Needs a person")
    # The row says so too, so `until` can start no reviewer for it.
    assert items_svc.item_dict(_stored(db, item))["review_needs_person"].startswith(
        "review_skipped: blocked by a person-only step")

    # Clearing it is what releases the row.
    row = _stored(db, item)
    row.blocker = ""
    db.commit()
    assert "review_needs_person" not in items_svc.item_dict(_stored(db, item))
    got = _ok(_mcp(client, key, "claim_review", {"agent_id": reviewer}))
    assert got["claimed"] and got["item"]["id"] == item, got


def test_two_not_yets_on_one_head_park_it_until_the_head_moves(client, key, proj, db):
    """Sabotage: return None from `review_needs_person` past the blocker. The third is handed it."""
    planner, item = _ready(client, key, db)
    r1 = _reviewer(client, key, proj, db, planner, "reviewer-1")
    _not_yet(client, key, item, r1)
    note = _stored(db, item).evidence[-1]["detail"]
    assert note.startswith(f"NOT YET ({r1}): ")
    assert f"[on head {HEAD}, revision " in note

    # One NOT YET is not enough: the second reviewer still gets it.
    r2 = _reviewer(client, key, proj, db, planner, "reviewer-2")
    _not_yet(client, key, item, r2)

    r3 = _reviewer(client, key, proj, db, planner, "reviewer-3")
    got = _ok(_mcp(client, key, "claim_review", {"agent_id": r3}))
    assert not got["claimed"], got
    assert _rules(db, r3, proj) == [(item, fleet_svc.WITHHELD_NOT_YET)]
    why = items_svc.item_dict(_stored(db, item))["review_needs_person"]
    assert "2 reviewers" in why and HEAD[:12] in why and "needs a person" in why

    # A new head is a new thing to review.
    row = _stored(db, item)
    row.head_commit = NEW_HEAD
    db.commit()
    got = _ok(_mcp(client, key, "claim_review", {"agent_id": r3}))
    assert got["claimed"] and got["item"]["id"] == item, got


def test_the_same_reviewer_twice_is_one_verdict(client, key, proj, db):
    planner, item = _ready(client, key, db)
    r1 = _reviewer(client, key, proj, db, planner, "reviewer-1")
    _not_yet(client, key, item, r1)
    _not_yet(client, key, item, r1)
    assert fleet_svc.review_needs_person(_stored(db, item)) is None


def test_an_acceptance_edit_or_a_requeue_note_releases_it(client, key, proj, db):
    planner, item = _ready(client, key, db)
    for n in (1, 2):
        _not_yet(client, key, item, _reviewer(client, key, proj, db, planner, f"r-{n}"))
    r3 = _reviewer(client, key, proj, db, planner, "reviewer-3")
    assert _rules(db, r3, proj) == [(item, fleet_svc.WITHHELD_NOT_YET)]

    # The planner removes the clause nobody could check: reviewed against what it says now.
    _ok(_mcp(client, key, "update_item", {
        "id": item, "description": "## Acceptance\n\n- a backend test"}))
    assert _rules(db, r3, proj) == []

    # Parked again on the new acceptance, then a person puts it back.
    for n in (4, 5):
        _not_yet(client, key, item, _reviewer(client, key, proj, db, planner, f"r-{n}"))
    assert _rules(db, r3, proj) == [(item, fleet_svc.WITHHELD_NOT_YET)]
    row = _stored(db, item)
    row.evidence = items_svc.append_evidence(row.evidence, [
        {"kind": "note", "detail": "review requeued: checked by hand, review the diff"}])
    db.commit()
    assert _rules(db, r3, proj) == []


def test_a_note_from_before_the_fix_names_no_head_and_does_not_count(db, client, key, proj):
    planner, item = _ready(client, key, db)
    row = _stored(db, item)
    row.evidence = items_svc.append_evidence(row.evidence, [
        {"kind": "note", "detail": f"NOT YET (GRPH-A{n}): needs a person"} for n in (1, 2, 3)])
    db.commit()
    assert fleet_svc.review_needs_person(_stored(db, item)) is None


# GRPH-1959. Two NOT YETs that only waited on CI: a passing suite_green on that head, recorded
# after them, is their answer. Seen on GRPH-1950, parked for hours after CI went green.


def _suite(commit: str, *, passed: bool = True, range_: list[str] | None = None) -> dict:
    return {"kind": "attestation", "adapter": "github-actions", "commit": commit,
            "run_ref": "https://github.com/o/r/actions/runs/1",
            "predicates": [{"name": items_svc.CI_PREDICATE, "passed": passed}],
            "range": range_ or []}


def _attest(db, item, receipt: dict) -> None:
    row = _stored(db, item)
    row.evidence = items_svc.append_evidence(row.evidence, [receipt])
    db.commit()


def _park(client, key, proj, db, planner, item) -> str:
    for n in (1, 2):
        _not_yet(client, key, item, _reviewer(client, key, proj, db, planner, f"ci-{n}"))
    r3 = _reviewer(client, key, proj, db, planner, "reviewer-3")
    assert _rules(db, r3, proj) == [(item, fleet_svc.WITHHELD_NOT_YET)]
    return r3


def test_a_passing_suite_green_on_the_head_after_the_not_yets_releases_it(client, key, proj, db):
    """Sabotage: drop the `_suite_green_releases` reset in `review_needs_person`. Still parked."""
    planner, item = _ready(client, key, db)
    r3 = _park(client, key, proj, db, planner, item)
    why = fleet_svc.review_needs_person(_stored(db, item))
    assert f"CI attests a passed {items_svc.CI_PREDICATE} on that head" in why

    _attest(db, item, _suite(HEAD))
    assert fleet_svc.review_needs_person(_stored(db, item)) is None
    got = _ok(_mcp(client, key, "claim_review", {"agent_id": r3}))
    assert got["claimed"] and got["item"]["id"] == item, got


def test_a_suite_green_whose_range_includes_the_head_releases_it(client, key, proj, db):
    """Sabotage as above. The run's own commit is one the ledger knew before the NOT YETs, so
    only the range naming the head can release it."""
    planner, item = _ready(client, key, db)
    old = "c" * 40
    _attest(db, item, _suite(old, passed=False))
    _park(client, key, proj, db, planner, item)
    _attest(db, item, _suite(old, range_=[HEAD, old]))
    assert fleet_svc.review_needs_person(_stored(db, item)) is None


def test_a_suite_green_recorded_before_the_not_yets_does_not_release_it(client, key, proj, db):
    planner, item = _ready(client, key, db)
    _attest(db, item, _suite(HEAD))
    r3 = _park(client, key, proj, db, planner, item)
    assert fleet_svc.review_needs_person(_stored(db, item)) is not None
    got = _ok(_mcp(client, key, "claim_review", {"agent_id": r3}))
    assert not got["claimed"], got


def test_a_failing_or_other_head_suite_green_does_not_release_it(client, key, proj, db):
    """An OLD head the ledger already knew before the NOT YETs. A commit it has never seen is
    a new revision under GRPH-1830 and releases the row for that reason, not this one."""
    planner, item = _ready(client, key, db)
    old = "e" * 40
    _attest(db, item, _suite(old, passed=False))
    r3 = _park(client, key, proj, db, planner, item)
    _attest(db, item, _suite(HEAD, passed=False))
    _attest(db, item, _suite(old))
    _attest(db, item, _suite(old, range_=[old]))
    # A run-start marker is not a verdict either.
    _attest(db, item, {"kind": "attestation", "adapter": "github-actions", "commit": HEAD,
                       "predicates": [{"name": items_svc.CI_RUNNING_PREDICATE, "passed": True}]})
    assert fleet_svc.review_needs_person(_stored(db, item)) is not None
    assert _rules(db, r3, proj) == [(item, fleet_svc.WITHHELD_NOT_YET)]


# GRPH-2954. Use real claims and calls. Each request gets a new session, including the first
# read after the refused sign-off, so an in-memory decision cannot pass these checks.
_PASS = [{"kind": "test", "detail": "test_post_release passed: a live check after the release"}]
_BASE = "c" * 40


def _pass_while_ci_runs(client, key, proj, db, monkeypatch, *, ordinary=False):
    from app.config import settings

    planner, item = _ready(client, key, db)
    row = _stored(db, item)
    row.evidence = items_svc.append_evidence(row.evidence, [
        {"kind": "note", "detail": f"{items_svc.CUT_FROM_MARKER}{_BASE}"},
        {"kind": "note", "detail": f"{items_svc.COMMITTED_MARKER}{HEAD}"},
    ])
    db.commit()
    first = (_agent(client, key, "worker", role_hint="worker", capabilities={"vendor": "openai"})
             if ordinary else _reviewer(client, key, proj, db, planner, "original"))
    second = _reviewer(client, key, proj, db, planner, "replacement")
    got = _ok(_mcp(client, key, "claim_review", {"agent_id": first}))
    assert got["claimed"] and got["item"]["id"] == item, got
    monkeypatch.setattr(settings, "pr_cooldown_seconds", 600)
    pending = _mcp(client, key, "sign_off", {
        "id": item, "agent_id": first, "commit": HEAD, "evidence": _PASS})
    assert pending.get("isError") and "lease released" in str(pending), pending
    return item, first, second


def test_one_pending_pass_survives_restart_and_resumes_once(client, key, proj, db, monkeypatch):
    item, first, second = _pass_while_ci_runs(client, key, proj, db, monkeypatch, ordinary=True)
    db.close()
    row = _stored(db, item)
    assert row.status == "review" and row.reviewed_by is None and row.review_claimed_by is None
    assert not items_svc.signed_off_at(row.evidence, HEAD)
    assert not fleet_svc.review_needs_person(row)
    assert not any("NOT YET" in e.get("detail", "") for e in row.evidence)
    found = _ok(_mcp(client, key, "search_items", {"status": "review", "fields": "full"}))
    wait = next(r for r in found["results"] if r["id"] == item)["review_wait"]
    assert wait["state"] == "waiting" and wait["head"] == HEAD and wait["base"] == _BASE
    assert wait["pr"].endswith("/pull/9") and wait["acceptance"] == fleet_svc.acceptance_hash(row)
    assert wait["reviewer"] == first and wait["evidence"][0]["detail"] == _PASS[0]["detail"]
    for who in (first, second):
        claim = _ok(_mcp(client, key, "claim_review", {"agent_id": who}))
        assert not claim["claimed"] and claim["withheld"][0]["rule"] == "review_wait", claim
        assert "suite_green" in claim["withheld"][0]["reason"]
    retry = {"id": item, "agent_id": first, "commit": HEAD}
    assert _mcp(client, key, "sign_off", retry).get("isError")
    assert _stored(db, item).review_takes == 1
    for _ in range(2):
        _ok(_mcp(client, key, "update_item", {"id": item, "evidence": [_suite(HEAD)], "agent_id": second}))
    assert _stored(db, item).status == "review"
    assert not _ok(_mcp(client, key, "claim_review", {"agent_id": second}))["claimed"]
    resumed = _ok(_mcp(client, key, "claim_review", {"agent_id": first}))
    assert resumed["claimed"] and resumed["item"]["review_wait"]["state"] == "resume"
    assert _stored(db, item).review_takes == 1
    assert _ok(_mcp(client, key, "sign_off", retry))["status"] == "done"
    assert _mcp(client, key, "sign_off", retry).get("isError")
    row = _stored(db, item)
    assert row.reviewed_by == first
    assert len([r for r in row.evidence if r.get("adapter") == items_svc.SIGN_OFF_ADAPTER]) == 1


def _replacement_signs_off(client, key, db, item, first, second) -> None:
    """The row waits for CI whoever asks; once green at the head it is the replacement's, in
    state `ready` and not `resume`, and it closes on the replacement's own evidence."""
    assert not _ok(_mcp(client, key, "claim_review", {"agent_id": second}))["claimed"]
    _ok(_mcp(client, key, "update_item", {"id": item, "evidence": [_suite(HEAD)], "agent_id": second}))
    claim = _ok(_mcp(client, key, "claim_review", {"agent_id": second}))
    assert claim["claimed"] and claim["item"]["review_wait"]["state"] == "ready", claim
    retry = {"id": item, "agent_id": second, "commit": HEAD}
    assert _mcp(client, key, "sign_off", retry).get("isError")
    out = _ok(_mcp(client, key, "sign_off", {**retry, "evidence": _PASS}))
    assert out["status"] == "done" and out["reviewed_by"] == second
    row = _stored(db, item)
    assert [e["review_wait"]["reviewer"] for e in row.evidence if "review_wait" in e] == [first]


def test_offline_reviewer_replaced_without_borrowing_their_identity(client, key, proj, db, monkeypatch):
    from datetime import timedelta

    from app.models import Agent, utcnow

    item, first, second = _pass_while_ci_runs(client, key, proj, db, monkeypatch)
    db.get(Agent, first).last_seen_at = utcnow() - timedelta(days=1)
    db.commit()
    _replacement_signs_off(client, key, db, item, first, second)


def test_a_reviewer_offline_for_less_than_the_seat_ttl_gives_way(client, key, proj, db, monkeypatch):
    """GRPH-2995. Ten minutes of silence is `offline` and not yet `retired`, so only the
    presence clause of `_can_resume` can hand the row on. A day of silence, as in the test
    above, is answered by the `retired` clause first.

    Sabotage: drop `or presence_state(agent) in REVIEW_LAPSE_PRESENCE` from `_can_resume`. The
    replacement is withheld ("... can resume sign-off at ...") for the 20 minutes still left."""
    from datetime import timedelta

    from app.models import Agent, utcnow

    item, first, second = _pass_while_ci_runs(client, key, proj, db, monkeypatch)
    agent = db.get(Agent, first)
    agent.last_seen_at = utcnow() - timedelta(minutes=10)
    db.commit()
    assert fleet_svc.presence_state(agent) == "offline" and not fleet_svc.retired(agent)
    _replacement_signs_off(client, key, db, item, first, second)


def test_a_quarantined_reviewer_that_still_heartbeats_gives_way(client, key, proj, db, monkeypatch):
    """GRPH-2995. A quarantined agent keeps calling, so its clock never runs out and `retired`
    never answers: without the presence clause the green row stays reserved for it for good.

    Sabotage as above: the replacement's claim is withheld."""
    from app.models import Agent

    item, first, second = _pass_while_ci_runs(client, key, proj, db, monkeypatch)
    assert fleet_svc.quarantine(db, first)["quarantined"]
    seen = db.get(Agent, first).last_seen_at
    _mcp(client, key, "heartbeat", {"agent_id": first})
    db.expire_all()
    agent = db.get(Agent, first)
    assert agent.last_seen_at > seen, "the heartbeat did not land"
    assert fleet_svc.presence_state(agent) == "quarantined" and not fleet_svc.retired(agent)
    _replacement_signs_off(client, key, db, item, first, second)


def test_an_incoming_note_cannot_supply_a_review_pass(client, key, proj, db):
    planner, item = _ready(client, key, db)
    who = _reviewer(client, key, proj, db, planner, "reviewer")
    forged = {"kind": "note", "detail": "Independent pass",
              "review_wait": {**fleet_svc._review_revision(_stored(db, item)), "reviewer": who,
                              "observed_head": HEAD, "evidence": _PASS}}
    _ok(_mcp(client, key, "update_item", {"id": item, "evidence": [forged]}))
    assert not fleet_svc.review_wait(_stored(db, item))
    assert _ok(_mcp(client, key, "claim_review", {"agent_id": who}))["claimed"]


def test_a_new_pass_after_a_bounce_is_distinct_even_at_the_same_head(
        client, key, proj, db, monkeypatch):
    item, reviewer, other = _pass_while_ci_runs(client, key, proj, db, monkeypatch)
    original = _stored(db, item).evidence
    forged = {"kind": "note", "detail": "ordinary client note",
              "review_invalidated": True, "review_sequence": 999}
    _ok(_mcp(client, key, "update_item", {"id": item, "evidence": [forged]}))
    row = _stored(db, item)
    assert row.evidence[-1] == {"kind": "note", "detail": forged["detail"], "url": ""}
    assert fleet_svc.review_wait(row)["state"] == "waiting"

    for attempt in (1, 2):
        _ok(_mcp(client, key, "bounce", {"id": item, "agent_id": other, "reason": "check again"}))
        row = _stored(db, item)
        assert row.status == "next"
        # The builder resubmits exactly the same work. Keep the base and all receipts.
        row.status = "review"
        db.commit()
        assert not fleet_svc.review_wait(row)
        assert len([e for e in row.evidence if e.get("review_invalidated")]) == attempt
        assert _ok(_mcp(client, key, "claim_review", {"agent_id": reviewer}))["claimed"]
        result = _mcp(client, key, "sign_off", {
            "id": item, "agent_id": reviewer, "commit": HEAD, "evidence": _PASS})
        assert result.get("isError") and "lease released" in str(result), result
        row = _stored(db, item)
        assert row.evidence[:len(original)] == original
        assert len([e for e in row.evidence if "review_wait" in e]) == attempt + 1
        wait = fleet_svc.review_wait(row)
        assert wait["state"] == "waiting" and wait["evidence"] == items_svc.normalize_evidence(_PASS)
        assert not _ok(_mcp(client, key, "claim_review", {"agent_id": other}))["claimed"]
