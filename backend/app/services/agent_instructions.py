"""Keep what an agent was told (GRPH-3731, P176 "Keep what an agent was told").

What a child is told has two parts: the brief the server builds (`delegation._text`) and the
text the fleet adds when it starts the child. The brief is stored on the delegation when it
is handed over. The fleet posts its part on the launch post it already sends
(`POST /api/fleet/attempts`); this module joins the stored brief, removes the access key
and the seat token, and stores the result once per distinct text, by its hash.

- An attempt with no `instructions_hash` reads "not recorded", never as empty instructions.
- The text is deleted `RETENTION_DAYS` after the last delegation that used it. The row, its
  hash and its skill versions stay, and `text_deleted_at` says the text is gone.
- Nothing here refuses anything, and nothing here is sent to the console (P176 D4, D5).
"""
# area: fleet
from __future__ import annotations

import hashlib
import re
from datetime import datetime, timedelta

from sqlalchemy import select, update
from sqlalchemy.orm import Session

from app.models import AgentInstruction, Delegation, utcnow

RETENTION_DAYS = 180
REDACTED = "[redacted]"
#: The fleet's part is capped so one post cannot fill the table.
MAX_TEXT = 200_000

_KEY_RE = re.compile(r"\b(?:gb_sk_|al_sk_|gb_wk_)[A-Za-z0-9_\-]{6,}")
_SEAT_RE = re.compile(r"\b(?:WORKER|PLANNER|ALLINONE|REVIEWER)-[A-Z0-9]{6}\b")
_SKILL_RE = re.compile(r"\bgraphban-[a-z][a-z0-9-]*")
_SEPARATOR = "\n\n--- the brief the server built ---\n\n"


def scrub(text: str, secrets: list[str | None] | None = None) -> str:
    """The text with the access key and the seat token removed, whatever the caller sent."""
    for s in sorted({s for s in (secrets or []) if s and len(s) >= 4}, key=len, reverse=True):
        text = text.replace(s, REDACTED)
    return _SEAT_RE.sub(REDACTED, _KEY_RE.sub(REDACTED, text))


def digest(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def skill_versions(text: str) -> dict[str, str]:
    """Each Graphban skill the text names, with the version the pack carried (null: unknown)."""
    names = sorted(set(_SKILL_RE.findall(text)))
    if not names:
        return {}
    try:
        from app.services import playbooks

        by_name = {f["path"].split("/")[-2]: f["sha256"][:12]
                   for f in playbooks.load_files()
                   if f.get("kind") == "skill" and f["path"].endswith("/SKILL.md")}
    except Exception:  # noqa: BLE001 — a pack that cannot be read is unknown, not a failure
        by_name = {}
    return {n: by_name.get(n) for n in names}


def remember_brief(delegation: Delegation, brief_text: str | None,
                   secrets: list[str | None] | None = None) -> None:
    """Keep the brief that was handed over. Does not set `instructions_hash`: until the
    fleet posts its part, the attempt still reads "not recorded"."""
    text = scrub((brief_text or "").strip()[:MAX_TEXT], secrets)
    delegation.instructions_brief = text or None


def record(db: Session, delegation: Delegation, *, fleet_text: str | None,
           brief_text: str | None = None, secrets: list[str | None] | None = None,
           now: datetime | None = None) -> str | None:
    """Store what this delegation's child was sent and point the delegation at it.

    Returns the hash, or None when there was nothing to keep. Does not commit.
    """
    parts = [p for p in ((fleet_text or "").strip(), (brief_text or "").strip()) if p]
    if not parts:
        return None
    text = scrub(_SEPARATOR.join(parts)[:MAX_TEXT], secrets)
    h = digest(text)
    now = now or utcnow()
    row = db.get(AgentInstruction, h)
    if row is None:
        db.add(AgentInstruction(hash=h, text=text, skills=skill_versions(text),
                                created_at=now, last_used_at=now))
        db.flush()  # a second record of this text in the same session finds the row
    else:
        row.last_used_at = now
        if row.text is None:
            # The text came back after it was purged: it is kept again, and is no longer gone.
            row.text, row.text_deleted_at = text, None
    delegation.instructions_hash = h
    return h


def for_delegation(db: Session, delegation: Delegation) -> dict:
    """What a reader sees for one attempt. `recorded` is False when there is no kept text."""
    h = delegation.instructions_hash
    row = db.get(AgentInstruction, h) if h else None
    if row is None or row.text is None:
        return {"recorded": False, "hash": h, "text": None,
                "skills": (row.skills if row else {}) or {}}
    return {"recorded": True, "hash": h, "text": row.text, "skills": row.skills or {}}


def purge_expired(db: Session, *, now: datetime | None = None) -> int:
    """Delete text last used over `RETENTION_DAYS` ago; the hash and skills stay. Commits."""
    cutoff = (now or utcnow()) - timedelta(days=RETENTION_DAYS)
    res = db.execute(update(AgentInstruction)
                     .where(AgentInstruction.text.is_not(None),
                            AgentInstruction.last_used_at < cutoff)
                     .values(text=None, text_deleted_at=now or utcnow()))
    db.commit()
    return int(res.rowcount or 0)
