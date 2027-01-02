"""Starting, watching, stopping and saving the draft of a release story (GRPH-3779, P177).

`release_story_draft.draft_cards` does the drafting; this file is its caller. A draft is one row
per (project, version) in `release_story_drafts`. Starting one returns at once and the drafting
runs on its own thread, with its own database sessions, so no request is held open. The chat
model is the project's own (`platform.resolve_chat`, the path other chat calls take), each call
tagged `release_story` so it is recorded with the other AI calls.
"""
# area: accounts
from __future__ import annotations

import json
import logging
import threading
import time
from datetime import datetime, timezone

from sqlalchemy import select
from sqlalchemy.orm import Session

from app import errors
from app.models import Release, ReleaseStoryDraft
from app.providers import llm_meter
from app.services import release_story as story_svc
from app.services import release_story_draft as rsd

logger = logging.getLogger("graphban.release_story")

FEATURE = "release_story"
SYSTEM = ("You draft release pages. Reply with one JSON object {\"cards\": [...]} and nothing "
          "else: one card per ticket given, each with ticket, group, title, what_changed, "
          "how_it_helps, large, picture, try_it and sources.")
STATES = ("running", "ready", "partial", "stopped", "timed_out", "failed")


class DraftInvalid(ValueError):
    pass


class NeedsConfirm(Exception):
    """Replacing a card a person edited needs an explicit yes."""


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _spawn(fn) -> None:
    """Run `fn` off the request. Tests replace this to run it on the spot."""
    threading.Thread(target=fn, daemon=True, name="release-story-draft").start()


def _json_of(text: str):
    """The model's answer as JSON: the whole reply, or the object inside a fenced/chatty one."""
    text = (text or "").strip()
    try:
        return json.loads(text)
    except ValueError:
        a, b = text.find("{"), text.rfind("}")
        if a < 0 or b <= a:
            raise story_svc.StoryInvalid("the model did not return JSON") from None
        try:
            return json.loads(text[a:b + 1])
        except ValueError:
            raise story_svc.StoryInvalid("the model did not return JSON") from None


def make_ask(chat, project_id: str):
    """`ask(prompt, timeout=seconds)` over the project's chat model, tagged for the AI-call
    record. `timeout` is the batch's own limit and is passed to `chat.chat`, so the provider
    waits that long rather than `llm_timeout_seconds`; `_ask_bounded` still ends a hung call."""

    def ask(prompt: str, *, timeout: float):
        with llm_meter.llm_context(feature=FEATURE, project_id=project_id):
            return _json_of(chat.chat(system=SYSTEM, context="", question=prompt,
                                      timeout=timeout))

    return ask


def _release_of(row: ReleaseStoryDraft) -> Release:
    """The release as it will be recorded: a saved one if there is, else from the row."""
    commits = list(row.commits or [])
    return Release(project_id=row.project_id, version=row.version, tag=row.version,
                   commit=(commits[-1] if commits else row.version), commits=commits,
                   published_at=_now())


def get_draft(db: Session, project_id: str, version: str) -> ReleaseStoryDraft:
    row = db.scalar(select(ReleaseStoryDraft).where(
        ReleaseStoryDraft.project_id == project_id, ReleaseStoryDraft.version == version))
    if row is None:
        raise errors.NotFound(f"no draft for release {version}")
    return row


def draft_dict(row: ReleaseStoryDraft) -> dict:
    return {"version": row.version, "state": row.state, "tickets_done": row.tickets_done,
            "cards_done": row.cards_done, "cards": list(row.cards or []),
            "edited": list(row.edited or []), "error": row.error,
            "stop_requested": bool(row.stop_requested), "started_by": row.started_by,
            "started_at": row.started_at.isoformat() if row.started_at else None,
            "finished_at": row.finished_at.isoformat() if row.finished_at else None}


def _count_done(db: Session, row: ReleaseStoryDraft) -> int:
    return len(story_svc.ticket_facts(db, _release_of(row)))


def start(db: Session, project_id: str, version: str, commits: list[str], *, started_by: str,
          ticket: str | None = None, replace_edited: bool = False, ask=None,
          ) -> tuple[ReleaseStoryDraft, bool]:
    """Start a draft of the whole release, or of one card (`ticket`). Returns `(draft, started)`.

    A draft already running is returned as it is (`started` False). Drafting again keeps the
    cards a person edited; with `ticket` naming an edited card, or `replace_edited`, they are
    replaced, and only on that explicit yes."""
    version = (version or "").strip()
    if not version:
        raise DraftInvalid("send a release version")
    row = db.scalar(select(ReleaseStoryDraft).where(
        ReleaseStoryDraft.project_id == project_id, ReleaseStoryDraft.version == version))
    if row is not None and row.state == "running":
        return row, False
    sent = [c.strip().lower() for c in (commits or []) if isinstance(c, str) and c.strip()]
    if row is None:
        row = ReleaseStoryDraft(project_id=project_id, version=version, cards=[], edited=[],
                                commits=sent)
        db.add(row)
    elif sent:
        row.commits = sent
    if ticket is not None:
        have = {c["ticket"] for c in row.cards or []}
        if have and ticket not in have:
            raise DraftInvalid(f"{ticket} is not a card in this draft")
        if ticket in (row.edited or []) and not replace_edited:
            raise NeedsConfirm(f"{ticket} was edited by a person; send replace_edited to "
                               "replace it")
        row.edited = [t for t in row.edited or [] if t != ticket]
    elif replace_edited:
        row.edited = []
    row.state, row.error, row.stop_requested = "running", "", False
    row.started_by, row.started_at, row.finished_at = started_by, _now(), None
    row.tickets_done = _count_done(db, row)
    if ticket is None:
        row.cards_done = len(row.edited or [])
    db.flush()
    draft_id = row.id
    db.commit()
    _spawn(lambda: run(draft_id, ticket=ticket, ask=ask))
    return row, True


def _session():
    from app.db import SessionLocal

    return SessionLocal()


def _save(draft_id: str, **fields) -> ReleaseStoryDraft | None:
    db = _session()
    try:
        row = db.get(ReleaseStoryDraft, draft_id)
        if row is None:
            return None
        for k, v in fields.items():
            setattr(row, k, v)
        db.commit()
        return row
    finally:
        db.close()


def _stop_requested(draft_id: str) -> bool:
    db = _session()
    try:
        row = db.get(ReleaseStoryDraft, draft_id)
        return row is None or bool(row.stop_requested)
    finally:
        db.close()


def run(draft_id: str, *, ticket: str | None = None, ask=None, clock=time.monotonic) -> None:
    """Draft and save. Never raises: a failure ends the draft as `failed`, keeping its cards."""
    finished: dict[str, dict] = {}
    base: list[dict] = []
    try:
        db = _session()
        try:
            row = db.get(ReleaseStoryDraft, draft_id)
            if row is None:
                return
            project_id, edited = row.project_id, list(row.edited or [])
            base = list(row.cards or [])
            release = _release_of(row)
            facts = story_svc.ticket_facts(db, release)
            entries = [rsd.ticket_entry(i) for i in rsd.release_items(db, release, facts)]
            if ask is None:
                from app.services import platform as platform_svc

                ask = make_ask(platform_svc.resolve_chat(db, project_id).chat, project_id)
        finally:
            db.close()
        old = {c["ticket"]: c for c in base}
        if ticket is not None:
            entries = [e for e in entries if e["ticket"] == ticket]
            if not entries:
                raise DraftInvalid(f"{ticket} is not a ticket in this release")
            kept: dict = {}
        else:
            kept = {t: old[t] for t in edited if t in old}
        total = len(entries)

        def progress(done, _total):
            _save(draft_id, cards_done=done if ticket is None else 1)

        def batch(cards):
            finished.update(cards)
            _save(draft_id, cards=_merge(base, finished, ticket, entries))

        out = rsd.draft_cards(entries, facts, ask, clock=clock, kept=kept,
                              should_stop=lambda: _stop_requested(draft_id),
                              on_progress=progress, on_batch=batch)
        cards = _merge(base, {c["ticket"]: c for c in out["cards"]}, ticket, entries)
        _save(draft_id, cards=cards, cards_done=len(cards) if ticket is None else total,
              state=out["state"], finished_at=_now())
    except Exception as exc:  # noqa: BLE001 - the draft ends failed and keeps what it has
        logger.warning("release story draft %s failed", draft_id, exc_info=True)
        _save(draft_id, cards=_merge(base, finished, ticket, []), state="failed",
              error=(str(exc) or type(exc).__name__)[:300], finished_at=_now())


def _merge(base: list[dict], new: dict[str, dict], ticket: str | None, entries: list[dict]
           ) -> list[dict]:
    """The saved cards: earlier ones with the new ones over them, in release order."""
    by = {c["ticket"]: c for c in base}
    by.update(new)
    order = {e["ticket"]: i for i, e in enumerate(entries)}
    return sorted(by.values(), key=lambda c: (order.get(c["ticket"], c.get("order", 0)),
                                              c["ticket"]))


def stop(db: Session, project_id: str, version: str) -> ReleaseStoryDraft:
    """Ask a running draft to stop. It keeps what it has; the rest is plain cards."""
    row = get_draft(db, project_id, version)
    if row.state == "running":
        row.stop_requested = True
        db.commit()
    return row


def edit_card(db: Session, project_id: str, version: str, card: dict) -> ReleaseStoryDraft:
    """Save a person's version of one card; a redraft keeps it until told otherwise."""
    row = get_draft(db, project_id, version)
    if row.state == "running":
        raise DraftInvalid("the draft is still running; stop it first")
    facts = story_svc.ticket_facts(db, _release_of(row))
    try:
        new = story_svc._card(card, facts)
    except story_svc.StoryInvalid as e:
        raise DraftInvalid(str(e)) from None
    cards = [new if c["ticket"] == new["ticket"] else c for c in row.cards or []]
    if new["ticket"] not in {c["ticket"] for c in cards}:
        raise DraftInvalid(f"{new['ticket']} is not a card in this draft")
    row.cards = cards
    row.edited = sorted({*(row.edited or []), new["ticket"]})
    db.commit()
    return row


def mark_interrupted(db: Session) -> int:
    """A draft still `running` when the server starts has no thread: mark it failed."""
    rows = db.scalars(select(ReleaseStoryDraft).where(
        ReleaseStoryDraft.state == "running")).all()
    for r in rows:
        r.state, r.error, r.finished_at = "failed", "the server restarted during the draft", _now()
    db.commit()
    return len(rows)
