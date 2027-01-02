"""Starting, watching, stopping and saving the draft of a release story (GRPH-3779, P177).

`release_story_draft.draft_cards` does the drafting; this file is its caller. A draft is one row
per (project, version) in `release_story_drafts`. Starting one returns at once and the drafting
runs on its own thread, with its own database sessions, so no request is held open. The chat
model is the project's own (`platform.resolve_chat`, the path other chat calls take), each call
tagged `release_story` so it is recorded with the other AI calls.

The owning thread writes `heartbeat_at` while it runs. A `running` row whose heartbeat has gone
quiet is a draft whose worker died. A worker start marks only those failed, so a draft still
running in another worker is left alone; a restart quicker than `STALE_SECONDS` finds the last
beat still fresh, so every read, stop and edit checks again (`get_draft`) and saves the draft
as failed once the beat is too old. No draft reads as running for ever.
"""
# area: accounts
from __future__ import annotations

import json
import logging
import threading
import time
from datetime import datetime, timedelta, timezone

from sqlalchemy import or_, select, update
from sqlalchemy.exc import IntegrityError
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

#: How often the owning thread writes the draft's heartbeat.
BEAT_SECONDS = 5.0
#: A running draft with no heartbeat for this long is lost. Twelve missed beats: a slow
#: database delays a beat by seconds, and calling a live draft dead would start a second
#: one beside it.
STALE_SECONDS = 60.0
#: What a draft whose worker is gone says in `error`.
LOST = "the server restarted during the draft"


class DraftInvalid(ValueError):
    pass


class NeedsConfirm(Exception):
    """Replacing a card a person edited needs an explicit yes."""


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _aware(dt: datetime | None) -> datetime | None:
    if dt is None:
        return None
    if dt.tzinfo is None:
        return dt.replace(tzinfo=timezone.utc)
    return dt


def _live(row: ReleaseStoryDraft) -> bool:
    """True when this running draft is still being written by a worker."""
    if row.state != "running":
        return False
    beat = _aware(row.heartbeat_at)
    if beat is None:
        return False
    return (_now() - beat).total_seconds() <= STALE_SECONDS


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
    """The saved draft. One still `running` with a heartbeat gone quiet is saved as failed
    first, so a read, a stop or an edit never answers `running` for a draft nobody writes."""
    row = db.scalar(select(ReleaseStoryDraft).where(
        ReleaseStoryDraft.project_id == project_id, ReleaseStoryDraft.version == version))
    if row is None:
        raise errors.NotFound(f"no draft for release {version}")
    if row.state == "running" and not _live(row):
        _fail_lost(db, ReleaseStoryDraft.id == row.id)
        db.refresh(row)
    return row


def draft_dict(row: ReleaseStoryDraft) -> dict:
    return {"version": row.version, "state": row.state, "tickets_done": row.tickets_done,
            "cards_done": row.cards_done, "cards": list(row.cards or []),
            "edited": list(row.edited or []), "error": row.error,
            "stop_requested": bool(row.stop_requested), "started_by": row.started_by,
            "started_at": row.started_at.isoformat() if row.started_at else None,
            "finished_at": row.finished_at.isoformat() if row.finished_at else None,
            "approved": row.approved_cards is not None and row.approved_at is not None,
            "approved_by": row.approved_by or None,
            "approved_at": row.approved_at.isoformat() if row.approved_at else None,
            "out": row.published_at is not None}


def _count_done(db: Session, row: ReleaseStoryDraft) -> int:
    return len(story_svc.ticket_facts(db, _release_of(row)))


def _stale_clause(now: datetime):
    cutoff = now - timedelta(seconds=STALE_SECONDS)
    return or_(ReleaseStoryDraft.state != "running",
               ReleaseStoryDraft.heartbeat_at.is_(None),
               ReleaseStoryDraft.heartbeat_at < cutoff)


def _fail_lost(db: Session, *where) -> int:
    """Save as failed each `running` draft matching `where` whose heartbeat has gone quiet.

    One statement that names the quiet heartbeat itself: a beat or a new start that lands
    first leaves the row as it is. The cards saved so far are kept."""
    now = _now()
    cutoff = now - timedelta(seconds=STALE_SECONDS)
    done = db.execute(
        update(ReleaseStoryDraft)
        .where(ReleaseStoryDraft.state == "running",
               or_(ReleaseStoryDraft.heartbeat_at.is_(None),
                   ReleaseStoryDraft.heartbeat_at < cutoff), *where)
        .values(state="failed", error=LOST, finished_at=now),
        execution_options={"synchronize_session": False},
    )
    db.commit()
    return done.rowcount


def start(db: Session, project_id: str, version: str, commits: list[str], *, started_by: str,
          ticket: str | None = None, replace_edited: bool = False, ask=None,
          ) -> tuple[ReleaseStoryDraft, bool]:
    """Start a draft of the whole release, or of one card (`ticket`). Returns `(draft, started)`.

    A draft already running with a live heartbeat is returned as it is (`started` False).
    Drafting again keeps the cards a person edited; with `ticket` naming an edited card, or
    `replace_edited`, they are replaced, and only on that explicit yes. The edited mark stays
    until the new card is saved."""
    version = (version or "").strip()
    if not version:
        raise DraftInvalid("send a release version")
    row = db.scalar(select(ReleaseStoryDraft).where(
        ReleaseStoryDraft.project_id == project_id, ReleaseStoryDraft.version == version))
    if row is not None and _live(row):
        return row, False
    sent = [c.strip().lower() for c in (commits or []) if isinstance(c, str) and c.strip()]
    now = _now()
    created = False
    if row is None:
        row = ReleaseStoryDraft(project_id=project_id, version=version, cards=[], edited=[],
                                commits=sent, heartbeat_at=now)
        db.add(row)
        try:
            db.flush()
            created = True
        except IntegrityError:
            db.rollback()
            row = db.scalar(select(ReleaseStoryDraft).where(
                ReleaseStoryDraft.project_id == project_id,
                ReleaseStoryDraft.version == version))
            if row is not None and _live(row):
                return row, False
            if row is None:
                raise
    elif sent:
        row.commits = sent
    if ticket is not None:
        have = {c["ticket"] for c in row.cards or []}
        if have and ticket not in have:
            raise DraftInvalid(f"{ticket} is not a card in this draft")
        if ticket in (row.edited or []) and not replace_edited:
            raise NeedsConfirm(f"{ticket} was edited by a person; send replace_edited to "
                               "replace it")
    tickets_done = _count_done(db, row)
    cards_done = len(row.edited or []) if ticket is None else row.cards_done
    if created:
        row.state, row.error, row.stop_requested = "running", "", False
        row.started_by, row.started_at, row.finished_at = started_by, now, None
        row.heartbeat_at, row.tickets_done = now, tickets_done
        if ticket is None:
            row.cards_done = cards_done
        db.commit()
        db.refresh(row)
    else:
        claimed = db.execute(
            update(ReleaseStoryDraft)
            .where(ReleaseStoryDraft.id == row.id, _stale_clause(now))
            .values(state="running", error="", stop_requested=False, started_by=started_by,
                    started_at=now, finished_at=None, heartbeat_at=now, tickets_done=tickets_done,
                    cards_done=cards_done if ticket is None else row.cards_done,
                    commits=sent or row.commits),
            execution_options={"synchronize_session": False},
        )
        if claimed.rowcount == 0:
            db.rollback()
            row = get_draft(db, project_id, version)
            return row, False
        db.commit()
        db.refresh(row)
    draft_id = row.id
    _spawn(lambda: run(draft_id, ticket=ticket, ask=ask, replace_edited=replace_edited))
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


def _beat(draft_id: str, stop: threading.Event) -> None:
    while not stop.wait(BEAT_SECONDS):
        try:
            _save(draft_id, heartbeat_at=_now())
        except Exception:  # noqa: BLE001 - a missed beat is retried on the next interval
            logger.warning("release story draft %s heartbeat failed", draft_id, exc_info=True)


def run(draft_id: str, *, ticket: str | None = None, ask=None, clock=time.monotonic,
        replace_edited: bool = False) -> None:
    """Draft and save. Never raises: a failure ends the draft as `failed`, keeping its cards."""
    finished: dict[str, dict] = {}
    base: list[dict] = []
    tickets: list[str] = []
    stop_beat = threading.Event()
    beat = threading.Thread(target=_beat, args=(draft_id, stop_beat), daemon=True,
                            name="release-story-beat")
    beat.start()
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
            texts = rsd.release_source_texts(db, release, facts)
            if ask is None:
                from app.services import platform as platform_svc

                ask = make_ask(platform_svc.resolve_chat(db, project_id).chat, project_id)
            row.heartbeat_at = _now()
            db.commit()
        finally:
            db.close()
        tickets = [e["ticket"] for e in entries]
        live = set(tickets)
        old = {c["ticket"]: c for c in base}
        if ticket is not None:
            if ticket not in live:
                raise DraftInvalid(f"{ticket} is not a ticket in this release")
            kept = {t: old[t] for t in old if t != ticket and t in live}
        elif replace_edited:
            kept = {}
        else:
            kept = {t: old[t] for t in edited if t in old and t in live}
        total = len(entries)

        def progress(done, _total):
            _save(draft_id, cards_done=done if ticket is None else 1, heartbeat_at=_now())

        def batch(cards):
            finished.update(cards)
            merged = _cap_large(_merge(base, finished, tickets), edited)
            _save(draft_id, cards=merged, heartbeat_at=_now())

        out = rsd.draft_cards(entries, facts, ask, clock=clock, kept=kept,
                              should_stop=lambda: _stop_requested(draft_id),
                              on_progress=progress, on_batch=batch, source_texts=texts)
        if ticket is not None and out["state"] != "ready":
            cards = _cap_large(_merge(base, {}, tickets), edited)
            _save(draft_id, cards=cards, cards_done=len(cards), state="failed",
                  error="the redraft failed", finished_at=_now(), heartbeat_at=_now())
            return
        # Only what the model wrote in this run goes over the earlier cards. A ticket the run
        # did not reach (stopped, out of time, a failed batch) keeps the card it already has,
        # and gets a plain card only when it has none.
        written = {t for t in finished if t not in kept}
        new = {c["ticket"]: c for c in out["cards"]
               if c["ticket"] in written or c["ticket"] not in old}
        # A card a person edited stays marked until a new card for it is saved.
        saved_edited = [t for t in edited if t in live and t not in written]
        cards = _cap_large(_merge(base, new, tickets), saved_edited)
        _save(draft_id, cards=cards, cards_done=len(cards) if ticket is None else total,
              state=out["state"], edited=saved_edited, error="", finished_at=_now(),
              heartbeat_at=_now())
    except Exception as exc:  # noqa: BLE001 - the draft ends failed and keeps what it has
        logger.warning("release story draft %s failed", draft_id, exc_info=True)
        if ticket is not None:
            kept_cards = _merge(base, {}, tickets) if tickets else list(base)
        else:
            kept_cards = _merge(base, finished, tickets) if tickets else list(base)
        _save(draft_id, cards=kept_cards, state="failed",
              error=(str(exc) or type(exc).__name__)[:300], finished_at=_now(),
              heartbeat_at=_now())
    finally:
        stop_beat.set()


def _merge(base: list[dict], new: dict[str, dict], tickets: list[str]) -> list[dict]:
    """The saved cards: earlier ones with the new ones over them, in release order.

    A ticket that is no longer in the release is dropped. A redrafted card keeps the
    `order` of its place in the release."""
    by = {c["ticket"]: dict(c) for c in base}
    for t, c in new.items():
        card = dict(c)
        if t in by and "order" in by[t] and tickets and t in tickets:
            card["order"] = tickets.index(t)
        by[t] = card
    if tickets:
        wanted = set(tickets)
        by = {t: c for t, c in by.items() if t in wanted}
        order = {t: i for i, t in enumerate(tickets)}
        cards = sorted(by.values(), key=lambda c: (order.get(c["ticket"], c.get("order", 0)),
                                                   c["ticket"]))
        for c in cards:
            if c["ticket"] in order:
                c["order"] = order[c["ticket"]]
        return cards
    return list(by.values())


def _cap_large(cards: list[dict], edited: list[str]) -> list[dict]:
    """At most six large cards. A card a person edited keeps its size."""
    kept = set(edited or [])
    over = sum(1 for c in cards if c.get("large")) - story_svc.MAX_LARGE
    out = [dict(c) for c in cards]
    for c in reversed(out):
        if over <= 0:
            break
        if c.get("large") and c["ticket"] not in kept:
            c["large"] = False
            over -= 1
    return out


def stop(db: Session, project_id: str, version: str) -> ReleaseStoryDraft:
    """Ask a running draft to stop. It keeps what it has: a ticket with no card yet gets a
    plain one, and a ticket that already has a card keeps it."""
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
    """A `running` draft whose heartbeat has gone quiet has no worker: mark it failed.

    A draft whose heartbeat is still fresh is running in this or another worker and is left
    alone, so a worker start does not fail a draft the others are still writing."""
    return _fail_lost(db)
