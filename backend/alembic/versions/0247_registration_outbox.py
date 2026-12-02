"""Registration outbox (box side) and intake (Ascme Labs side) (GRPH-2108, GRPH-P109).

- `registration_outbox`: events this box owes the registration intake, written with the
  account and sent in the background. Data effect: none on existing rows; existing accounts
  get no row here until they accept the license at their next sign-in.
- `registration_intake`: events accepted by `POST /api/public/registrations`, unique on the
  contract's idempotency key (deployment_id, email, event, date).
- `sync_link.instance_id`: the box's stable registration identity, minted on first use.

Revision ID: 0247
Revises: 0246
"""
from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

revision: str = "0247"
down_revision: Union[str, None] = "0246"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.add_column("sync_link", sa.Column("instance_id", sa.String(), nullable=False,
                                         server_default=""))
    op.create_table(
        "registration_outbox",
        sa.Column("id", sa.Integer(), primary_key=True, autoincrement=True),
        sa.Column("user_id", sa.String(), sa.ForeignKey("users.id", ondelete="SET NULL"),
                  nullable=True),
        sa.Column("event", sa.String(), nullable=False),
        sa.Column("name", sa.String(), nullable=False),
        sa.Column("email", sa.String(), nullable=False),
        sa.Column("date", sa.String(length=10), nullable=False),
        sa.Column("deployment_id", sa.String(), nullable=False),
        sa.Column("license_version", sa.String(), nullable=False),
        sa.Column("product_updates", sa.Boolean(), nullable=False, server_default=sa.false()),
        sa.Column("status", sa.String(), nullable=False),
        sa.Column("attempts", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("last_error", sa.Text(), nullable=False, server_default=""),
        sa.Column("next_attempt_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("sent_at", sa.DateTime(timezone=True), nullable=True),
    )
    op.create_index("ix_registration_outbox_user_id", "registration_outbox", ["user_id"])
    op.create_index("ix_registration_outbox_status", "registration_outbox", ["status"])
    op.create_table(
        "registration_intake",
        sa.Column("id", sa.Integer(), primary_key=True, autoincrement=True),
        sa.Column("event", sa.String(), nullable=False),
        sa.Column("deployment_id", sa.String(), nullable=False),
        sa.Column("email", sa.String(), nullable=False),
        sa.Column("name", sa.String(), nullable=False),
        sa.Column("date", sa.String(length=10), nullable=False),
        sa.Column("license_version", sa.String(), nullable=False),
        sa.Column("received_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("forwarded_at", sa.DateTime(timezone=True), nullable=True),
        sa.UniqueConstraint("deployment_id", "email", "event", "date",
                            name="uq_registration_intake_event"),
    )
    op.create_index("ix_registration_intake_deployment_id", "registration_intake",
                    ["deployment_id"])


def downgrade() -> None:
    op.drop_index("ix_registration_intake_deployment_id", table_name="registration_intake")
    op.drop_table("registration_intake")
    op.drop_index("ix_registration_outbox_status", table_name="registration_outbox")
    op.drop_index("ix_registration_outbox_user_id", table_name="registration_outbox")
    op.drop_table("registration_outbox")
    op.drop_column("sync_link", "instance_id")
