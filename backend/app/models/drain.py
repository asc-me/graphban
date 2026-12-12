"""The drain record (GRPH-2394, PRD GRPH-P122 "Drain record").

A drain is a ledger row, not a set of `gbfleet until` flags: one per repo, covering any number
of scopes (PRDs and lines). Adding a scope is a write an agent makes, so a running drain picks
it up on its next cycle with no reinstall and no new key.

Kept in its own module and re-exported from `app.models`, so `create_all` and every
`from app.models import ...` see it exactly as they see the rest.
"""
from __future__ import annotations

from datetime import datetime, timezone

from sqlalchemy import (
    JSON,
    BigInteger,
    Boolean,
    DateTime,
    ForeignKey,
    Integer,
    String,
    UniqueConstraint,
    false,
)
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.db import Base


def _utcnow() -> datetime:
    return datetime.now(timezone.utc)


class Drain(Base):
    """`drain(id, project, repo, scopes[], max_workers, spend_cap, merge, tiers, allows)`.

    `repo` is pinned at creation from the project's `repo_url` (normalized). NULL means the
    project never said which repository it is, not "any repository": a scope from ANOTHER
    project is then refused, because nothing can show it is the same checkout. A NULL is
    pinned by the drain's next write once the project has a `repo_url`; a pinned repo is never
    rewritten (`services/drains.py:_pin_repo`).

    `max_workers` and `spend_cap` NULL mean the drain sets no cap of its own; the host and the
    deployment/org limits still apply (PRD "Spend"). `spend_cap` is tokens over a rolling 24h,
    the unit of `gbfleet --cap` and the entitlement `token_budget`.
    """

    __tablename__ = "drains"
    __table_args__ = (UniqueConstraint("project_id", "name", name="uq_drain_project_name"),)

    id: Mapped[str] = mapped_column(String, primary_key=True)
    project_id: Mapped[str] = mapped_column(ForeignKey("projects.id"), index=True)
    # What an operator and an agent type: `add_to_drain(drain="main", ...)`. Unique per project.
    name: Mapped[str] = mapped_column(String)
    repo: Mapped[str | None] = mapped_column(String, nullable=True)
    max_workers: Mapped[int | None] = mapped_column(Integer, nullable=True)
    spend_cap: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    merge: Mapped[bool] = mapped_column(Boolean, default=False, server_default=false(),
                                        nullable=False)
    # `{lane_or_role: tier}` defaults for every scope; a scope's own `tiers` override them.
    tiers: Mapped[dict] = mapped_column(JSON, default=dict)
    # Capabilities every seat of the drain may use, e.g. `["psql"]`.
    allows: Mapped[list] = mapped_column(JSON, default=list)
    created_by: Mapped[str | None] = mapped_column(String, nullable=True)
    # GRPH-2398 ("Merge and review"): the drain's one merger, elected by a server lease. The
    # agent merging now and when its lease lapses; NULL agent = nobody holds it. Written only
    # by `services/drains.py:merger_lease`'s conditional UPDATE, never read-then-written.
    merger_agent_id: Mapped[str | None] = mapped_column(String, nullable=True)
    merger_expires_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True),
                                                               nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=_utcnow)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=_utcnow,
                                                 onupdate=_utcnow)

    scopes: Mapped[list["DrainScope"]] = relationship(
        back_populates="drain", cascade="all, delete-orphan", order_by="DrainScope.added_at")


class DrainScope(Base):
    """One PRD or one line inside a drain, with its optional per-scope settings.

    Exactly one of `prd_id` / `line_id` is set. Each is UNIQUE across all drains: the same PRD
    in two drains would be two supervisors minting onto one collision cluster, which is the
    double-build the PRD exists to remove, so the schema refuses it and not only the service.
    Both columns are nullable, and a NULL never collides with another NULL on either engine.
    """

    __tablename__ = "drain_scopes"

    id: Mapped[str] = mapped_column(String, primary_key=True)
    drain_id: Mapped[str] = mapped_column(ForeignKey("drains.id", ondelete="CASCADE"),
                                          index=True)
    prd_id: Mapped[str | None] = mapped_column(String, nullable=True, unique=True)
    line_id: Mapped[str | None] = mapped_column(String, nullable=True, unique=True)
    # Ordering across scopes when ready clusters outnumber seats; NULL sorts after any number.
    priority: Mapped[int | None] = mapped_column(Integer, nullable=True)
    tiers: Mapped[dict] = mapped_column(JSON, default=dict)
    allows: Mapped[list] = mapped_column(JSON, default=list)
    # Per-scope seat ceiling; NULL = only the drain's caps apply.
    max_seats: Mapped[int | None] = mapped_column(Integer, nullable=True)
    # Per-scope hard spend ceiling, tokens over a rolling 24h (GRPH-2400); NULL = only the
    # drain's shared cap and the deployment/org limits apply. It only ever stops this scope
    # earlier: the shared cap stops every scope, under its own ceiling or not.
    spend_cap: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    added_by: Mapped[str | None] = mapped_column(String, nullable=True)
    added_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=_utcnow)

    drain: Mapped[Drain] = relationship(back_populates="scopes")
