"""GRPH-1968: the every-tool ratchet judged over the SQLite shards merged.

The SQLite job stayed unsharded so this ratchet (GRPH-495) saw every call, and whole it
outgrew its 15-minute bound under the runners' normal load. Now each shard ships its calls
and the manifest it ran against, and `schema_probe.py merge` judges the union as one full
run. These pin the merge to the same verdict one process would reach, and to failing closed.

Sabotage: make `merge` skip the shard-count check, or judge with `full_run=False`, and the
missing-shard / never-exercised tests here fail.
"""
from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

from tests import schema_probe

MANIFEST = {"heartbeat": ["agent_id", "item"], "claim_next": ["claimed", "item"]}


def _shard(root: Path, k: int, calls: dict, manifest=MANIFEST) -> Path:
    d = root / f"schema-probe-sqlite-{k}"
    d.mkdir(parents=True)
    # Same pid on two runners is possible: the subdirectory is what keeps them apart.
    (d / "4242.json").write_text(json.dumps(calls))
    if manifest is not None:
        (d / schema_probe.DECLARED_FILE).write_text(json.dumps(manifest))
    return d


def test_the_union_over_shards_conforms(tmp_path):
    _shard(tmp_path, 1, {"heartbeat": ["agent_id"]})
    _shard(tmp_path, 2, {"heartbeat": ["item"], "claim_next": ["claimed"]})
    _shard(tmp_path, 3, {"claim_next": ["item"]})
    assert schema_probe.merge(tmp_path, 3) == []


def test_a_key_no_shard_emitted_fails(tmp_path):
    _shard(tmp_path, 1, {"heartbeat": ["agent_id"]})
    _shard(tmp_path, 2, {"claim_next": ["claimed", "item"]})
    _shard(tmp_path, 3, {})
    out = "\n".join(schema_probe.merge(tmp_path, 3))
    assert "heartbeat: declares item" in out


def test_a_tool_no_shard_exercised_fails(tmp_path):
    _shard(tmp_path, 1, {"heartbeat": ["agent_id", "item"]})
    _shard(tmp_path, 2, {})
    _shard(tmp_path, 3, {})
    assert "claim_next: never exercised" in "\n".join(schema_probe.merge(tmp_path, 3))


def test_a_missing_shard_fails_closed(tmp_path):
    _shard(tmp_path, 1, {"heartbeat": ["agent_id", "item"], "claim_next": ["claimed", "item"]})
    _shard(tmp_path, 2, {})
    out = schema_probe.merge(tmp_path, 3)
    assert out and "expected 3 shard directories" in out[0]


def test_a_shard_without_its_manifest_fails_closed(tmp_path):
    _shard(tmp_path, 1, {"heartbeat": ["agent_id", "item"]})
    _shard(tmp_path, 2, {"claim_next": ["claimed", "item"]})
    _shard(tmp_path, 3, {}, manifest=None)
    out = schema_probe.merge(tmp_path, 3)
    assert out and "no readable manifest" in out[0]


def test_shards_on_different_manifests_fail_closed(tmp_path):
    _shard(tmp_path, 1, {"heartbeat": ["agent_id", "item"]})
    _shard(tmp_path, 2, {"claim_next": ["claimed", "item"]})
    _shard(tmp_path, 3, {}, manifest={"heartbeat": ["agent_id"]})
    assert "different manifests" in schema_probe.merge(tmp_path, 3)[0]


def test_nothing_recorded_on_the_merged_run_fails(tmp_path):
    for k in (1, 2, 3):
        _shard(tmp_path, k, {})
    assert "recorded nothing at all on a FULL run" in schema_probe.merge(tmp_path, 3)[0]


def test_the_cli_is_what_ci_runs_and_needs_no_app(tmp_path):
    """CI runs it with plain `python3 tests/schema_probe.py merge`, no venv: `-I` keeps the
    backend off sys.path, so an `import app` anywhere on this path would fail here."""
    _shard(tmp_path, 1, {"heartbeat": ["agent_id", "item"]})
    _shard(tmp_path, 2, {"claim_next": ["claimed", "item"]})
    _shard(tmp_path, 3, {})
    script = Path(schema_probe.__file__)
    ok = subprocess.run([sys.executable, "-I", str(script), "merge", str(tmp_path),
                         "--shards", "3"], capture_output=True, text=True)
    assert ok.returncode == 0, ok.stdout + ok.stderr
    (tmp_path / "schema-probe-sqlite-3" / "4242.json").unlink()
    _shard(tmp_path, 4, {})
    bad = subprocess.run([sys.executable, "-I", str(script), "merge", str(tmp_path),
                          "--shards", "3"], capture_output=True, text=True)
    assert bad.returncode == 1


def test_a_shard_writes_the_manifest_it_ran_against(tmp_path, monkeypatch):
    monkeypatch.setenv(schema_probe.ENV_DIR, str(tmp_path))
    schema_probe.dump_declared()
    written = json.loads((tmp_path / schema_probe.DECLARED_FILE).read_text())
    assert written == {k: sorted(v) for k, v in schema_probe._declared().items()}
    assert "heartbeat" in written
    # Not picked up as observations by a shard's own per-process report.
    assert not list(tmp_path.glob("*.json"))


def test_the_workflow_merges_every_sqlite_shard():
    """The shard count the matrix runs is the count the merge demands, every shard uploads
    its probe directory, and the merge job gates CI. Sabotage: drop a shard from the matrix,
    or the upload step, or the ratchet job from `ci.needs`."""
    import yaml

    wf = yaml.safe_load((Path(__file__).resolve().parents[2] / ".github/workflows/ci.yml")
                        .read_text(encoding="utf-8"))
    jobs = wf["jobs"]
    sqlite, ratchet = jobs["backend-sqlite"], jobs["backend-sqlite-ratchet"]
    shards = sqlite["strategy"]["matrix"]["shard"]
    assert sqlite["env"]["GRAPHBAN_TEST_SHARD"] == "${{ matrix.shard }}/" + str(len(shards))
    pytest_step = next(s for s in sqlite["steps"] if "pytest" in (s.get("run") or ""))
    probe_dir = pytest_step["env"][schema_probe.ENV_DIR]
    upload = next(s for s in sqlite["steps"] if "upload-artifact" in (s.get("uses") or ""))
    assert upload["with"]["path"] == probe_dir
    assert upload["with"]["name"].startswith("schema-probe-sqlite-")
    assert "backend-sqlite" in ratchet["needs"]
    download = next(s for s in ratchet["steps"] if "download-artifact" in (s.get("uses") or ""))
    assert download["with"]["pattern"] == "schema-probe-sqlite-*"
    # No merge-multiple: one subdirectory per shard is what `merge` counts.
    assert not download["with"].get("merge-multiple")
    merge = next(s for s in ratchet["steps"] if "schema_probe.py merge" in (s.get("run") or ""))
    assert f"--shards {len(shards)}" in merge["run"]
    assert "backend-sqlite-ratchet" in jobs["ci"]["needs"]
