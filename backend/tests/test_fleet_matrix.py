"""GRPH-866 — the catalog GET /api/fleet draws is the committed matrix, not an empty list."""
from app.services import fleet_matrix


def test_unregistered_harnesses_are_catalogued_but_not_mixable(monkeypatch):
    rows = (*fleet_matrix.ROWS, {**fleet_matrix.ROWS[0], "harness": "nobody", "status": "unregistered"})
    monkeypatch.setattr(fleet_matrix, "ROWS", rows)
    names = {row["harness"] for row in fleet_matrix.payload()["rows"]}
    assert "nobody" in names
    assert "nobody" not in fleet_matrix.harnesses()
    assert "gbagent" in fleet_matrix.harnesses()


def test_codex_is_mixable_once_its_adapter_is_registered():
    """GRPH-2324 registered the codex adapter; its row stopped saying `unregistered`."""
    assert "codex" in fleet_matrix.harnesses()


def test_duplicate_toml_rows_are_one_cell():
    keys = [(r["harness"], r["model"], r["tier"]) for r in fleet_matrix.payload()["rows"]]
    assert len(keys) == len(set(keys))


def test_the_catalog_names_every_row_the_committed_matrix_names():
    """GRPH-2294. The supervisor spawns from fleet/src/gbfleet/matrix.toml; the box draws
    `ROWS`. A hand copy drifted and hid every agy and dsh row, so nothing could read unavailable.

    Sabotage: delete the agy rows from `ROWS` and the sets differ.
    """
    import tomllib
    from pathlib import Path

    toml = Path(__file__).resolve().parents[2] / "fleet" / "src" / "gbfleet" / "matrix.toml"
    committed = tomllib.loads(toml.read_text())["rows"]
    want = {(r["harness"], r.get("model") or "", r["tier"]) for r in committed}
    have = {(r["harness"], r.get("model") or "", r["tier"]) for r in fleet_matrix.ROWS}
    assert have == want, {"missing": sorted(want - have), "extra": sorted(have - want)}
    # The facts the page draws for each row match the toml too, not only its key.
    facts = ("vendor", "lane", "status", "cost_class", "local")
    by_key = {(r["harness"], r.get("model") or "", r["tier"]): r for r in committed}
    for row in fleet_matrix.ROWS:
        src = by_key[(row["harness"], row.get("model") or "", row["tier"])]
        assert {f: row[f] for f in facts} == {f: src[f] for f in facts}, row
