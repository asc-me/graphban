"""Graphban's own project keeps its repo-path rule values as project rows (GRPH-2086).

`build.generated_files` and `build.engine_evidence` used to resolve, on every project, to
params naming this repository's own paths (`AGENTS.md`, `alembic/versions/`, ...). Their
platform default is now blank, so the values move to where they belong: rows on Graphban's own
project (`agentledger`), written only where that project has not set params itself. `on` is
left NULL, so whether each rule is on still resolves exactly as before.

Revision ID: 0244
Revises: 0243
"""
from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

revision: str = "0244"
down_revision: Union[str, None] = "0243"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

PROJECT = "agentledger"
VALUES = {
    "build.generated_files": {"paths": [
        ".agents/skills/", ".claude/agents/", ".claude/skills/", ".codex/agents/",
        ".cursor/agents/", ".cursor/plugins/graphban/", ".cursor/rules/graphban.mdc",
        "AGENTS.md", "backend/tests/shard_weights.json",
    ]},
    "build.engine_evidence": {"path": "alembic/versions/", "engine": "postgres"},
}

projects = sa.table("projects", sa.column("id", sa.String))
toggles = sa.table(
    "rule_toggles",
    sa.column("id", sa.Integer), sa.column("rule_id", sa.String),
    sa.column("org_id", sa.String), sa.column("project_id", sa.String),
    sa.column("on", sa.Boolean), sa.column("params", sa.JSON),
    sa.column("locked", sa.Boolean), sa.column("updated_at", sa.DateTime(timezone=True)),
)


def upgrade() -> None:
    bind = op.get_bind()
    if bind.execute(sa.select(projects.c.id).where(projects.c.id == PROJECT)).first() is None:
        return
    for rule_id, params in VALUES.items():
        row = bind.execute(sa.select(toggles.c.id, toggles.c.params).where(
            toggles.c.rule_id == rule_id, toggles.c.project_id == PROJECT)).first()
        if row is None:
            bind.execute(toggles.insert().values(
                rule_id=rule_id, project_id=PROJECT, org_id=None, on=None, params=params,
                locked=False, updated_at=sa.func.now()))
        elif row.params is None:
            bind.execute(toggles.update().where(toggles.c.id == row.id).values(params=params))


def downgrade() -> None:
    bind = op.get_bind()
    for rule_id, params in VALUES.items():
        for row in bind.execute(sa.select(toggles.c.id, toggles.c.on, toggles.c.params).where(
                toggles.c.rule_id == rule_id, toggles.c.project_id == PROJECT)).all():
            if row.params != params:
                continue  # changed since: a person's value now, not this migration's
            if row.on is None:
                bind.execute(toggles.delete().where(toggles.c.id == row.id))
            else:
                bind.execute(toggles.update().where(toggles.c.id == row.id).values(params=None))
