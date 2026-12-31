"""A project's area list and a task's area (GRPH-3486).

Adds `project_areas`, `items.area` (null) and `items.area_chosen` (false), and gives the
Graphban project its starting list. Reversible.

Revision ID: 0357
Revises: 0356
"""
import uuid
from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

revision: str = "0357"
down_revision: Union[str, None] = "0356"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

_STARTER = [
    # The fleet files under backend/ get "server": listing them here too would tie with it.
    ("fleet", "code", ["fleet/"]),
    ("server", "code", ["backend/"]),
    ("web", "code", ["web/"]),
    ("CLI", "code", ["cli/"]),
    ("release and CI", "code", [".github/", "scripts/", "start.sh"]),
    ("docs", "code", ["docs/", "README.md", "AGENTS.md"]),
    ("auth", "subject", ["backend/app/security/", "backend/app/*auth*.py",
                         "backend/tests/*auth*.py"]),
    ("memory", "subject", ["backend/app/*memory*.py", "backend/tests/*memory*.py"]),
    ("review", "subject", ["backend/app/*review*.py", "backend/tests/*review*.py"]),
]


def upgrade() -> None:
    table = op.create_table(
        "project_areas",
        sa.Column("id", sa.String(), primary_key=True),
        sa.Column("project_id", sa.String(), sa.ForeignKey("projects.id", ondelete="CASCADE"),
                  nullable=False),
        sa.Column("name", sa.String(), nullable=False),
        sa.Column("kind", sa.String(), nullable=False),
        sa.Column("paths", sa.JSON(), nullable=False),
        sa.Column("position", sa.Integer(), nullable=False),
        sa.UniqueConstraint("project_id", "name", name="uq_project_areas_name"),
    )
    op.create_index("ix_project_areas_project_id", "project_areas", ["project_id"])
    with op.batch_alter_table("items") as batch:
        batch.add_column(sa.Column("area", sa.String(), nullable=True))
        batch.add_column(sa.Column(
            "area_chosen", sa.Boolean(), nullable=False, server_default=sa.false()))
    conn = op.get_bind()
    pid = conn.execute(sa.text(
        "SELECT id FROM projects WHERE lower(name) = 'graphban' OR id = 'agentledger' "
        "ORDER BY id LIMIT 1")).scalar()
    if pid:
        op.bulk_insert(table, [
            {"id": uuid.uuid4().hex, "project_id": pid, "name": n, "kind": k,
             "paths": p, "position": i}
            for i, (n, k, p) in enumerate(_STARTER)])


def downgrade() -> None:
    with op.batch_alter_table("items") as batch:
        batch.drop_column("area_chosen")
        batch.drop_column("area")
    op.drop_index("ix_project_areas_project_id", table_name="project_areas")
    op.drop_table("project_areas")
