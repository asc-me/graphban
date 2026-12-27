"""The `inventory` scanner (GRPH-3186, P152 S2): syft over the checkout, with licences.

syft is faked by a runner that reads the checkout the way syft's catalogers do for this
fixture: every `deps.lock` file under its directory lists `type name version licence` lines,
and `node_modules` is skipped only when the scan excludes it. So what a run reads is decided
by the files at the scanned commit, not by the fake.
"""
from __future__ import annotations

import json
from pathlib import Path

import pytest

from gban import codemap, scan, scan_inventory
from test_codemap import _git

SECRET = "ghp_ABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789"  # a value no record or line may carry


class FakeSyft:
    def __init__(self, version="1.18.1"):
        self.version = version
        self.calls: list[list[str]] = []
        self.report_text: str | None = None  # overrides the report syft writes
        self.exit = 0

    def __call__(self, argv, cwd, timeout):
        self.calls.append(list(argv))
        assert argv[0] == "syft"
        if argv[1] == "version":
            return 0, f"Application:   syft\nVersion:       {self.version}\n", ""
        assert argv[1] == "scan" and argv[2] == f"dir:{cwd}"
        out = Path(next(a for a in argv if a.startswith("syft-json=")).split("=", 1)[1])
        if self.exit:
            return self.exit, "", f"failed reading token {SECRET}"
        skip_nm = "./**/node_modules/**" in argv
        artifacts = []
        for lock in sorted(Path(cwd).rglob("deps.lock")):
            rel = lock.relative_to(cwd).parts
            if ".git" in rel or (skip_nm and "node_modules" in rel):
                continue
            for line in lock.read_text().splitlines():
                parts = (line.split("|") + ["", "", "", ""])[:4]
                kind, name, ver, lic = parts
                a = {"name": name, "version": ver, "type": kind,
                     "licenses": [{"value": lic, "type": "declared"}] if lic else []}
                artifacts.append(a)
        out.write_text(self.report_text if self.report_text is not None
                       else json.dumps({"artifacts": artifacts, "schema": {"version": "16"}}))
        return 0, "", ""


class Box:
    def __init__(self):
        self.records: list[dict] = []

    def __call__(self, tool, args, timeout=None):
        assert tool == "record_scan"
        self.records.append(json.loads(json.dumps(args)))
        return {}


def _commit(repo: Path, name: str, text: str, msg: str) -> str:
    p = repo / name
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(text)
    _git(repo, "add", "-A")
    _git(repo, "commit", "-m", msg)
    return codemap.head(repo)


@pytest.fixture()
def repo(tmp_path):
    _git(tmp_path, "init", "-b", "main")
    _commit(tmp_path, "deps.lock", "python|fastapi|0.110.0|MIT\n", "c1")
    return tmp_path


@pytest.fixture(autouse=True)
def _syft_installed(monkeypatch):
    real = scan_inventory.shutil.which
    monkeypatch.setattr(scan_inventory.shutil, "which",
                        lambda b: "/bin/syft" if b == "syft" else real(b))


def _run(repo, box, fake):
    sha = codemap.head(repo)
    result = scan_inventory.scan(repo, fake, 60)
    scan_inventory.record(box, sha, result, 10)
    return box.records[-1]


def _keys(rec):
    return sorted((c["type"], c["name"], c["version"]) for c in rec["inventory"]["components"])


def test_a_clean_fixture_sends_its_inventory_and_one_with_an_unlicensed_package_too(repo):
    box, fake = Box(), FakeSyft()
    rec = _run(repo, box, fake)
    assert rec["result"] == "complete" and rec["category"] == "inventory"
    assert rec["path"] == "." and rec["scanner_id"] == "syft"
    assert rec["scanned_sha"] == codemap.head(repo) and rec["scanner_version"] == "1.18.1"
    assert rec["inventory"]["components"] == [
        {"type": "python", "name": "fastapi", "version": "0.110.0", "licences": ["MIT"]}]
    assert "findings" not in rec  # the box derives them from the inventory

    _commit(repo, "web/deps.lock", "npm|left-pad|1.3.0|\n", "add js")
    rec = _run(repo, box, fake)
    assert rec["result"] == "complete"
    unlicensed = [c for c in rec["inventory"]["components"] if not c["licences"]]
    assert [c["name"] for c in unlicensed] == ["left-pad"]


def test_with_syft_absent_the_run_records_tool_missing(repo, monkeypatch):
    monkeypatch.setattr(scan_inventory.shutil, "which", lambda b: None)
    box, fake = Box(), FakeSyft()
    rec = _run(repo, box, fake)
    assert rec["result"] == "tool_missing" and "inventory" not in rec
    assert fake.calls == []


@pytest.mark.parametrize("text", ["not json", "[]", json.dumps({"artifacts": "x"}),
                                  json.dumps({"artifacts": [{"name": "a", "licenses": 3}]})])
def test_a_report_that_cannot_be_parsed_records_incomplete(repo, text):
    box, fake = Box(), FakeSyft()
    fake.report_text = text
    rec = _run(repo, box, fake)
    assert rec["result"] == "incomplete" and "inventory" not in rec
    assert rec["findings"][0]["severity"] == "info"


def test_a_tool_that_exits_non_zero_records_incomplete_and_quotes_nothing(repo):
    box, fake = Box(), FakeSyft()
    fake.exit = 2
    rec = _run(repo, box, fake)
    assert rec["result"] == "incomplete" and "exited 2" in rec["note"]
    assert SECRET not in json.dumps(box.records)


def test_an_entry_with_no_name_makes_the_run_incomplete(repo):
    _commit(repo, "deps.lock", "python|fastapi|0.110.0|MIT\npython||1.0|MIT\n", "nameless")
    rec = _run(repo, Box(), FakeSyft())
    assert rec["result"] == "incomplete" and "no name" in rec["note"]
    assert "inventory" not in rec


def test_an_unrecognised_type_and_a_missing_version_are_sent_and_named(repo):
    _commit(repo, "deps.lock", "python|fastapi|0.110.0|MIT\nmystery-pm|odd|2|MIT\n"
                               "python|nover||\n", "odd")
    rec = _run(repo, Box(), FakeSyft())
    assert rec["result"] == "complete"
    assert _keys(rec) == [("mystery-pm", "odd", "2"), ("python", "fastapi", "0.110.0"),
                          ("python", "nover", "")]
    assert "mystery-pm" in rec["note"]


def test_one_package_in_two_places_is_one_component_and_at_two_versions_two(repo):
    _commit(repo, "a/deps.lock", "python|fastapi|0.110.0|MIT\n", "a")
    rec = _run(repo, Box(), FakeSyft())
    assert len({(c["type"], c["name"], c["version"])
                for c in rec["inventory"]["components"]}) == 1
    assert "1 unique component" in rec["note"]
    _commit(repo, "b/deps.lock", "python|fastapi|0.111.0|MIT\n", "b")
    rec = _run(repo, Box(), FakeSyft())
    assert len({(c["type"], c["name"], c["version"])
                for c in rec["inventory"]["components"]}) == 2


def test_installed_node_modules_are_not_read(repo):
    _commit(repo, "web/node_modules/x/deps.lock", "npm|installed-only|9.9.9|MIT\n", "nm")
    rec = _run(repo, Box(), FakeSyft())
    assert "installed-only" not in json.dumps(rec)


def test_gban_scan_runs_syft_once_at_the_repo_cell_when_inventory_is_due(repo):
    lines: list[str] = []

    class Srv(Box):
        def __call__(self, tool, args, timeout=None):
            if tool == "get_context":
                return {"project_id": "p", "repo_url": None}
            if tool == "scans_due":
                return {"due": [{"component": "repo", "path": ".", "category": "inventory"}]}
            if tool == "scan_status":
                return {"scans": []}
            return super().__call__(tool, args, timeout)

    srv, fake = Srv(), FakeSyft()
    counts = scan.run_scan(repo, codemap.head(repo), srv, run=fake, out=lines.append)
    assert [r["scanner_id"] for r in srv.records] == ["syft"]
    assert srv.records[0]["result"] == "complete" and srv.records[0]["inventory"]
    assert counts["recorded"] == 1


def test_gban_scan_does_not_run_syft_when_inventory_is_not_due(repo):
    class Srv(Box):
        def __call__(self, tool, args, timeout=None):
            if tool == "get_context":
                return {"project_id": "p", "repo_url": None}
            if tool == "scans_due":
                return {"due": [{"component": "repo", "path": ".", "category": "branch_protection"}]}
            return super().__call__(tool, args, timeout)

    srv, fake = Srv(), FakeSyft()
    scan.run_scan(repo, codemap.head(repo), srv, run=fake)
    assert srv.records == [] and fake.calls == []
