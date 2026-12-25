import logging
from collections.abc import Generator

from sqlalchemy import create_engine, event, text
from sqlalchemy import select
from sqlalchemy.orm import DeclarativeBase, Session, sessionmaker

from app.config import settings

connect_args = {"check_same_thread": False} if settings.is_sqlite else {}
engine = create_engine(settings.database_url, pool_pre_ping=True, connect_args=connect_args)


class LedgerSession(Session):
    """``get(Prd, stored_id)`` still resolves when that stored id is unique on the box.

    PRDs, pulled specs and spec-publish rows are unique per ``(project, id)`` (GRPH-2537).
    A string that matches one row is that row. Zero rows and two rows are both None: an
    ambiguous ``PRD-1`` is not a silent pick of one project. A tuple is the composite key
    and goes to the ordinary lookup.
    """

    def get(self, entity, ident, **kwargs):
        cls, attr = _composite_string_attr(entity)
        if cls is not None and isinstance(ident, str):
            return _get_unique_string(self, cls, attr, ident, kwargs)
        return super().get(entity, ident, **kwargs)


def _composite_string_attr(entity):
    from app.models import Prd, RemoteSpec, SpecPublish

    cls = entity if isinstance(entity, type) else None
    if cls is None:
        try:
            from sqlalchemy.orm import inspect as sa_inspect

            cls = sa_inspect(entity).class_
        except Exception:  # noqa: BLE001 — not a mapped class; ordinary get decides
            return None, None
    if cls is Prd:
        return Prd, "id"
    if cls is RemoteSpec or cls is SpecPublish:
        return cls, "prd_id"
    return None, None


def _get_unique_string(session: Session, cls, attr: str, ident: str, kwargs: dict):
    """The one row whose id column equals ``ident``, or None when it is missing or shared."""
    found: list = []
    seen: set[int] = set()
    for obj in session.new:
        if isinstance(obj, cls) and getattr(obj, attr, None) == ident and id(obj) not in seen:
            found.append(obj)
            seen.add(id(obj))
    # A caller that loaded EVERY row holding these ids (items.batched_row_lookups) registers
    # them here, and the identity map can answer without a statement. Outside that
    # registration a loaded row proves nothing: another project may hold the same id
    # unloaded, and picking the loaded one would be the silent guess this get refuses.
    complete = session.info.get("gb_complete_ids", {}).get(cls)
    if (complete is not None and ident in complete
            and not kwargs.get("options") and not kwargs.get("with_for_update")):
        # A mapping names the rows; a bare set says only that the identity map holds them all.
        rows = complete[ident] if isinstance(complete, dict) else [
            obj for obj in session.identity_map.values()
            if isinstance(obj, cls) and getattr(obj, attr, None) == ident]
        for obj in rows:
            if id(obj) not in seen:
                found.append(obj)
                seen.add(id(obj))
    else:
        stmt = select(cls).where(getattr(cls, attr) == ident).limit(2)
        options = kwargs.get("options")
        if options:
            stmt = stmt.options(*options)
        locked = kwargs.get("with_for_update")
        if locked:
            stmt = stmt.with_for_update() if locked is True else stmt.with_for_update(
                **(locked if isinstance(locked, dict) else {}))
        for obj in session.scalars(stmt):
            if id(obj) not in seen:
                found.append(obj)
                seen.add(id(obj))
    if len(found) != 1:
        return None
    obj = found[0]
    if kwargs.get("populate_existing"):
        from sqlalchemy import inspect as sa_inspect

        if sa_inspect(obj).persistent:
            session.refresh(obj)
    return obj


SessionLocal = sessionmaker(bind=engine, autoflush=False, autocommit=False, class_=LedgerSession)


# SQLite ships with foreign keys OFF, so it accepts writes Postgres refuses — an orphaned
# child, a parent deleted out from under one. Production is Postgres, so every such bug is
# invisible on the fast engine and fatal on the real one. D5 shipped exactly that: deleting
# a team before its members passed here and raised a ForeignKeyViolation there.
#
# Turning it on makes the two engines agree about what is a legal write, which is the whole
# point of running the suite twice.
if settings.is_sqlite:

    @event.listens_for(engine, "connect")
    def _sqlite_enforce_foreign_keys(dbapi_connection, _record):  # pragma: no cover - wiring
        cursor = dbapi_connection.cursor()
        cursor.execute("PRAGMA foreign_keys=ON")
        cursor.close()


class Base(DeclarativeBase):
    pass


def _sync_rule_library(db) -> None:
    """GRPH-1418: bring this worker's rule library up to the installed pack before the request
    reads it. Each uvicorn worker holds its own copy, and an install reloads only the worker
    that served it. A failed check leaves the loaded library in force and the request served."""
    from app.services import rule_toggles

    try:
        rule_toggles.sync_library(db)
    except Exception:  # noqa: BLE001 - a stale library beats a refused request
        logging.getLogger(__name__).warning("rule library sync failed", exc_info=True)
        db.rollback()


def get_db() -> Generator:
    db = SessionLocal()
    try:
        _sync_rule_library(db)
        yield db
    finally:
        db.close()


def init_db() -> None:
    """Create the pgvector extension (Postgres only) and all tables."""
    # Import models so they are registered on Base.metadata.
    from app import models  # noqa: F401

    if not settings.is_sqlite:
        with engine.connect() as conn:
            conn.execute(text("CREATE EXTENSION IF NOT EXISTS vector"))
            conn.commit()

    Base.metadata.create_all(bind=engine)
