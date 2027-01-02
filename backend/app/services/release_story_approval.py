"""Approving a release story draft, and what may be packaged (GRPH-3762, P177).

Only a signed-in owner or admin approves (the router checks; an access key cannot). An approval
has no time limit. The draft's edit clears it, unless the page is already out: the approved page
(`approved_cards`) is a snapshot, so a page that has gone out stays as it was until a new draft
is approved. Packaging reads only that snapshot and never waits for a person.
"""
# area: accounts
from __future__ import annotations

from datetime import datetime, timezone

from sqlalchemy.orm import Session

from app import errors
from app.models import ReleaseStoryDraft
from app.services import release_story as story_svc
from app.services import release_story_draft as rsd
from app.services import release_story_rules as rules
from app.services import release_story_runs as runs


class NotApproved(Exception):
    """There is no approved page to package."""


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _context(db: Session, row: ReleaseStoryDraft):
    release = runs._release_of(row)
    facts = story_svc.ticket_facts(db, release)
    return rsd.release_source_texts(db, release, facts), rules.record_numbers(facts)


def _settled(db: Session, project_id: str, version: str) -> ReleaseStoryDraft:
    row = runs.get_draft(db, project_id, version)
    if row.state == "running":
        raise runs.DraftInvalid("the draft is still running; stop it first")
    return row


def _find(row: ReleaseStoryDraft, ticket: str) -> tuple[list[dict], dict]:
    cards = [dict(c) for c in row.cards or []]
    card = next((c for c in cards if c.get("ticket") == ticket), None)
    if card is None:
        raise runs.DraftInvalid(f"{ticket} is not a card in this draft")
    return cards, card


def is_approved(row: ReleaseStoryDraft) -> bool:
    return row.approved_cards is not None and row.approved_at is not None


def clear_approval(row: ReleaseStoryDraft) -> None:
    """An edit to a draft not yet out removes the approval. Once out, the approved page is
    left as it is until the new draft is approved."""
    if row.published_at is None:
        row.approved_cards = None
        row.approved_at = None
        row.approved_by = ""


def edit_card(db: Session, project_id: str, version: str, card: dict) -> ReleaseStoryDraft:
    """Save a card with `release_story_rules.edit_card`, so the checks run again on what was
    saved. A confirmation or removal record sent with it is ignored: the stored ones stay."""
    row = _settled(db, project_id, version)
    ticket = card.get("ticket") if isinstance(card, dict) else None
    cards, old = _find(row, ticket)
    sent = {k: v for k, v in card.items()
            if k not in ("security_confirmed", "security_removed_by", "security", "reasons")}
    try:
        checked = story_svc._card({**old, **sent}, story_svc.ticket_facts(db, runs._release_of(row)))
    except story_svc.StoryInvalid as e:
        raise runs.DraftInvalid(str(e)) from None
    for k in ("security_confirmed", "security_removed_by", "security"):
        checked.pop(k, None)
        if k in old:
            checked[k] = old[k]
    texts, records = _context(db, row)
    changes = {k: checked[k] for k in ("title", "what_changed", "how_it_helps", "picture",
                                       "sources", "group", "large", "try_it", "order")
               if k in checked}
    new = rules.edit_card(dict(old), changes, texts, records)
    row.cards = [new if c.get("ticket") == ticket else c for c in cards]
    row.edited = sorted({*(row.edited or []), ticket})
    clear_approval(row)
    db.commit()
    return row


def confirm_security(db: Session, project_id: str, version: str, ticket: str
                     ) -> ReleaseStoryDraft:
    row = _settled(db, project_id, version)
    cards, card = _find(row, ticket)
    rules.confirm_security(card)
    row.cards = cards
    clear_approval(row)
    db.commit()
    return row


def remove_security_flag(db: Session, project_id: str, version: str, ticket: str, *,
                         by: str, role: str | None) -> ReleaseStoryDraft:
    row = _settled(db, project_id, version)
    cards, card = _find(row, ticket)
    try:
        rules.set_security(card, False, by=by, role=role)
    except story_svc.StoryInvalid as e:
        raise errors.Refused(403, str(e), rule_id="release_story.needs_owner_or_admin")
    row.cards = cards
    clear_approval(row)
    db.commit()
    return row


def approve(db: Session, project_id: str, version: str, *, by: str) -> ReleaseStoryDraft:
    row = _settled(db, project_id, version)
    texts, records = _context(db, row)
    try:
        rules.require_approvable(list(row.cards or []), texts, records)
    except story_svc.StoryInvalid as e:
        raise runs.DraftInvalid(str(e)) from None
    row.approved_cards = [dict(c) for c in row.cards or []]
    row.approved_by = by
    row.approved_at = _now()
    db.commit()
    return row


def package(db: Session, project_id: str, version: str) -> list[dict]:
    """The approved page, for the release script's second step. Never a draft that is not
    approved, and it never waits."""
    try:
        row = runs.get_draft(db, project_id, version)
    except errors.NotFound:
        raise NotApproved(f"release {version} has no draft") from None
    if not is_approved(row):
        raise NotApproved(f"the story for {version} is not approved")
    return [dict(c) for c in row.approved_cards]


# Why the second step goes on without a story. The script prints the matching sentence.
NO_STORY = {
    "no_draft": "there is no draft",
    "failed": "the draft failed",
    "not_approved": "the draft was not approved",
    "no_answer": "the draft got no answer",
}


def package_offer(db: Session, project_id: str, version: str) -> dict:
    """What the second step may package: the approved page, or why it goes on without one.

    Never raises for a missing, failed, running or unapproved draft: a release is never
    blocked by this page. The approved path is `package()`, so a caller that skips this
    still cannot take an unapproved draft."""
    try:
        row = runs.get_draft(db, project_id, version)
    except errors.NotFound:
        return {"packaged": False, "reason": "no_draft", "cards": []}
    if row.state == "running":
        return {"packaged": False, "reason": "no_answer", "cards": []}
    if row.state == "failed":
        return {"packaged": False, "reason": "failed", "cards": []}
    if not is_approved(row):
        return {"packaged": False, "reason": "not_approved", "cards": []}
    return {"packaged": True, "reason": None, "cards": package(db, project_id, version)}


def mark_out(db: Session, project_id: str, version: str) -> ReleaseStoryDraft:
    """The page has gone out; later edits leave it as approved."""
    row = runs.get_draft(db, project_id, version)
    row.published_at = _now()
    db.commit()
    return row
