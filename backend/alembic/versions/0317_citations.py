"""Stored citations: one row per citation per saved body (GRPH-3007, P142).

Two tables. `citations` holds the source (kind, id, content hash), the token as written, the
parsed target and the status and reason from the last check. `citation_index_state` holds
one row saying whether the table is built.

The backfill fills `citations` from the bodies already stored: every PRD body, every item
description, and the newest version of every preamble, reference document and contract. It
reads with core SQL (the ORM models are the head schema) and uses only the pure token reader
(`citations.citation_rows`), so it runs no lookup: its rows are `unchecked` until the next
save or rebuild checks them. A failed backfill leaves the table empty and the state
`not_built`, and the upgrade still succeeds, so the box still starts (P142 grill,
2026-12-23).

Idempotent: `backfill` replaces each source's rows.

Revision ID: 0317
Revises: 0316
"""
import logging
from datetime import datetime, timezone
from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

revision: str = "0317"
down_revision: Union[str, None] = "0316"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

log = logging.getLogger("alembic.runtime.migration")

_DOC_KINDS = ("preamble", "reference", "contract")


def _hash(text: str) -> str:
    from app.hashing import content_hash

    return content_hash(text or "")


def _sources(bind):
    """`(project_id, source_kind, source_id, body)` for every stored body."""
    for r in bind.execute(sa.text("SELECT id, project_id, body FROM prds")).all():
        yield r.project_id, "prd", r.id, r.body or ""
    for r in bind.execute(sa.text(
            "SELECT id, project_id, description FROM items "
            "WHERE description IS NOT NULL AND description <> ''")).all():
        yield r.project_id, "item", r.id, r.description
    latest: dict[tuple, object] = {}
    for r in bind.execute(sa.text(
            "SELECT id, project_id, kind, set_id, screen, version FROM documents "
            "WHERE kind IN ('preamble', 'reference', 'contract') ORDER BY version")).all():
        latest[(r.project_id, r.kind, r.set_id, r.screen)] = r
    for d in latest.values():
        chunks = bind.execute(sa.text(
            "SELECT heading, text, governing FROM document_chunks "
            "WHERE document_id = :id ORDER BY ordinal"), {"id": d.id}).all()
        # The same reassembly as `documents.body_text`.
        parts = [f"## {c.heading}\n{c.text}" if c.heading else (c.text or "")
                 for c in chunks if c.governing or d.kind == "reference"]
        yield d.project_id, d.kind, d.id, "\n\n".join(parts)


def backfill(bind) -> int:
    """Replace every stored body's citation rows. Returns the rows written."""
    from app.services.citations import citation_rows

    now = datetime.now(timezone.utc)
    written = 0
    for project_id, kind, source_id, body in list(_sources(bind)):
        bind.execute(sa.text(
            "DELETE FROM citations WHERE project_id = :p AND source_kind = :k "
            "AND source_id = :s"), {"p": project_id, "k": kind, "s": source_id})
        rows = citation_rows(body)
        if not rows:
            continue
        digest = _hash(body)
        bind.execute(sa.text(
            "INSERT INTO citations (project_id, source_kind, source_id, source_hash, token, "
            "target_kind, target_ref, target_section, status, reason, created_at) VALUES "
            "(:p, :k, :s, :h, :token, :target_kind, :target_ref, :target_section, "
            "'unchecked', '', :now)"),
            [{"p": project_id, "k": kind, "s": source_id, "h": digest, "now": now, **r}
             for r in rows])
        written += len(rows)
    return written


def set_state(bind, state: str, reason: str = "") -> None:
    bind.execute(sa.text("DELETE FROM citation_index_state WHERE id = 'box'"))
    bind.execute(sa.text(
        "INSERT INTO citation_index_state (id, state, reason, updated_at) "
        "VALUES ('box', :s, :r, :now)"),
        {"s": state, "r": reason, "now": datetime.now(timezone.utc)})


def upgrade() -> None:
    op.create_table(
        "citations",
        sa.Column("id", sa.Integer(), primary_key=True, autoincrement=True),
        sa.Column("project_id", sa.String(), sa.ForeignKey("projects.id"), nullable=False),
        sa.Column("source_kind", sa.String(), nullable=False),
        sa.Column("source_id", sa.String(), nullable=False),
        sa.Column("source_hash", sa.String(), server_default="", nullable=False),
        sa.Column("token", sa.Text(), nullable=False),
        sa.Column("target_kind", sa.String(), server_default="", nullable=False),
        sa.Column("target_ref", sa.String(), server_default="", nullable=False),
        sa.Column("target_section", sa.Text(), server_default="", nullable=False),
        sa.Column("status", sa.String(), server_default="unchecked", nullable=False),
        sa.Column("reason", sa.String(), server_default="", nullable=False),
        sa.Column("checked_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
    )
    op.create_index("ix_citations_source", "citations",
                    ["project_id", "source_kind", "source_id"])
    op.create_index("ix_citations_target", "citations", ["target_kind", "target_ref"])
    op.create_table(
        "citation_index_state",
        sa.Column("id", sa.String(), primary_key=True),
        sa.Column("state", sa.String(), server_default="not_built", nullable=False),
        sa.Column("reason", sa.String(), server_default="", nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
    )
    bind = op.get_bind()
    set_state(bind, "not_built", "migration 0317 backfill")
    try:
        with bind.begin_nested():
            written = backfill(bind)
            set_state(bind, "built")
        log.info("0317: %d citation row(s) written from stored bodies", written)
    except Exception:  # noqa: BLE001 — a derived table never stops the box starting
        log.exception("0317: citation backfill failed; the table is not built")


def downgrade() -> None:
    op.drop_table("citation_index_state")
    op.drop_index("ix_citations_target", table_name="citations")
    op.drop_index("ix_citations_source", table_name="citations")
    op.drop_table("citations")
