"""GRPH-1282 — sign_off refuses a commit that is not a known head of the item.

On GRPH-1255 the reviewer attested `3a99b03348f8…`; PR #1237's head was `3a99b0330cb6…`.
Eight characters matched and nothing else: the commit existed nowhere, all five predicates
passed, and the item sat `done` and unmerged while its dependants read it as finished. The
merge step caught it; the sign-off should have.

Sabotage: delete the `AttestedAnUnknownCommit` raise in `fleet.sign_off` and
`test_a_sha_sharing_eight_characters_with_the_head_is_refused` signs off and fails.
"""
import pytest

from app.models import Event

BASE = "7ea90ebebe2b88d263dcae8ca77f84b69cb00300"
HEAD = "3a99b0330cb6dbf71042be30c06e871aa6edf5de"
NEAR = "3a99b03348f8b1e1e0ee5d3fd03cdd65cc1bca5a"
assert HEAD[:8] == NEAR[:8] and HEAD != NEAR


def _rpc(client, key, tool, args=None):
    return client.post(
        "/api/mcp",
        json={"jsonrpc": "2.0", "id": 1, "method": "tools/call",
              "params": {"name": tool, "arguments": args or {}}},
        headers={"X-API-Key": key},
    ).json()["result"]


def _ok(client, key, tool, args=None):
    res = _rpc(client, key, tool, args)
    assert not res.get("isError"), res
    return res["structuredContent"]


@pytest.fixture()
def db(_clean_database):
    from app.db import SessionLocal

    s = SessionLocal()
    try:
        yield s
    finally:
        s.close()


@pytest.fixture()
def key(client, auth):
    proj = client.post("/api/projects", json={"name": "KnownHead"}, headers=auth).json()["id"]
    return client.post("/api/api-keys", json={"name": "head", "project_id": proj},
                       headers=auth).json()["plaintext"]


def _in_review(client, key, *, head=HEAD):
    """An item in review with its base recorded and, when `head` is set, the builder's commit
    on the record as the supervisor's lease writes it (`gbfleet: committed <sha> …`)."""
    worker = _ok(client, key, "register_agent",
                 {"branch": "gb/head-1", "label": "w", "capabilities": {"instance": "w"}})
    _ok(client, key, "create_item", {"title": "a slice", "status": "next", "effort": 1})
    item = _ok(client, key, "claim_next", {"agent_id": worker["agent_id"]})["item"]["id"]
    notes = [{"kind": "note", "detail": f"gbfleet: branch cut from {BASE} (`gb/head-1`)"}]
    if head:
        notes.append({"kind": "note", "detail":
                      f"gbfleet: committed {head} on `gb/head-1` by {worker['agent_id']}"})
    _ok(client, key, "update_item", {"id": item, "agent_id": worker["agent_id"],
                                     "evidence": notes})
    _ok(client, key, "update_item",
        {"id": item, "status": "review", "agent_id": worker["agent_id"]})
    reviewer = _ok(client, key, "register_agent",
                   {"branch": "gb/head-1", "label": "r", "capabilities": {"instance": "r"}})
    return item, reviewer


def _predicate(client, key, item):
    got = _ok(client, key, "get_item_details", {"id": item})
    signed = [e for e in got["evidence"]
              if e.get("kind") == "attestation" and e.get("adapter") == "fleet.sign_off"]
    return {p["name"]: p for p in signed[-1]["predicates"]}["commit_is_the_head"]


def test_a_sha_sharing_eight_characters_with_the_head_is_refused(client, key, db):
    """THE criterion: GRPH-1255's exact pair. Refused, the head is named, the item stays in
    review, and the refusal is in the ledger."""
    item, reviewer = _in_review(client, key)

    res = _rpc(client, key, "sign_off",
               {"id": item, "agent_id": reviewer["agent_id"], "commit": NEAR})

    assert res.get("isError"), "signed off a commit that exists nowhere"
    err = res["structuredContent"]["error"]
    assert err["code"] == "conflict"
    assert HEAD[:12] in err["message"], "the refusal names the known head"
    assert _ok(client, key, "get_item_details", {"id": item})["status"] == "review"
    rules = [e.meta.get("rule_id") for e in db.query(Event).filter(Event.action == "refusal")]
    assert "review.attest_the_head" in rules


def test_the_exact_head_signs_off_and_the_receipt_says_it_was_compared(client, key):
    item, reviewer = _in_review(client, key)

    out = _ok(client, key, "sign_off",
              {"id": item, "agent_id": reviewer["agent_id"], "commit": HEAD})

    assert out["status"] == "done"
    pred = _predicate(client, key, item)
    assert pred["passed"] is True and pred["compared"] is True
    assert HEAD[:12] in pred["detail"]


def test_an_abbreviated_head_is_still_the_head(client, key):
    """`git log --oneline` prints twelve; the comparison is by prefix, as for the base."""
    item, reviewer = _in_review(client, key)

    out = _ok(client, key, "sign_off",
              {"id": item, "agent_id": reviewer["agent_id"], "commit": HEAD[:12]})

    assert out["status"] == "done"


def test_a_ci_attested_commit_counts_as_a_known_head(client, key, db):
    """The builder's note is one source; CI's attestation on the item is another."""
    from app.models import Item
    from app.services import keys as keys_svc

    item, reviewer = _in_review(client, key, head=None)
    other = "b" * 40
    row = db.get(Item, keys_svc.resolve_item(db, item))
    row.evidence = list(row.evidence or []) + [{
        "kind": "attestation", "adapter": "github-actions", "commit": other,
        "predicates": [{"name": "suite_green", "passed": True, "detail": "CI passed"}]}]
    db.commit()

    refused = _rpc(client, key, "sign_off",
                   {"id": item, "agent_id": reviewer["agent_id"], "commit": HEAD})
    assert refused.get("isError")
    out = _ok(client, key, "sign_off",
              {"id": item, "agent_id": reviewer["agent_id"], "commit": other})
    assert out["status"] == "done"


def test_with_no_known_head_the_receipt_says_it_did_not_compare(client, key):
    """Nothing to compare against is not a pass dressed as one: the detail says NOT compared,
    and no `compared: true` is stamped."""
    item, reviewer = _in_review(client, key, head=None)

    out = _ok(client, key, "sign_off",
              {"id": item, "agent_id": reviewer["agent_id"], "commit": NEAR})

    assert out["status"] == "done"
    pred = _predicate(client, key, item)
    assert "NOT compared" in pred["detail"]
    assert pred.get("compared") is not True


@pytest.fixture()
def pending(client, key, db, monkeypatch):
    from app.config import settings
    from app.services import fleet, items
    from tests.test_delegation import _stored

    item, reviewer = _in_review(client, key)
    row = _stored(db, item)
    row.github_url = "https://github.com/o/r/pull/3755"
    row.head_commit = HEAD
    row.description = "## Acceptance\n\n- test the actual caller"
    db.commit()
    monkeypatch.setattr(settings, "pr_cooldown_seconds", 600)
    args = {"id": item, "agent_id": reviewer["agent_id"], "commit": HEAD}
    assert _ok(client, key, "claim_review", {"agent_id": args["agent_id"]})["claimed"]
    result = _rpc(client, key, "sign_off", {**args, "evidence": [
        {"kind": "test", "detail": "test_real: test the actual caller"}]})
    assert result.get("isError") and "lease released" in str(result), result
    row = _stored(db, item)
    assert fleet.review_wait(row)["state"] == "waiting"
    assert not items.signed_off_at(row.evidence, HEAD)
    return args


def _deliver(db, pending, commit=HEAD, **kwargs):
    from app.services import items
    from tests.test_claim_review_not_yet import _suite

    return items.update_item(db, pending["id"], evidence=[_suite(commit, **kwargs)])


@pytest.mark.parametrize("change", ["head", "base", "pr", "acceptance", "builder"])
def test_a_changed_revision_never_inherits_the_pass(client, key, db, pending, change):
    from app.services import fleet, items
    from tests.test_delegation import _stored

    row = _stored(db, pending["id"])
    if change == "head":
        row.head_commit = NEAR
        row.evidence = items.append_evidence(row.evidence, [
            {"kind": "note", "detail": items.HEAD_MARKER + NEAR}])
    elif change == "base":
        row.evidence = items.append_evidence(row.evidence, [
            {"kind": "note", "detail": items.CUT_FROM_MARKER + "e" * 40}])
    elif change == "pr":
        row.github_url = "https://github.com/o/r/pull/3756"
    elif change == "acceptance":
        row.description += "\n- test the new clause"
    else:
        row.built_by = pending["agent_id"]
    db.commit()
    row = _deliver(db, pending)
    assert row.status == "review" and not fleet.review_wait(row)
    assert _rpc(client, key, "sign_off", pending).get("isError")
    assert _stored(db, pending["id"]).status == "review"
    if change != "builder":
        got = _ok(client, key, "claim_review", {"agent_id": pending["agent_id"]})
        assert got["claimed"] and "review_wait" not in got["item"], got
        assert _rpc(client, key, "sign_off", pending).get("isError")


def test_stale_green_and_repeated_signoff_still_wait_at_the_exact_head(client, key, db, pending):
    from app.services import fleet

    row = _deliver(db, pending, NEAR, range_=[HEAD])
    assert fleet.review_wait(row)["state"] == "waiting"
    assert _rpc(client, key, "sign_off", pending).get("isError")
    assert not _ok(client, key, "claim_review", {"agent_id": pending["agent_id"]})["claimed"]


def test_red_requests_repair_and_a_later_green_does_not_restore_the_pass(client, key, db, pending):
    from app.services import fleet

    bounced = _deliver(db, pending, passed=False)
    assert bounced.status == "next" and bounced.bounce_reason.startswith(fleet.CI_RED_BOUNCE_PREFIX)
    assert bounced.bounce_pinned_to == bounced.built_by
    retried = _deliver(db, pending)
    assert retried.status == "review" and not fleet.review_wait(retried)
    assert _rpc(client, key, "sign_off", pending).get("isError")


def test_changed_reviewer_role_cannot_finish_the_pass(client, key, db, pending):
    from app.models import Agent
    from app.services import fleet

    db.get(Agent, pending["agent_id"]).active_role = "planner"
    db.commit()
    row = _deliver(db, pending)
    assert _rpc(client, key, "sign_off", pending).get("isError")
    with pytest.raises(fleet.NotInReview):
        fleet.sign_off(db, item_id=row.id, agent_id=pending["agent_id"], commit=HEAD)
    assert row.status == "review"


def test_independent_not_yet_retires_the_pass_even_after_green(client, key, db, pending):
    from datetime import timedelta

    from app.models import Agent, utcnow
    from app.services import fleet
    from tests.test_delegation import _stored

    first = db.get(Agent, pending["agent_id"])
    first.last_seen_at = utcnow() - timedelta(days=1)
    db.commit()
    _deliver(db, pending)
    other = _ok(client, key, "register_agent", {
        "label": "second", "capabilities": {"instance": "other"}})["agent_id"]
    claim = _ok(client, key, "claim_review", {"agent_id": other})
    assert claim["claimed"], claim
    _ok(client, key, "release_item", {"id": pending["id"], "agent_id": other,
                                       "reason": "the API test misses its caller"})
    row = _stored(db, pending["id"])
    assert not fleet.review_wait(row)
    assert any("NOT YET" in e.get("detail", "") and "API test" in e["detail"] for e in row.evidence)
    assert _rpc(client, key, "sign_off", pending).get("isError")
    assert _stored(db, pending["id"]).status == "review"


def test_new_dependency_blocks_claim_and_resumed_signoff(client, key, db, pending):
    from app.services import items, links

    row = _deliver(db, pending)
    dep = items.create_item(db, project_id=row.project_id, title="unfinished", status="next")
    links.create_link(db, a=row.id, b=dep.id, type_="dependency", project_id=row.project_id)
    claim = _ok(client, key, "claim_review", {"agent_id": pending["agent_id"]})
    assert not claim["claimed"], claim
    refusal = _rpc(client, key, "sign_off", pending)
    assert refusal.get("isError") and "dependencies_done" in str(refusal), refusal


def test_a_late_red_on_another_head_cannot_bounce_a_pending_pass(db, pending):
    from app.services import fleet

    row = _deliver(db, pending, NEAR, passed=False, range_=[HEAD])
    assert row.status == "review" and fleet.review_wait(row)["state"] == "waiting"
    assert not row.bounce_reason


def test_a_new_denial_cannot_be_overwritten_by_replaying_an_earlier_pass(client, key, db, pending):
    from app.services import fleet, items

    items.update_item(db, pending["id"], evidence=[
        {"kind": "test", "detail": "test the actual caller: failed"}])
    row = _deliver(db, pending)
    assert not fleet.review_wait(row)
    assert _rpc(client, key, "sign_off", pending).get("isError")
    assert row.status == "review"


def test_a_second_session_with_a_stale_load_cannot_repeat_completion(client, key, db, pending):
    from app.services import fleet
    from tests.test_delegation import _stored

    row = _deliver(db, pending)
    # The second session has already read the green row before the first commits.
    assert row.status == "review"
    assert _ok(client, key, "sign_off", pending)["status"] == "done"
    assert row.status == "review"
    with pytest.raises(fleet.NotInReview):
        fleet.sign_off(db, item_id=row.id, agent_id=pending["agent_id"], commit=HEAD)
    db.rollback()
    signed = [e for e in _stored(db, pending["id"]).evidence if e.get("adapter") == "fleet.sign_off"]
    assert len(signed) == 1


def test_existing_reviewer_without_a_lease_cannot_borrow_an_old_pr_green(client, key, db, monkeypatch):
    from app.config import settings
    from app.services import fleet, items
    from tests.test_claim_review_not_yet import _suite
    from tests.test_delegation import _stored

    item, reviewer = _in_review(client, key)
    row = _stored(db, item)
    row.head_commit = HEAD
    row.evidence = items.append_evidence(row.evidence, [
        {"kind": "url", "url": "https://github.com/o/r/pull/3755", "commit": NEAR},
        _suite(NEAR),
    ])
    db.commit()
    monkeypatch.setattr(settings, "pr_cooldown_seconds", 600)
    result = _rpc(client, key, "sign_off", {"id": item, "agent_id": reviewer["agent_id"],
                                             "commit": HEAD})
    assert result.get("isError") and "lease released" in str(result), result
    assert fleet.review_wait(_stored(db, item))["head"] == HEAD
