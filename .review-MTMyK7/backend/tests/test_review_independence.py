"""GRPH-2499 — an un-enrolled author on a drain's credential can still be reviewed.

GRPH-2408 was built by an agent that registered on the shared line credential with no seat.
Every reviewer the drain started for it redeemed a review-only seat on that same credential,
and `independent()` answered False for each: the seat rule needs BOTH sides enrolled, and the
declared discriminators matched. Eight reviewers, one `claim_review` each, nothing reviewed.

The rule now reads time as well: a seated reviewer that registered after the un-enrolled
author's session had ENDED is a different session, by two server stamps. A live author is
still refused, and so is a real self-review (one call tree, or two un-enrolled agents).
"""
from datetime import datetime, timedelta, timezone

from app.models import Agent, Item
from app.services import fleet

from tests.test_fleet_enrolment import (  # noqa: F401
    _built_by, _ok, _rpc, _seat, db, key, proj)


def _lapse(db, agent_id: str) -> None:
    """End this agent's session: its presence stamp is older than the TTL by a margin."""
    a = db.get(Agent, agent_id)
    a.last_seen_at = datetime.now(timezone.utc) - timedelta(
        seconds=fleet.presence_ttl_seconds() * 4)
    db.commit()


def _unenrolled_author(client, key, db):
    """An agent on the shared credential with no seat, that built an item now in review."""
    author = _ok(client, key, "register_agent", {"branch": "gb/test", "label": "loose",
                                                  "capabilities": {"vendor": "anthropic"}})
    item_id = _built_by(client, key, author["agent_id"])
    return author["agent_id"], item_id


def _seated_reviewer(client, key, db, proj):
    _, code = _seat(db, proj, "worker", review_only=True)
    return _ok(client, key, "register_agent",
               {"branch": "gb/test", "label": "r", "enrolment_code": code,
                "capabilities": {"vendor": "anthropic"}})["agent_id"]


def test_a_seat_after_the_authors_session_ended_is_handed_the_item(client, key, proj, db):
    """THE acceptance: the GRPH-2408 shape, and claim_review hands the item over."""
    author, item_id = _unenrolled_author(client, key, db)
    _lapse(db, author)
    reviewer = _seated_reviewer(client, key, db, proj)

    got = _ok(client, key, "claim_review", {"agent_id": reviewer})

    assert got["claimed"] is True, got
    assert got["item"]["id"] == item_id


def test_a_seat_beside_a_live_unenrolled_author_is_still_refused(client, key, proj, db):
    """The control. The author's session is live, so the reviewer could be that session."""
    author, item_id = _unenrolled_author(client, key, db)
    reviewer = _seated_reviewer(client, key, db, proj)

    got = _ok(client, key, "claim_review", {"agent_id": reviewer})

    assert got["claimed"] is False
    assert any(w["rule"] == fleet.WITHHELD_NOT_INDEPENDENT for w in got["withheld"]), got


def test_an_unenrolled_reviewer_of_a_lapsed_author_is_still_refused(client, key, proj, db):
    """The seat is what makes the reviewer a server-issued session. Without one, a lapsed
    author and a new registration on its credential could be one process (GRPH-437)."""
    author, _ = _unenrolled_author(client, key, db)
    _lapse(db, author)
    reviewer = _ok(client, key, "register_agent",
                   {"branch": "gb/test", "label": "r2",
                    "capabilities": {"vendor": "anthropic"}})["agent_id"]

    assert _ok(client, key, "claim_review", {"agent_id": reviewer})["claimed"] is False


def test_one_call_tree_is_refused_whatever_the_clock_says(client, key, proj, db):
    """A real self-review: a seated child that declares the author as its parent."""
    author, _ = _unenrolled_author(client, key, db)
    _lapse(db, author)
    _, code = _seat(db, proj, "worker", review_only=True)
    child = _ok(client, key, "register_agent",
                {"branch": "gb/test", "label": "c", "enrolment_code": code,
                 "parent_agent_id": author})["agent_id"]

    assert _ok(client, key, "claim_review", {"agent_id": child})["claimed"] is False


def test_get_item_details_says_a_new_seat_would_be_refused(client, key, proj, db):
    """What a drain reads before it starts a reviewer: refused while the author is live,
    silent once its session has ended."""
    author, item_id = _unenrolled_author(client, key, db)

    live = _ok(client, key, "get_item_details", {"id": item_id})
    assert live["review_refused"] == f"not independent of {author}"

    _lapse(db, author)
    gone = _ok(client, key, "get_item_details", {"id": item_id})
    assert "review_refused" not in gone


def test_session_ended_before_needs_both_stamps(db):
    now = datetime.now(timezone.utc)
    old = now - timedelta(seconds=fleet.presence_ttl_seconds() * 4)
    assert fleet.session_ended_before(Agent(last_seen_at=old), Agent(registered_at=now))
    assert not fleet.session_ended_before(Agent(last_seen_at=now), Agent(registered_at=now))
    assert not fleet.session_ended_before(Agent(last_seen_at=None), Agent(registered_at=now))
    assert not fleet.session_ended_before(Agent(last_seen_at=old), Agent(registered_at=None))


def test_a_seat_refusal_is_silent_off_review(client, key, proj, db):
    author, item_id = _unenrolled_author(client, key, db)
    it = db.get(Item, item_id)
    it.status = "next"
    db.commit()
    assert fleet.seat_review_refusal(db, it, "anything") == ""
