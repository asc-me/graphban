"""GRPH-3633: schema teardown must not drop every table in one transaction."""
from types import SimpleNamespace

from sqlalchemy import Column, Integer, MetaData, Table, create_engine

from tests.conftest import _DROP_BATCH, _drop_tables_in_batches


def test_drop_is_split_into_small_transactions():
    md = MetaData()
    for i in range(25):
        Table(f"t{i}", md, Column("id", Integer, primary_key=True))
    eng = create_engine("sqlite://")
    md.create_all(eng)
    begins = []
    real = eng.begin
    eng.begin = lambda: (begins.append(1), real())[1]
    n = _drop_tables_in_batches(eng, md.sorted_tables)
    assert n == len(begins) == -(-25 // _DROP_BATCH) and n > 1
    from sqlalchemy import inspect
    assert inspect(eng).get_table_names() == []


def test_batch_size_stays_small():
    assert _DROP_BATCH <= 20


def test_postgres_path_never_calls_drop_all():
    import inspect

    from tests.conftest import _drop_schema

    pg_branch = inspect.getsource(_drop_schema).split("return\n    Base.metadata.drop_all")[0]
    assert "drop_all" not in pg_branch
    assert "_drop_tables_in_batches" in pg_branch
