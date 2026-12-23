"""Sessions: one row per sign-in, and the key→session link (GRPH-2719, PRD-137).

`gban login` (password or --pair) and browser sign-ins write a session row; the refresh
token carries its id, so a revoked session's refresh is refused and `gban logout` /
Settings' Sign out revoke exactly one session. `token_version` stays the sign-out-
everywhere lever: bumping it revokes every row here. `api_keys.session_id` is the link
the session idle window reads (activity by any live key it owns) and Settings counts
live keys per session; NULL = no session owns the key, which is every key that existed
before this ships — they keep working untouched.

Revision ID: 0299
Revises: 0298
"""
from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

revision: str = "0299"
down_revision: Union[str, None] = "0298"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.create_table(
        "sessions",
        sa.Column("id", sa.String(), primary_key=True),
        sa.Column("user_id", sa.String(), sa.ForeignKey("users.id"), nullable=False),
        sa.Column("kind", sa.String(), nullable=False),
        sa.Column("machine_id", sa.String(), nullable=True),
        sa.Column("label", sa.String(), nullable=False, server_default=""),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("last_active_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("revoked_at", sa.DateTime(timezone=True), nullable=True),
    )
    op.create_index("ix_sessions_user_id", "sessions", ["user_id"])
    op.add_column("api_keys", sa.Column("session_id", sa.String(),
                                        sa.ForeignKey("sessions.id"), nullable=True))
    op.create_index("ix_api_keys_session_id", "api_keys", ["session_id"])


def downgrade() -> None:
    op.drop_index("ix_api_keys_session_id", table_name="api_keys")
    op.drop_column("api_keys", "session_id")
    op.drop_index("ix_sessions_user_id", table_name="sessions")
    op.drop_table("sessions")
