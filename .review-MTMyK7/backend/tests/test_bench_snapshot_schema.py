"""The published snapshot's JSON Schema (GRPH-P135 "Website pages", GRPH-2653).

graphban-site's build validates the snapshot it is given against docs/bench-snapshot.schema.json
and fails on a missing, corrupt or unknown-version file, so the host keeps serving the last good
build. These tests hold the schema to the example checked in beside it AND to a snapshot the box
actually builds — a field added to `build_snapshot` without the schema fails here, not on the
site."""
import copy
import json
from datetime import datetime, timezone
from pathlib import Path

import jsonschema
import pytest

from app.db import SessionLocal
from app.services import bench_snapshot

DOCS = Path(__file__).resolve().parents[2] / "docs"
SCHEMA_PATH = DOCS / "bench-snapshot.schema.json"
EXAMPLE_PATH = DOCS / "bench-snapshot.example.json"


def _schema() -> dict:
    return json.loads(SCHEMA_PATH.read_text())


def _validator():
    schema = _schema()
    jsonschema.Draft202012Validator.check_schema(schema)
    return jsonschema.Draft202012Validator(schema)


def _errors(doc) -> list[str]:
    return [f"{'/'.join(map(str, e.absolute_path)) or '<root>'}: {e.message}"
            for e in _validator().iter_errors(doc)]


def test_the_schema_is_a_valid_draft_2020_12_schema():
    jsonschema.Draft202012Validator.check_schema(_schema())


def test_the_example_validates_against_the_schema():
    example = json.loads(EXAMPLE_PATH.read_text())
    assert _errors(example) == []
    # The example shows every part of the format a page renders, not an empty shell.
    assert example["rows"] and example["suites"] and example["invalid"]
    assert example["flagged"] and example["withheld"] and example["vendor_terms"]
    assert example["redacted"]
    shown = {c["shown"] for r in example["rows"] for c in r["capabilities"].values()}
    assert bench_snapshot.NOT_ENOUGH_DATA in shown and any(s.endswith("%") for s in shown)
    assert {r["mode"] for r in example["rows"]} >= {"full", "quick"}
    assert bench_snapshot.OLDER_SUITE_VERSION in {r["label"] for r in example["rows"]}


def test_the_schema_version_the_box_writes_is_the_one_the_schema_names():
    assert _schema()["properties"]["schema_version"]["const"] == bench_snapshot.SCHEMA_VERSION


@pytest.mark.parametrize("break_it, why", [
    (lambda s: s.update(schema_version=bench_snapshot.SCHEMA_VERSION + 1), "unknown version"),
    (lambda s: s.pop("rows"), "missing rows"),
    (lambda s: s.update(generated_at="yesterday"), "corrupt timestamp"),
    (lambda s: s["rows"][0]["capabilities"]["B3"].update(shown="lots"), "a cell shows a guess"),
    (lambda s: s["rows"][0].update(tokens=12), "a field the schema does not know"),
    (lambda s: s["rows"][0].update(mode="fast"), "an unknown mode"),
])
def test_a_snapshot_the_site_must_not_publish_fails_validation(break_it, why):
    snap = copy.deepcopy(json.loads(EXAMPLE_PATH.read_text()))
    break_it(snap)
    assert _errors(snap), why


# --- A snapshot the box builds validates against the same schema. ---------------------------

def _env(client, auth):
    proj = client.post("/api/projects", json={"name": "SchemaSrc"}, headers=auth).json()["id"]
    key = client.post("/api/api-keys", json={"name": "s", "scopes": ["read", "write"]},
                      headers=auth).json()["plaintext"]
    r = client.post(f"/api/bench/vendor-terms?project_id={proj}", headers=auth,
                    json={"vendor": "claude", "terms_url": "https://www.anthropic.com/legal"})
    assert r.status_code == 200, r.text
    return proj, {"X-API-Key": key}


def _post(client, proj, h, **over):
    body = {"vendor": "claude", "model": "opus", "binary_version": "2.1.37",
            "gbfleet_version": "2026.12.3", "suite_id": "template", "suite_version": "1.0.4",
            "outcomes": [{"task_id": "t1", "outcome": "check_green", "capabilities": ["B3"]}],
            **over}
    r = client.post(f"/api/bench/results?project_id={proj}", headers=h, json=body)
    assert r.status_code < 300, r.text
    return r.json()["id"]


def _outcomes(n, cap, green=True, prefix="t", extra=()):
    return [{"task_id": f"{prefix}{i}", "outcome": "check_green" if green else "check_red",
             "capabilities": [cap]} for i in range(n)] + list(extra)


def _built(client, auth) -> dict:
    """A snapshot exercising every part of the format: a full and a quick template run, a
    row on an older suite version, a repo-suite row with pinned and unpinned tasks, an invalid
    task, a task every run fails, a withheld vendor, plumbing, and a scrubbed string."""
    proj, h = _env(client, auth)
    adopt = client.post(f"/api/bench/suite/adopt?project_id={proj}", headers=h, json={
        "expected_version": 0,
        "tasks": [{"id": "fix-parser", "kind": "build", "base_sha": "3f9c2a1" + "0" * 33,
                   "title": "Parse an empty header",
                   "description": "Parse an empty header as no header.",
                   "capabilities": ["B3"], "quick": True,
                   "check": {"command": "pytest", "tests": ["tests/test_parser.py"]}}]})
    assert adopt.status_code == 200, adopt.text
    flaky = {"task_id": "build-slugify", "outcome": "check_red", "capabilities": ["B3"]}
    plumbing = {"task_id": "t9", "outcome": "vendor_refused", "capabilities": ["B3"]}
    ids = [
        _post(client, proj, h, outcomes=_outcomes(6, "B3", extra=[flaky, plumbing])
              + _outcomes(2, "C1", prefix="r")),
        _post(client, proj, h, model="sonnet", quick=True,
              outcomes=_outcomes(3, "B3", green=False)),
        _post(client, proj, h, model="sonnet", suite_version="1.0.3",
              outcomes=_outcomes(5, "B3", extra=[flaky])),
        _post(client, proj, h, suite_id="repo:asc-me/graphban", suite_version="7",
              outcomes=[{"task_id": "fix-parser", "outcome": "check_green",
                         "capabilities": ["B3"]},
                        {"task_id": "removed-task", "outcome": "check_red",
                         "capabilities": ["B3"]}]),
        _post(client, proj, h, vendor="qwen", model="qwen4-max"),
        _post(client, proj, h, model="m-scrub", gbfleet_version="/Users/someone/bin/gbfleet"),
    ]
    with SessionLocal() as db:
        return bench_snapshot.build_snapshot(
            db, proj, ids + ["bb_not_on_this_box"],
            now=datetime(2026, 12, 20, 9, 30, tzinfo=timezone.utc),
            invalid=[{"suite_id": "template", "task_id": "t5",
                      "reason": "its held-out tests check a rule its brief never states"}])


def test_a_snapshot_the_box_builds_validates_against_the_schema(client, auth):
    snap = _built(client, auth)
    assert _errors(snap) == []
    # The build exercised what the schema allows to vary, so this is not a vacuous pass.
    assert snap["invalid"] and snap["flagged"] and snap["withheld"] and snap["missing"]
    assert snap["redacted"]
    assert {r["mode"] for r in snap["rows"]} >= {"full", "quick"}
    assert bench_snapshot.OLDER_SUITE_VERSION in {r["label"] for r in snap["rows"]}
    assert any(t["base_sha"] for r in snap["rows"] for t in r["tasks"])


def test_the_example_has_the_shape_the_box_builds(client, auth):
    """Same keys at every level as a built snapshot: the example is not a hand-drawn format
    the box never writes."""
    def shape(node):
        if isinstance(node, dict):
            return {k: shape(v) for k, v in node.items() if k != "capabilities"} | (
                {"capabilities": {"*": shape(next(iter(node["capabilities"].values())))}}
                if node.get("capabilities") else {})
        if isinstance(node, list):
            return [shape(node[0])] if node and isinstance(node[0], (dict, list)) else []
        return None

    built = _built(client, auth)
    example = json.loads(EXAMPLE_PATH.read_text())
    assert shape(example) == shape(built)
