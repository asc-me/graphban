"""PRD ids are unique per project, and a linked box can rewrite one (GRPH-2537).

``prds``, ``remote_spec`` and ``spec_publish`` take a composite primary key of
``(project_id, id)``. Grill turns, dimensions, verdicts, versions and request links
follow that key, with ON UPDATE CASCADE so a renumber moves them with the PRD.
``spec_id_provisional`` marks an id minted while the console allocator was unreachable.
``prd_renumbers`` is the append-only map of old id to new id; it is not a foreign key,
because the old id is supposed to remain after the rewrite.
"""
from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

revision: str = "0289"
down_revision: Union[str, None] = "0288"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

_CHILDREN = ("grill_turns", "grill_dimensions", "verdicts", "prd_versions", "prd_request_links")


def _exec(sql: str) -> None:
    op.execute(sa.text(sql))


def _drop_pk(table: str) -> None:
    _exec(f"""
        DO $$
        DECLARE cname text;
        BEGIN
          SELECT con.conname INTO cname
          FROM pg_constraint con
          JOIN pg_class rel ON rel.oid = con.conrelid
          WHERE rel.relname = '{table}' AND con.contype = 'p';
          IF cname IS NOT NULL THEN
            EXECUTE format('ALTER TABLE %I DROP CONSTRAINT %I', '{table}', cname);
          END IF;
        END $$;
    """)


def _drop_fks_to_prds() -> None:
    _exec("""
        DO $$
        DECLARE r record;
        BEGIN
          FOR r IN
            SELECT con.conname AS name, rel.relname AS src
            FROM pg_constraint con
            JOIN pg_class rel ON rel.oid = con.conrelid
            JOIN pg_class frel ON frel.oid = con.confrelid
            WHERE con.contype = 'f' AND frel.relname = 'prds'
          LOOP
            EXECUTE format('ALTER TABLE %I DROP CONSTRAINT %I', r.src, r.name);
          END LOOP;
        END $$;
    """)


def upgrade() -> None:
    for table in _CHILDREN:
        op.add_column(table, sa.Column("project_id", sa.String(), nullable=True))
        _exec(f"""
            UPDATE {table} AS c
            SET project_id = p.project_id
            FROM prds AS p
            WHERE p.id = c.prd_id
        """)
        _exec(f"DELETE FROM {table} WHERE project_id IS NULL")
        op.alter_column(table, "project_id", nullable=False)

    _drop_fks_to_prds()
    for name, table in (
        ("uq_grill_turn_seq", "grill_turns"),
        ("uq_grill_dimension", "grill_dimensions"),
    ):
        op.drop_constraint(name, table, type_="unique")

    _drop_pk("prd_request_links")
    _drop_pk("prds")
    op.create_primary_key("pk_prds", "prds", ["project_id", "id"])

    for table in ("remote_spec", "spec_publish"):
        _exec(f"DELETE FROM {table} WHERE project_id IS NULL")
        op.alter_column(table, "project_id", nullable=False)
        _drop_pk(table)
    op.create_primary_key("pk_remote_spec", "remote_spec", ["project_id", "prd_id"])
    op.create_primary_key("pk_spec_publish", "spec_publish", ["project_id", "prd_id"])

    op.create_primary_key(
        "pk_prd_request_links", "prd_request_links", ["project_id", "prd_id", "request_id"])
    op.create_unique_constraint(
        "uq_grill_turn_seq", "grill_turns", ["project_id", "prd_id", "seq"])
    op.create_unique_constraint(
        "uq_grill_dimension", "grill_dimensions", ["project_id", "prd_id", "dimension"])

    for table, name in (
        ("grill_turns", "fk_grill_turns_prd"),
        ("grill_dimensions", "fk_grill_dimensions_prd"),
        ("verdicts", "fk_verdicts_prd"),
        ("prd_versions", "fk_prd_versions_prd"),
        ("prd_request_links", "fk_prd_request_links_prd"),
    ):
        op.create_foreign_key(
            name, table, "prds",
            ["project_id", "prd_id"], ["project_id", "id"],
            onupdate="CASCADE", ondelete="CASCADE",
        )

    op.add_column("prds", sa.Column(
        "spec_id_provisional", sa.Boolean(), nullable=False, server_default=sa.false()))
    op.create_table(
        "prd_renumbers",
        sa.Column("id", sa.Integer(), primary_key=True, autoincrement=True),
        sa.Column("project_id", sa.String(), nullable=False),
        sa.Column("old_id", sa.String(), nullable=False),
        sa.Column("new_id", sa.String(), nullable=False),
        sa.Column("citations", sa.JSON(), nullable=False, server_default="[]"),
        sa.Column("console_spec", sa.String(), nullable=False, server_default="pending"),
        sa.Column("dismissed_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
    )
    op.create_index("ix_prd_renumbers_project_id", "prd_renumbers", ["project_id"])
    op.create_index("ix_prd_renumbers_new_id", "prd_renumbers", ["new_id"])


def downgrade() -> None:
    bind = op.get_bind()
    dup = bind.execute(sa.text(
        "SELECT id FROM prds GROUP BY id HAVING count(*) > 1 LIMIT 1")).first()
    if dup is not None:
        raise RuntimeError(
            f"cannot restore a box-wide PRD primary key while {dup[0]} is stored "
            "in more than one project")
    for table in ("remote_spec", "spec_publish"):
        dup = bind.execute(sa.text(
            f"SELECT prd_id FROM {table} GROUP BY prd_id HAVING count(*) > 1 LIMIT 1")).first()
        if dup is not None:
            raise RuntimeError(
                f"cannot restore {table}'s primary key while {dup[0]} is stored "
                "in more than one project")

    op.drop_index("ix_prd_renumbers_new_id", table_name="prd_renumbers")
    op.drop_index("ix_prd_renumbers_project_id", table_name="prd_renumbers")
    op.drop_table("prd_renumbers")
    op.drop_column("prds", "spec_id_provisional")

    for name, table in (
        ("fk_grill_turns_prd", "grill_turns"),
        ("fk_grill_dimensions_prd", "grill_dimensions"),
        ("fk_verdicts_prd", "verdicts"),
        ("fk_prd_versions_prd", "prd_versions"),
        ("fk_prd_request_links_prd", "prd_request_links"),
    ):
        op.drop_constraint(name, table, type_="foreignkey")
    op.drop_constraint("uq_grill_turn_seq", "grill_turns", type_="unique")
    op.drop_constraint("uq_grill_dimension", "grill_dimensions", type_="unique")
    op.drop_constraint("pk_prd_request_links", "prd_request_links", type_="primary")
    op.drop_constraint("pk_remote_spec", "remote_spec", type_="primary")
    op.drop_constraint("pk_spec_publish", "spec_publish", type_="primary")
    op.drop_constraint("pk_prds", "prds", type_="primary")

    op.create_primary_key("prds_pkey", "prds", ["id"])
    op.create_primary_key("remote_spec_pkey", "remote_spec", ["prd_id"])
    op.create_primary_key("spec_publish_pkey", "spec_publish", ["prd_id"])
    op.create_primary_key("prd_request_links_pkey", "prd_request_links", ["prd_id", "request_id"])
    op.create_unique_constraint("uq_grill_turn_seq", "grill_turns", ["prd_id", "seq"])
    op.create_unique_constraint("uq_grill_dimension", "grill_dimensions", ["prd_id", "dimension"])
    for table in _CHILDREN:
        op.create_foreign_key(f"{table}_prd_id_fkey", table, "prds", ["prd_id"], ["id"])
        op.drop_column(table, "project_id")
