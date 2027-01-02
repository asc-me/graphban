"""Idempotency for agent create calls.

An agent may retry a create after a timeout. If it passes the same
``idempotency_key``, we return the resource from the first call instead of making
a duplicate. Keys are global (they're random tokens the agent generates).
"""
# area: shared
from __future__ import annotations

from sqlalchemy.orm import Session

from app.models import IdempotencyKey


def lookup(db: Session, key: str) -> IdempotencyKey | None:
    if not key:
        return None
    return db.get(IdempotencyKey, key)


def remember(db: Session, key: str, tool: str, resource_id: str, *, commit: bool = True) -> None:
    """Record ``key``.

    ``commit=False`` leaves the row in the caller's transaction. ``create_item``
    needs that: the key has to be published by the same commit as the item, or a
    retry during the work after that commit sees the item and not the key
    (GRPH-2788).
    """
    if not key:
        return
    db.add(IdempotencyKey(key=key, tool=tool, resource_id=resource_id))
    if commit:
        db.commit()
