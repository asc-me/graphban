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
    # GRPH-2411 ("Outposts"): how long a host's cluster lease lasts without renewal. NULL is
    # the agent presence timeout (150s by default); a drain whose hosts sit on slow links may
    # set a longer window here.
    lease_seconds: Mapped[int | None] = mapped_column(Integer, nullable=True)
    # GRPH-2612. Null is "not measured", not zero waits. Hosts post their own slice
    # under `by_host` so one declaration does not erase another's.
    reservation_waits: Mapped[dict | None] = mapped_column(JSON, nullable=True)
    # GRPH-2633 (P134 "Seeing the GitHub budget"). Null is "no host has reported a
    # GitHub rate limit", not "no limit was hit". Hosts post their own slice under
    # `by_host` so one declaration does not erase another's; the payload aggregates
    # the last event per identity across hosts.
    github_rate_limits: Mapped[dict | None] = mapped_column(JSON, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=_utcnow)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=_utcnow,
                                                 onupdate=_utcnow)

    scopes: Mapped[list["DrainScope"]] = relationship(
        back_populates="drain", cascade="all, delete-orphan", order_by="DrainScope.added_at")
    leases: Mapped[list["DrainLease"]] = relationship(
        cascade="all, delete-orphan", order_by="DrainLease.granted_at")
    hosts: Mapped[list["DrainHost"]] = relationship(
        cascade="all, delete-orphan", order_by="DrainHost.host")
    cycles: Mapped[list["DrainCycle"]] = relationship(
        cascade="all, delete-orphan", order_by="DrainCycle.finished_at")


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


class DrainLease(Base):
    """One item of a cluster a host leased from its drain (GRPH-2411, P122 "Outposts").

    A host asks for a whole cluster; the server writes one row per item, and `item_id` is
    UNIQUE, so no item is ever leased to two hosts at once — the schema is the arbiter, not a
    read-then-write. A row whose `expires_at` has passed is lapsed: another host may take it,
    after checking that `branch` did not move past `head` (the last commit the holder
    reported). When it moved with work that has not landed, the items whose lease names
    that branch are held for a person instead of being built twice (GRPH-2677).
    """

    __tablename__ = "drain_leases"

    id: Mapped[str] = mapped_column(String, primary_key=True)
    drain_id: Mapped[str] = mapped_column(ForeignKey("drains.id", ondelete="CASCADE"),
                                          index=True)
    item_id: Mapped[str] = mapped_column(String, unique=True)
    # The key as the host named it, so the record reads without a join per row.
    item_key: Mapped[str] = mapped_column(String)
    # The supervisor (planner) agent that holds it, and the machine it runs on.
    agent_id: Mapped[str] = mapped_column(String, index=True)
    host: Mapped[str] = mapped_column(String, default="")
    # The seat's branch and the last commit the holder reported on it; NULL until a seat runs.
    branch: Mapped[str | None] = mapped_column(String, nullable=True)
    head: Mapped[str | None] = mapped_column(String, nullable=True)
    granted_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=_utcnow)
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))


class DrainHost(Base):
    """What one host attached to a drain declared on its latest cycle (GRPH-2411, GRPH-2596).

    One row per (drain, host id) once the host declares an id. Two machines may report the
    same hostname; the id is what distinguishes them, and it is unique per drain when set.
    A row with no id is an older client, still one per hostname. `seen_at` older than the
    drain's lease window is a host that has stopped declaring, and is reported as not live,
    never dropped silently.
    """

    __tablename__ = "drain_hosts"
    __table_args__ = (UniqueConstraint("drain_id", "host_id", name="uq_drain_host_id"),)

    id: Mapped[str] = mapped_column(String, primary_key=True)
    drain_id: Mapped[str] = mapped_column(ForeignKey("drains.id", ondelete="CASCADE"),
                                          index=True)
    host: Mapped[str] = mapped_column(String)
    # The random id the host saved. NULL means this declaration carried none — an older
    # client, not a collision, and not "nobody looked".
    host_id: Mapped[str | None] = mapped_column(String, nullable=True)
    # The secret the last accepted declaration of `host_id` returned (GRPH-2596). A
    # restart sends it and keeps the id; it is not part of the hosts list, because a
    # reader of that list could otherwise declare as this machine. NULL: none issued.
    host_proof: Mapped[str | None] = mapped_column(String, nullable=True)
    # The agent a copied proof displaced, the proof that agent still holds, and that
    # row's seen_at at the displacement. The agent can take the id back until
    # prior_seen_at plus the lease window, which is as long as it could still be live.
    # A renewal by the new holder does not clear it. NULL: nobody to reclaim.
    prior_agent_id: Mapped[str | None] = mapped_column(String, nullable=True)
    prior_proof: Mapped[str | None] = mapped_column(String, nullable=True)
    prior_seen_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    agent_id: Mapped[str] = mapped_column(String)
    # How many MORE seats the host offered this cycle; NULL is "could not measure".
    capacity: Mapped[int | None] = mapped_column(Integer, nullable=True)
    adapters: Mapped[list] = mapped_column(JSON, default=list)
    # Seats (live children) the host runs for this drain now.
    seats: Mapped[int] = mapped_column(Integer, default=0)
    # GRPH-2594. Public scope keys this host may seat. Empty or NULL seats the whole record.
    # Replaced on every declaration, so a host that stops naming a limit seats everything again.
    scopes: Mapped[list] = mapped_column(JSON, nullable=True, default=list)
    # GRPH-2598. What this declaration measured: usable adapter names plus "gh"
    # and/or "push". NULL is not a list — a row from before the column, or a post
    # that omitted the field — and the merger lease reads it as lacking gh. An
    # empty list is a declaration that measured none. Unread is not "has gh".
    capabilities: Mapped[list | None] = mapped_column(JSON, nullable=True, default=None)
    seen_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=_utcnow)


class DrainToken(Base):
    """One GitHub installation token the box minted for a drain host (GRPH-2632, P134).

    The token is stored ENCRYPTED (`app.security.secrets`), never shown on any read
    surface, and kept until it expires: that is what lets revoking the host's drain
    credential revoke the token on GitHub at once (owner decision 2026-12-17). A row
    past `expires_at` is dead on GitHub's side and is swept; `revoked_at` records a
    revocation GitHub confirmed, and `revoke_problem` names one it could not — an
    unrevoked token must not read as revoked.
    """

    __tablename__ = "drain_tokens"

    id: Mapped[str] = mapped_column(String, primary_key=True)
    drain_id: Mapped[str] = mapped_column(ForeignKey("drains.id", ondelete="CASCADE"),
                                          index=True)
    # The credential that asked. No FK: keys are soft-revoked, and the sweep reads by id.
    api_key_id: Mapped[str] = mapped_column(String, index=True)
    agent_id: Mapped[str] = mapped_column(String)
    host: Mapped[str] = mapped_column(String)
    host_id: Mapped[str | None] = mapped_column(String, nullable=True)
    # `owner/name`, the repository the token is scoped to.
    repository: Mapped[str] = mapped_column(String)
    installation_id: Mapped[str] = mapped_column(String)
    token: Mapped[str] = mapped_column(String)
    granted_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=_utcnow)
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    revoked_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    revoke_problem: Mapped[str] = mapped_column(String, default="")


class DrainCycle(Base):
    """One finished drain cycle on one host (GRPH-2627).

    A row is a cycle that ended, not a declaration still in progress. `stalled` is
    always set: a missing stall is not a clean cycle, so the column is not nullable.
    `channel` is `beta`, `stable`, or empty. Empty means the host did not say which
    channel its box is on, and that is not Beta. Versions are the exact strings the
    host ran (`0.18.76rc1`, `2026.12.49`); empty means that package was not reported
    and does not match a cut.
    """

    __tablename__ = "drain_cycles"

    id: Mapped[str] = mapped_column(String, primary_key=True)
    drain_id: Mapped[str] = mapped_column(ForeignKey("drains.id", ondelete="CASCADE"),
                                          index=True)
    host: Mapped[str] = mapped_column(String)
    host_id: Mapped[str | None] = mapped_column(String, nullable=True)
    fleet_version: Mapped[str] = mapped_column(String, default="")
    box_version: Mapped[str] = mapped_column(String, default="")
    cli_version: Mapped[str] = mapped_column(String, default="")
    stalled: Mapped[bool] = mapped_column(Boolean, nullable=False)
    channel: Mapped[str] = mapped_column(String, default="")
    finished_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=_utcnow)

    drain: Mapped[Drain] = relationship(back_populates="cycles")


class DrainHeldSet(Base):
    """The ready tickets a drain last said it held back, and why (GRPH-2935, P144).

    One row per (project, drain key): the drain's name for a multi-scope drain, else the
    PRD id its notice names. Each drain notice replaces the row whole. `held` NULL means
    the last notice carried no held field (an older gbfleet): "not reported", which is not
    the same as `[]`, a drain that said it held nothing. Each entry is
    `{item, kind, detail}`.
    """

    __tablename__ = "drain_held_sets"
    __table_args__ = (UniqueConstraint("project_id", "drain_key", name="uq_drain_held_key"),)

    id: Mapped[str] = mapped_column(String, primary_key=True)
    project_id: Mapped[str] = mapped_column(ForeignKey("projects.id", ondelete="CASCADE"),
                                            index=True)
    drain_key: Mapped[str] = mapped_column(String)
    prd_id: Mapped[str | None] = mapped_column(String, nullable=True)
    drain: Mapped[str] = mapped_column(String, default="")
    held: Mapped[list | None] = mapped_column(JSON, nullable=True)
    posted_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=_utcnow)
