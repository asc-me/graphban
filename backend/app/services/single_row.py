"""Read a row by its primary key, creating it when it is missing, safely under a race (GRPH-3233).

``db.get(...)``, then ``db.add(...)`` when it answers None, fails when two requests do it at
once: both find nothing, both insert, and the second gets a unique violation, which the caller
sees as a 500.
"""
# area: shared
from __future__ import annotations

from sqlalchemy import inspect
from sqlalchemy.dialects import postgresql, sqlite
from sqlalchemy.orm import Session


def get_or_insert(db: Session, model, key: dict, **values) -> tuple[object, bool]:
    """``(row, created)`` for the primary key ``key`` (attribute name → value).

    ``values`` are written only by the call that creates the row. The insert is
    ``ON CONFLICT DO NOTHING``, so a lost race raises nothing and needs no rollback: the
    caller's own work, flushed or still pending, stays in its session exactly as it was. On
    Postgres the loser waits for the winner's transaction, then reads the row it committed.

    Never commits. The new row is part of the caller's transaction, so a caller that goes on to
    do slow work (a network call) should commit first or create the row afterwards.
    """
    mapper = inspect(model)
    ident = tuple(key[mapper.get_property_by_column(c).key] for c in mapper.primary_key)
    ident = ident[0] if len(ident) == 1 else ident
    row = db.get(model, ident)
    if row is not None:
        return row, False
    dialect = sqlite if db.get_bind().dialect.name == "sqlite" else postgresql
    table = mapper.local_table
    created = db.execute(
        dialect.insert(table)
        .values({mapper.columns[k]: v for k, v in {**key, **values}.items()})
        .on_conflict_do_nothing(index_elements=list(table.primary_key.columns))
        .returning(*table.primary_key.columns)).first() is not None
    return db.get_one(model, ident), created
