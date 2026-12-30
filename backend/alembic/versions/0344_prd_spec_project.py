"""prd_specs.spec_project: the home project of a cross-project spec citation pin (GRPH-3264, P156).

A PRD can rely on a spec in a project reached by a live link, cited
`@spec:<project>/auth-flow@1.0`. The approval pins that reliance like a local one, and
`spec_project` names the project that owns the spec so `specs_for_prd` reads its live
version and behind flag from the home project. Empty on every existing row and on every
local pin and lock row: the spec lives in the PRD's own project (`project_id`).

Revision ID: 0344
Revises: 0343
"""
from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

revision: str = "0344"
down_revision: Union[str, None] = "0343"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.add_column("prd_specs", sa.Column(
        "spec_project", sa.String(), nullable=False, server_default=""))


def downgrade() -> None:
    op.drop_column("prd_specs", "spec_project")
