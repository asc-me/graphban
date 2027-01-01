"""The models as they were before the split, and a check that no move changes them (GRPH-3603).

`tests/fixtures/models_snapshot.json` records what `app.models` exports and, per table, its
columns in order, indexes and constraints. Everything recorded must still be there, unchanged
and in the same order; something ADDED since is fine, so an unrelated ticket can still add a
column or a model. A ticket outside the split that removes or changes a recorded model on
purpose regenerates the record (`python tests/test_models_split.py --write`). A move never does.
"""
from __future__ import annotations

import copy
import inspect
import json
import pathlib
import sys

import pytest
from sqlalchemy import CheckConstraint, ForeignKeyConstraint, PrimaryKeyConstraint, UniqueConstraint

SNAPSHOT = pathlib.Path(__file__).resolve().parent / "fixtures" / "models_snapshot.json"


def _exports() -> dict:
    import app.models as m

    out = {}
    for name, obj in vars(m).items():
        if name.startswith("_"):
            continue
        if not (inspect.isclass(obj) or inspect.isfunction(obj)):
            continue
        if not getattr(obj, "__module__", "").startswith("app.models"):
            continue
        out[name] = "class" if inspect.isclass(obj) else "function"
    return dict(sorted(out.items()))


def _type(t) -> str:
    """The type's class and its settings, not `str(t)`: SQLAlchemy 2.0 spells Float "FLOAT" and
    2.1 spells it "DOUBLE", so the rendered text differs between the locked version and others.

    `Mapped[float]` is the class `Double` on SQLAlchemy 2.1 and `Float` on the locked 2.0.51.
    Recording the class name therefore has the same split as recording the text. No model uses
    `Double` explicitly, so both classes are recorded as `Float`.
    """
    name = type(t).__name__
    if name in ("Float", "Double"):
        name = "Float"
    extra = {k: getattr(t, k) for k in ("length", "precision", "scale", "timezone")
             if getattr(t, k, None) not in (None, False)}
    return name + (json.dumps(extra, sort_keys=True) if extra else "")


def _column(col) -> dict:
    return {
        "name": col.name,
        "type": _type(col.type),
        "nullable": bool(col.nullable),
        "primary_key": bool(col.primary_key),
        "server_default": (str(col.server_default.arg) if col.server_default is not None else None),
        "foreign_keys": sorted(f"{fk.target_fullname}|{fk.ondelete}" for fk in col.foreign_keys),
    }


def _constraint(c) -> dict:
    cols = [col.name for col in c.columns]
    if isinstance(c, PrimaryKeyConstraint):
        return {"kind": "primary_key", "name": c.name, "columns": cols}
    if isinstance(c, UniqueConstraint):
        return {"kind": "unique", "name": c.name, "columns": sorted(cols)}
    if isinstance(c, ForeignKeyConstraint):
        return {"kind": "foreign_key", "name": c.name, "columns": cols,
                "target": [e.target_fullname for e in c.elements], "ondelete": c.ondelete}
    if isinstance(c, CheckConstraint):
        return {"kind": "check", "name": c.name, "sqltext": str(c.sqltext)}
    return {"kind": type(c).__name__, "name": c.name, "columns": cols}


def _key(d: dict) -> str:
    return json.dumps(d, sort_keys=True)


def _tables() -> dict:
    import app.models  # noqa: F401  (registers every table)
    from app.db import Base

    out = {}
    for name, t in sorted(Base.metadata.tables.items()):
        out[name] = {
            "columns": [_column(c) for c in t.columns],
            "indexes": sorted(
                ({"name": i.name, "columns": [c.name for c in i.columns], "unique": bool(i.unique)}
                 for i in t.indexes), key=_key),
            "constraints": sorted((_constraint(c) for c in t.constraints), key=_key),
        }
    return out


def build() -> dict:
    return {"exports": _exports(), "tables": _tables()}


def _in_order(recorded: list, current: list) -> bool:
    """Every recorded entry is in `current`, in the same relative order. Extras are allowed."""
    it = iter(current)
    return all(any(r == c for c in it) for r in recorded)


def differences(recorded: dict, current: dict) -> list[str]:
    """What the record has that `current` lacks, changed or reordered. Additions are not listed."""
    out = []
    for name, kind in recorded["exports"].items():
        if current["exports"].get(name) != kind:
            out.append(f"export {name} ({kind}) is missing or changed")
    for tname, rec in recorded["tables"].items():
        cur = current["tables"].get(tname)
        if cur is None:
            out.append(f"table {tname} is missing")
            continue
        if not _in_order(rec["columns"], cur["columns"]):
            names = [c["name"] for c in rec["columns"]]
            out.append(f"table {tname}: columns {names} are missing, changed or reordered")
        for field in ("indexes", "constraints"):
            have = {_key(x) for x in cur[field]}
            for x in rec[field]:
                if _key(x) not in have:
                    out.append(f"table {tname}: {field[:-1]} {x} is missing or changed")
    return out


def _recorded() -> dict:
    return json.loads(SNAPSHOT.read_text(encoding="utf-8"))


def test_models_match_the_record():
    assert differences(_recorded(), build()) == []


def test_the_record_is_not_empty():
    rec = _recorded()
    assert "Item" in rec["exports"] and "items" in rec["tables"]
    assert len(rec["tables"]) > 100


def test_removed_changed_or_reordered_column_fails_and_added_passes():
    rec = _recorded()
    table = next(t for t, v in rec["tables"].items() if len(v["columns"]) >= 3)

    cur = copy.deepcopy(rec)
    del cur["tables"][table]["columns"][1]
    assert differences(rec, cur)

    cur = copy.deepcopy(rec)
    cur["tables"][table]["columns"][1]["type"] = "BLOB"
    assert differences(rec, cur)

    cur = copy.deepcopy(rec)
    cols = cur["tables"][table]["columns"]
    cols[0], cols[1] = cols[1], cols[0]
    assert differences(rec, cur)

    cur = copy.deepcopy(rec)
    extra = copy.deepcopy(cur["tables"][table]["columns"][1])
    extra["name"] = "added_since"
    cur["tables"][table]["columns"].insert(2, extra)
    cur["tables"]["a_new_table"] = {"columns": [], "indexes": [], "constraints": []}
    cur["exports"]["ANewModel"] = "class"
    assert differences(rec, cur) == []


def test_float_and_double_are_recorded_as_float():
    from sqlalchemy import Double, Float

    assert _type(Float()) == "Float"
    assert _type(Double()) == "Float"


def test_removed_index_constraint_table_or_export_fails():
    rec = _recorded()
    t_idx = next(t for t, v in rec["tables"].items() if v["indexes"])
    cur = copy.deepcopy(rec)
    cur["tables"][t_idx]["indexes"].pop()
    assert differences(rec, cur)
    t_con = next(t for t, v in rec["tables"].items() if v["constraints"])
    cur = copy.deepcopy(rec)
    cur["tables"][t_con]["constraints"].pop()
    assert differences(rec, cur)
    cur = copy.deepcopy(rec)
    del cur["tables"][t_con]
    assert differences(rec, cur)
    cur = copy.deepcopy(rec)
    cur["exports"].pop("Item")
    assert differences(rec, cur)


def _flat(ops):
    for o in ops:
        if isinstance(o, list):
            yield from _flat(o)
        else:
            yield o


def _sig(op) -> str:
    """A stable one-line name for one operation Alembic would write, for the drift record."""
    kind = op[0]
    obj = op[1] if len(op) > 1 else None
    if kind in ("add_table", "remove_table"):
        return f"{kind} {obj.name}"
    if kind in ("add_column", "remove_column"):
        return f"{kind} {op[2]}.{op[3].name}"
    if kind in ("add_index", "remove_index"):
        return f"{kind} {obj.table.name if obj.table is not None else ''}.{obj.name}"
    if kind in ("add_constraint", "remove_constraint", "add_fk", "remove_fk"):
        cols = sorted(c.name for c in obj.columns) if hasattr(obj, "columns") else []
        return f"{kind} {getattr(obj.table, 'name', '')}.{obj.name}{cols}"
    if kind.startswith("modify_"):
        return f"{kind} {op[2]}.{op[3]} -> {op[-1]!s}"
    return f"{kind} " + " ".join(str(x) for x in op[1:4] if isinstance(x, (str, int)))


def _drift() -> list[str]:
    """Operations Alembic would write against a Postgres database at head, as signatures."""
    from alembic.autogenerate import compare_metadata
    from alembic.migration import MigrationContext

    from app.db import Base, engine

    import app.models  # noqa: F401

    with engine.connect() as conn:
        ctx = MigrationContext.configure(conn, opts={"compare_type": False})
        return sorted({_sig(o) for o in _flat(compare_metadata(ctx, Base.metadata))})


def unrecorded_drift(recorded: list[str], current: list[str]) -> list[str]:
    """Operations in `current` that the record does not name. A recorded difference that is
    gone is not listed: the comparison fails only on something new, and names it."""
    return sorted(set(current) - set(recorded))


def test_a_fresh_postgres_database_at_head_has_no_new_autogenerate_operations():
    """Anything added during a move shows up as an operation Alembic would write.

    On `main` the migrations and the models already differ by a fixed set of operations (old
    index names, nullability), so "none at all" cannot hold. The record keeps that set; the test
    fails on any operation outside it.
    """
    from app.db import engine

    if engine.url.get_backend_name() != "postgresql":
        pytest.skip("autogenerate is compared against Postgres at head")
    new = unrecorded_drift(_recorded()["alembic_drift"], _drift())
    assert new == []


def test_unrecorded_alembic_difference_fails_and_a_gone_recorded_one_passes():
    recorded = ["add_index items.ix_old", "remove_column items.legacy"]
    extra = "add_column items.moved_during_split"
    new = unrecorded_drift(recorded, recorded + [extra])
    assert new == [extra]
    assert unrecorded_drift(recorded, ["add_index items.ix_old"]) == []


def _listeners(fn) -> int:
    """How many registered wrappers hold `fn`: one registration is one run per change."""
    import app.models as m

    targets = (
        m.OrgMembership.__mapper__.dispatch.before_insert,
        m.Item.status.dispatch.set,
        *(c.__mapper__.dispatch.before_insert for c in
          (m.GrillTurn, m.GrillDimension, m.Verdict, m.PrdVersion, m.PrdRequestLink)),
    )
    n = 0
    for listeners in targets:
        for w in listeners:
            cells = [c.cell_contents for c in (w.__closure__ or ())]
            n += sum(1 for c in cells if c is fn)
    return n


def test_each_listener_is_registered_once():
    import app.models as m

    # Five PRD record classes share one fill listener: five registrations, one per class.
    assert _listeners(m._default_membership_handle) == 1
    assert _listeners(m._stamp_done_at) == 1
    assert _listeners(m._fill_prd_project_id) == 5
    for c in (m.GrillTurn, m.GrillDimension, m.Verdict, m.PrdVersion, m.PrdRequestLink):
        n = sum(1 for w in c.__mapper__.dispatch.before_insert
                for cell in (w.__closure__ or ()) if cell.cell_contents is m._fill_prd_project_id)
        assert n == 1, c.__name__


def test_one_status_change_stamps_done_at_once(monkeypatch):
    import app.models as m

    calls = []
    real = m.utcnow
    monkeypatch.setattr(m, "utcnow", lambda: calls.append(1) or real())
    item = m.Item()
    item.status = "done"
    assert len(calls) == 1 and item.done_at is not None


if __name__ == "__main__":
    if sys.argv[1:] == ["--write"]:
        SNAPSHOT.parent.mkdir(parents=True, exist_ok=True)
        rec = build()
        from app.db import engine

        # The drift is read from Postgres; on SQLite keep what is recorded.
        rec["alembic_drift"] = (_drift() if engine.url.get_backend_name() == "postgresql"
                                else _recorded()["alembic_drift"])
        SNAPSHOT.write_text(json.dumps(rec, indent=1, sort_keys=False) + "\n", encoding="utf-8")
        print(f"wrote {SNAPSHOT}")
