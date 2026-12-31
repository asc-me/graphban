"""The `config` scanner (GRPH-3187, P152 S2): checkov over infrastructure and container files.

checkov is faked by a runner that reads the checkout the way checkov reads Terraform for this
fixture: every `*.tf` file is one resource, written as `key = value` lines. Three checks:

- `CKV_T_1` "Ensure the resource is not public" (settings) runs on every resource.
- `CKV_T_2` "Ensure storage is encrypted at rest" (encryption) runs on `kind = "storage"`.
- `CKV_T_3` "Ensure access logging is enabled" (logging) runs on `kind = "service"`.

A file holding `{{{` is a parsing error. So what a run finds is decided by the files at the
scanned commit, not by the fake.
"""
from __future__ import annotations

import json
import os
import re
from pathlib import Path

import pytest

from gban import codemap, scan, scan_config
from test_codemap import _git

SECRET = "ghp_ABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789"  # a value no record or line may carry

CHECKS = {
    "CKV_T_1": ("Ensure the resource is not public", None, "public", "false", "HIGH"),
    "CKV_T_2": ("Ensure storage is encrypted at rest", "storage", "encrypted", "true", "HIGH"),
    "CKV_T_3": ("Ensure access logging is enabled", "service", "logging/[0]/enabled", "true",
                None),
}


def _attrs(lines: list[str]) -> dict[str, str]:
    out = {}
    for line in lines:
        if "=" in line:
            k, v = line.split("=", 1)
            out[k.strip()] = v.strip().strip('"')
    return out


class FakeCheckov:
    def __init__(self, version="3.2.255"):
        self.version = version
        self.calls: list[list[str]] = []
        self.envs: list[dict[str, str]] = []  # the environment each call ran under
        self.report_text: str | None = None
        self.exit = 0

    def __call__(self, argv, cwd, timeout):
        self.calls.append(list(argv))
        self.envs.append(dict(os.environ))
        assert argv[0] == "checkov"
        if argv[1] == "--version":
            return 0, f"{self.version}\n", ""
        assert argv[1:3] == ["-d", str(cwd)]
        assert "secrets" not in argv and "--soft-fail" in argv
        out = Path(argv[argv.index("--output-file-path") + 1]) / "results_json.json"
        if self.exit:
            return self.exit, "", f"crashed reading {SECRET}"
        if self.report_text is not None:
            out.write_text(self.report_text)
            return 0, "", ""
        passed, failed, skipped, errors = [], [], [], []
        # Checkov 3.4.20 prunes these directories before applying --skip-path.
        ignored = os.environ.get("CKV_IGNORED_DIRECTORIES", "node_modules,.terraform,.serverless")
        ignore_hidden = os.environ.get("CKV_IGNORE_HIDDEN_DIRECTORIES", "true").lower() == "true"
        for f in sorted(Path(cwd).rglob("*.tf")):
            rel = f.relative_to(cwd)
            skips = [argv[i + 1] for i, a in enumerate(argv) if a == "--skip-path"]
            if any(re.search(p, rel.as_posix()) for p in skips):
                continue
            if set(rel.parent.parts) & set(ignored.split(",")):
                continue
            if ignore_hidden and any(part.startswith(".") for part in rel.parts):
                continue
            text = f.read_text()
            if "{{{" in text:
                errors.append(str(f))
                continue
            lines = text.splitlines()
            attrs = _attrs(lines)
            block = [[i + 1, line + "\n"] for i, line in enumerate(lines)]
            # checkov loads config files itself: scanned dir, working dir, then home.
            off = " ".join(
                (Path(d) / n).read_text()
                for d in (cwd, Path.home()) for n in (".checkov.yaml", ".checkov.yml")
                if (Path(d) / n).is_file()) + os.environ.get("CKV_SKIP_CHECK", "")
            for cid, (name, kind, key, good, sev) in CHECKS.items():
                if cid in off:
                    continue
                if f"checkov:skip={cid}" in text:
                    skipped.append({"check_id": cid, "file_path": f"/{rel.as_posix()}"})
                    continue
                if kind and attrs.get("kind") != kind:
                    continue
                leaf = key.split("/")[-1]
                ok = attrs.get(leaf, "false" if key == "public" else "") == good
                row = {"check_id": cid, "check_name": name, "file_path": f"/{rel.as_posix()}",
                       "file_abs_path": str(f), "resource": f"aws_thing.{f.stem}",
                       "file_line_range": [1, len(lines)], "severity": sev,
                       "check_result": {"result": "PASSED" if ok else "FAILED",
                                        "evaluated_keys": [key]},
                       "code_block": block}
                (passed if ok else failed).append(row)
        if not passed and not failed and not skipped and not errors:
            data = {"passed": 0, "failed": 0, "skipped": 0, "parsing_errors": 0,
                    "resource_count": 0, "checkov_version": self.version}
        else:
            data = [{"check_type": "terraform",
                     "results": {"passed_checks": passed, "failed_checks": failed,
                                 "skipped_checks": skipped, "parsing_errors": errors},
                     "summary": {"passed": len(passed), "failed": len(failed), "skipped": 0,
                                 "parsing_errors": len(errors),
                                 "resource_count": len(passed) + len(failed)}}]
        out.write_text(json.dumps(data))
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


STORAGE_OK = 'kind = "storage"\nencrypted = true\n'
SERVICE_OK = 'kind = "service"\nlogging {\n  enabled = true\n}\n'


@pytest.fixture()
def repo(tmp_path):
    _git(tmp_path, "init", "-b", "main")
    _commit(tmp_path, "README.md", "hello\n", "c1")
    return tmp_path


@pytest.fixture(autouse=True)
def _checkov_installed(monkeypatch):
    real = scan_config.shutil.which
    monkeypatch.setattr(scan_config.shutil, "which",
                        lambda b: "/bin/checkov" if b == "checkov" else real(b))


def _run(repo, fake=None):
    box = Box()
    result = scan_config.scan(repo, fake or FakeCheckov(), 60)
    scan_config.record(box, codemap.head(repo), result, 10)
    return box.records[-1]


def _by_sub(rec, sub):
    return [f for f in rec["findings"] if f["sub_result"] == sub]


def test_a_clean_fixture_records_clean_at_that_commit_with_the_files_it_read(repo):
    _commit(repo, "infra/bucket.tf", STORAGE_OK, "bucket")
    _commit(repo, "infra/api.tf", SERVICE_OK, "api")
    rec = _run(repo)
    assert rec["scanner_id"] == "checkov" and rec["category"] == "config" and rec["path"] == "."
    assert rec["scanned_sha"] == codemap.head(repo) and rec["scanner_version"] == "3.2.255"
    assert rec["result"] == "complete" and rec["findings"] == []
    assert rec["sub_results"] == {"settings": "complete", "encryption": "complete",
                                  "logging": "complete", "files_read": 2}
    assert "2 file(s) read" in rec["note"]


def test_a_known_problem_is_a_finding_in_its_own_sub_result(repo):
    _commit(repo, "open.tf", 'public = true\n', "public")
    rec = _run(repo)
    assert rec["result"] == "complete"
    [f] = _by_sub(rec, "settings")
    assert f["severity"] == "high" and f["path"] == "open.tf"
    assert f["summary"].startswith("CKV_T_1 Ensure the resource is not public")
    # Nothing encryption or logging applies to was declared.
    assert rec["sub_results"] == {"settings": "complete", "encryption": "not_applicable",
                                  "logging": "not_applicable", "files_read": 1}


def test_explicitly_off_encryption_is_at_the_tools_severity_and_undeclared_is_low(repo):
    _commit(repo, "off.tf", 'kind = "storage"\nencrypted = false\n', "off")
    _commit(repo, "missing.tf", 'kind = "storage"\n', "missing")
    rec = _run(repo)
    enc = {f["path"]: f for f in _by_sub(rec, "encryption")}
    assert enc["off.tf"]["severity"] == "high" and "not declared" not in enc["off.tf"]["summary"]
    assert enc["missing.tf"]["severity"] == "low"
    assert "not declared" in enc["missing.tf"]["summary"]
    assert rec["sub_results"]["encryption"] == "complete"
    assert rec["sub_results"]["logging"] == "not_applicable"


def test_logging_left_out_is_not_declared_and_one_with_no_tool_severity_is_medium(repo):
    _commit(repo, "a.tf", 'kind = "service"\n', "no logging block")
    _commit(repo, "b.tf", 'kind = "service"\nlogging {\n  enabled = false\n}\n', "off")
    rec = _run(repo)
    log = {f["path"]: f for f in _by_sub(rec, "logging")}
    assert log["a.tf"]["severity"] == "low" and "not declared" in log["a.tf"]["summary"]
    assert log["b.tf"]["severity"] == "medium" and "not declared" not in log["b.tf"]["summary"]


def test_no_recognised_file_is_not_applicable_for_all_three_with_zero_files_read(repo):
    rec = _run(repo)
    assert rec["result"] == "not_applicable" and rec["findings"] == []
    assert rec["sub_results"] == {"settings": "not_applicable", "encryption": "not_applicable",
                                  "logging": "not_applicable", "files_read": 0}
    assert "0 file(s) read" in rec["note"]


def test_with_checkov_absent_the_record_is_tool_missing(repo, monkeypatch):
    monkeypatch.setattr(scan_config.shutil, "which", lambda b: None)
    fake = FakeCheckov()
    rec = _run(repo, fake)
    assert rec["result"] == "tool_missing" and fake.calls == []
    assert "sub_results" not in rec and "findings" not in rec


def test_output_that_cannot_be_parsed_is_incomplete_not_clean(repo):
    _commit(repo, "x.tf", STORAGE_OK, "x")
    for text in ("not json", json.dumps({"results": "nope"}), json.dumps([{"results": {
            "failed_checks": [{"check_name": "no id"}]}}]), json.dumps({"unexpected": 1})):
        fake = FakeCheckov()
        fake.report_text = text
        rec = _run(repo, fake)
        assert rec["result"] == "incomplete", text
        assert rec["sub_results"] == {s: "incomplete" for s in scan_config.SUB_RESULTS}
        assert "files_read" not in rec["sub_results"]


def test_a_crashed_run_is_incomplete_and_never_quotes_the_tool(repo):
    _commit(repo, "x.tf", STORAGE_OK, "x")
    fake = FakeCheckov()
    fake.exit = 2
    rec = _run(repo, fake)
    assert rec["result"] == "incomplete" and "exited 2" in rec["note"]
    assert SECRET not in json.dumps(rec)


def test_a_file_that_cannot_be_read_makes_all_three_incomplete_and_keeps_the_rest(repo):
    _commit(repo, "open.tf", 'public = true\n', "public")
    _commit(repo, "broken.tf", "{{{\n", "broken")
    rec = _run(repo)
    assert rec["result"] == "incomplete"
    assert rec["sub_results"] == {"settings": "incomplete", "encryption": "incomplete",
                                  "logging": "incomplete", "files_read": 1}
    assert [f["path"] for f in rec["findings"]] == ["open.tf"]
    assert "broken.tf" in rec["note"] and str(repo) not in rec["note"]


def test_no_secret_in_a_config_file_reaches_the_record(repo):
    _commit(repo, "db.tf", f'kind = "storage"\npassword = "{SECRET}"\nencrypted = false\n', "db")
    rec = _run(repo)
    assert _by_sub(rec, "encryption")
    assert SECRET not in json.dumps(rec)


def test_installed_node_modules_are_not_read(repo):
    _commit(repo, "web/node_modules/x/open.tf", 'public = true\n', "nm")
    rec = _run(repo)
    assert rec["result"] == "not_applicable"
    fake = FakeCheckov()
    _run(repo, fake)
    argv = fake.calls[-1]
    assert argv[argv.index("--skip-path") + 1] == "node_modules"


def test_the_sub_result_follows_the_check_name():
    assert scan_config.sub_result_of({"check_name": "Ensure RDS is encrypted with KMS"}) \
        == "encryption"
    assert scan_config.sub_result_of({"check_name": "Ensure ALB uses TLS 1.2"}) == "encryption"
    assert scan_config.sub_result_of({"check_name": "Ensure CloudTrail is enabled"}) == "logging"
    assert scan_config.sub_result_of({"check_name": "Ensure S3 access logs are on"}) == "logging"
    assert scan_config.sub_result_of({"check_name": "Ensure login profile has MFA"}) \
        == "settings"
    assert scan_config.sub_result_of({"check_name": "Ensure a HEALTHCHECK is set"}) \
        == "settings"


class Srv(Box):
    def __init__(self, category):
        super().__init__()
        self.category = category

    def __call__(self, tool, args, timeout=None):
        if tool == "get_context":
            return {"project_id": "p", "repo_url": None}
        if tool == "scans_due":
            return {"due": [{"component": "repo", "path": ".", "category": self.category}]}
        if tool == "scan_status":
            return {"scans": []}
        return super().__call__(tool, args, timeout)


def test_gban_scan_runs_checkov_once_at_the_repo_cell_when_config_is_due(repo):
    _commit(repo, "open.tf", 'public = true\n', "public")
    srv = Srv("config")
    counts = scan.run_scan(repo, codemap.head(repo), srv, run=FakeCheckov(), out=lambda _l: None)
    assert [r["scanner_id"] for r in srv.records] == ["checkov"]
    assert srv.records[0]["sub_results"]["files_read"] == 1
    assert counts["recorded"] == 1


def test_gban_scan_does_not_run_checkov_when_config_is_not_due(repo):
    srv, fake = Srv("tests"), FakeCheckov()
    scan.run_scan(repo, codemap.head(repo), srv, run=fake)
    assert srv.records == [] and fake.calls == []


CONFIG = "skip-path:\n  - samples/fixtures  # sample files\n"


def test_the_committed_skip_path_leaves_that_folder_out_and_nothing_else(repo):
    _commit(repo, "samples/fixtures/open.tf", "public = true\n", "sample")
    _commit(repo, "infra/open.tf", "public = true\n", "real")
    _commit(repo, "web/node_modules/x/open.tf", "public = true\n", "nm")
    _commit(repo, "tests/open.tf", "public = true\n", "not skipped by default")
    assert len(_run(repo)["findings"]) == 3  # no config yet: only node_modules is skipped
    _commit(repo, ".checkov.yaml", CONFIG, "config")
    fake = FakeCheckov()
    rec = _run(repo, fake)
    assert sorted(f["path"] for f in rec["findings"]) == ["infra/open.tf", "tests/open.tf"]
    assert rec["sub_results"]["skipped_paths"] == ["samples/fixtures"]
    argv = fake.calls[-1]
    assert [argv[i + 1] for i, a in enumerate(argv) if a == "--skip-path"] \
        == ["node_modules", "samples/fixtures"]


def test_a_config_outside_the_scanned_commit_changes_nothing(repo, tmp_path_factory,
                                                             monkeypatch):
    _commit(repo, "open.tf", "public = true\n", "public")
    outside = tmp_path_factory.mktemp("outside")
    (outside / ".checkov.yaml").write_text("skip-check: CKV_T_1\nskip-path: [open]\n")
    monkeypatch.setenv("HOME", str(outside))
    monkeypatch.setenv("USERPROFILE", str(outside))
    monkeypatch.setenv("CKV_SKIP_CHECK", "CKV_T_1")
    monkeypatch.chdir(outside)
    fake = FakeCheckov()
    rec = _run(repo, fake)
    assert [f["path"] for f in rec["findings"]] == ["open.tf"]
    assert "skipped_paths" not in rec["sub_results"]
    assert "skipped_checks" not in rec["sub_results"]
    argv = fake.calls[-1]
    assert argv[argv.index("--skip-path") + 1] == "node_modules" and argv.count("--skip-path") == 1
    assert os.environ["HOME"] == str(outside) and os.environ["CKV_SKIP_CHECK"] == "CKV_T_1"


#: Settings a runner might carry. Each one changes what checkov reads or reports.
RUNNER_SETTINGS = {
    "CKV_IGNORED_DIRECTORIES": "backend", "CKV_IGNORE_HIDDEN_DIRECTORIES": "false",
    "CKV_VAR_FILE": "/elsewhere/prod.tfvars", "CKV_EVAL_VARS": "false",
    "CKV_SKIP_RESOURCES_WITHOUT_VIOLATIONS": "true", "CKV_POLICY_METADATA_FILTER": "x=y",
    "CKV_POLICY_METADATA_FILTER_EXCEPTION": "x=z", "CKV_FRAMEWORK": "secrets",
    "CKV_CHECK": "CKV_T_9", "CKV_SKIP_CHECK": "CKV_T_1", "CHECKOV_MAX_IAC_FILE_SIZE": "1",
    "CHECKOV_ENABLE_FOREACH_HANDLING": "False", "BC_API_KEY": "a-vendor-key",
    "BC_SKIP_MAPPING": "TRUE", "PRISMA_API_URL": "https://vendor.invalid",
    **{name: "1" for name in sorted(scan_config._ENV_NAMES)},
}


@pytest.mark.parametrize("real", [
    False,
    pytest.param(True, marks=pytest.mark.skipif(not scan_config.installed(),
                                                reason="Checkov is optional")),
])
def test_default_directory_coverage(tmp_path, monkeypatch, real):
    # Use a plain directory so the real scanner sees exactly these six files.
    filename = "Dockerfile" if real else "open.tf"
    contents = "FROM alpine:latest\n" if real else "public = true\n"
    folders = (".hidden", ".terraform", ".serverless", "fixtures", "tests")
    for folder in (*folders, "node_modules"):
        (tmp_path / folder).mkdir()
        (tmp_path / folder / filename).write_text(contents)

    monkeypatch.setenv("CKV_IGNORED_DIRECTORIES", "fixtures")
    monkeypatch.setenv("CKV_IGNORE_HIDDEN_DIRECTORIES", "true")
    result = scan_config.scan(tmp_path, scan.run_process if real else FakeCheckov(), 60)
    assert result.status == "complete"
    assert result.files_read == 5 and result.skipped_paths == []
    assert {f["path"] for f in result.findings} == {f"{folder}/{filename}" for folder in folders}


def test_no_checkov_setting_of_the_runner_reaches_checkov(repo, monkeypatch):
    _commit(repo, "backend/open.tf", "public = true\n", "public")
    for name, value in RUNNER_SETTINGS.items():
        monkeypatch.setenv(name, value)
    monkeypatch.setenv("PATH", os.environ["PATH"])  # an unrelated variable is left alone
    fake = FakeCheckov()
    rec = _run(repo, fake)
    # CKV_IGNORED_DIRECTORIES=backend would drop the only file and the record would not say so.
    assert [f["path"] for f in rec["findings"]] == ["backend/open.tf"]
    assert rec["result"] == "complete" and rec["sub_results"]["files_read"] == 1
    assert "skipped_paths" not in rec["sub_results"]
    assert [c[1] for c in fake.calls] == ["--version", "-d"]
    for env in fake.envs:
        assert {v: env[v] for v in env if scan_config._is_checkov_setting(v)} == {
            "CKV_IGNORED_DIRECTORIES": "node_modules",
            "CKV_IGNORE_HIDDEN_DIRECTORIES": "false",
        }
        assert env["PATH"] == os.environ["PATH"]
    assert {name: os.environ[name] for name in RUNNER_SETTINGS} == RUNNER_SETTINGS  # put back


def test_a_setting_name_is_matched_whatever_its_case():
    assert scan_config._is_checkov_setting("ckv_ignored_directories")
    assert scan_config._is_checkov_setting("Helm_Namespace")
    assert not scan_config._is_checkov_setting("PATH")
    assert not scan_config._is_checkov_setting("MY_CKV_NOTE")


@pytest.mark.parametrize("finding", [True, False])
def test_the_record_names_skipped_paths_and_turned_off_checks(repo, finding):
    _commit(repo, "infra/a.tf", f"public = {str(finding).lower()}\n", "a")
    _commit(repo, "infra/b.tf", 'kind = "service"\n# checkov:skip=CKV_T_3\n', "b")
    _commit(repo, ".checkov.yml", CONFIG + "skip-check: [CKV_T_2, 'CKV_T_9']\n"
            "skip-framework:\n- helm\n", "config")
    rec = _run(repo)
    assert bool(rec["findings"]) is finding
    assert rec["sub_results"]["skipped_paths"] == ["samples/fixtures"]
    assert rec["sub_results"]["skipped_checks"] == [
        "CKV_T_2", "CKV_T_9", "framework helm", "CKV_T_3 (inline in infra/b.tf)"]


def test_every_recognised_file_skipped_is_not_applicable_and_names_the_paths(repo):
    _commit(repo, "samples/fixtures/open.tf", "public = true\n", "sample")
    _commit(repo, ".checkov.yaml", CONFIG, "config")
    rec = _run(repo)
    assert rec["result"] == "not_applicable" and rec["findings"] == []
    assert rec["sub_results"]["skipped_paths"] == ["samples/fixtures"]
    assert "samples/fixtures" in rec["note"]


@pytest.mark.parametrize("text", [
    "skip-path: [unclosed\n", "skip-check: |\n  CKV_T_1\n", "skip-path: *alias\n",
    "- a list\n", "{skip-check: CKV_T_1}\n", "<<: *base\n", "skip-path:\n  nested: x\n",
    "skip-check: a\nskip-check: b\n", "skip-path: '--check'\n",
])
def test_an_unreadable_config_is_incomplete_in_all_three(repo, text):
    _commit(repo, "open.tf", "public = true\n", "public")
    _commit(repo, ".checkov.yaml", text, "config")
    fake = FakeCheckov()
    rec = _run(repo, fake)
    assert rec["result"] == "incomplete" and ".checkov.yaml cannot be read" in rec["note"]
    assert rec["sub_results"] == {s: "incomplete" for s in scan_config.SUB_RESULTS}
    assert fake.calls == []


def test_a_config_linked_from_outside_the_commit_is_not_used(repo, tmp_path_factory):
    outside = tmp_path_factory.mktemp("linked") / "c.yaml"
    outside.write_text("skip-check: CKV_T_1\n")
    (repo / ".checkov.yaml").symlink_to(outside)
    assert _run(repo)["result"] == "incomplete"


def test_the_config_reader_takes_the_shapes_checkov_does():
    text = ('---\ncompact: true\nframework:\n  - terraform\n"skip-path":\n- "a b"\n'
            "--skip-check: CKV_1,CKV_2 # why\n")
    assert scan_config.parse_config(text) == {"skip-path": ["a b"], "skip-check": ["CKV_1,CKV_2"]}
    assert scan_config.parse_config("skip-che: CKV_1\n") == {"skip-check": ["CKV_1"]}
    assert scan_config.parse_config("check: CKV_1\n") == {"check": ["CKV_1"]}


class OldServer(Box):
    def __call__(self, tool, args, timeout=None):
        if "skipped_paths" in args.get("sub_results", {}):
            raise codemap.MapError("record_scan: sub_results names ['skipped_checks', "
                                   "'skipped_paths']; a config record has only [...]")
        return super().__call__(tool, args, timeout)


def test_a_server_without_the_new_fields_still_records_with_them_in_the_note(repo):
    _commit(repo, "infra/a.tf", "public = true\n", "a")
    _commit(repo, ".checkov.yaml", CONFIG + "skip-check: CKV_T_9\n", "config")
    box = OldServer()
    scan_config.record(box, codemap.head(repo), scan_config.scan(repo, FakeCheckov(), 60), 10)
    [rec] = box.records
    assert "skipped_paths" not in rec["sub_results"] and len(rec["findings"]) == 1
    assert "skipped paths: samples/fixtures" in rec["note"]
    assert "skipped checks: CKV_T_9" in rec["note"]


def test_this_repository_skips_its_scanner_samples():
    root = Path(__file__).resolve().parents[2]
    cfg = scan_config.repo_config(root)
    assert cfg.skip_paths == ["cli/tests/fixtures"] and cfg.skipped_checks == []


def _block(key: str, names: list[str]) -> str:
    return key + ":\n" + "".join(f"- {n}\n" for n in names)


def _skipped(rec: dict, key: str):
    return rec["sub_results"].get(key)


def test_five_hundred_skipped_paths_are_named_in_full(repo):
    """The record holds 500 names. One more is a different case; this one is not shortened."""
    names = ["samples", *[f"unused{i}" for i in range(499)]]
    assert len(names) == scan_config.MAX_DISCLOSED and len(names[-1]) <= 500
    _commit(repo, "samples/open.tf", "public = true\n", "sample")
    _commit(repo, ".checkov.yaml", _block("skip-path", names), "config")
    rec = _run(repo)
    assert rec["result"] == "not_applicable" and rec["sub_results"]["files_read"] == 0
    assert _skipped(rec, "skipped_paths") == names
    assert names[-1] in rec["note"] and "and " not in rec["note"]


def test_a_skip_list_past_what_the_record_can_store_is_not_shortened(repo):
    """The reviewer's case: samples, unused0..unused498, then infra. 501 names.

    Checkov is given every path. The record either names all of them or is incomplete
    and leaves the list unnamed — never 499 names and 'and 2 more', which drops infra.
    """
    names = ["samples", *[f"unused{i}" for i in range(499)], "infra"]
    assert len(names) == scan_config.MAX_DISCLOSED + 1
    for folder in ("samples", "node_modules", "infra"):
        _commit(repo, f"{folder}/Dockerfile", "FROM scratch\n", folder)
        _commit(repo, f"{folder}/open.tf", "public = true\n", folder + " tf")
    _commit(repo, ".checkov.yaml", _block("skip-path", names), "config")
    fake = FakeCheckov()
    rec = _run(repo, fake)
    argv = fake.calls[-1]
    assert [argv[i + 1] for i, a in enumerate(argv) if a == "--skip-path"] \
        == ["node_modules", *names]
    assert rec["result"] == "incomplete"
    assert rec["sub_results"]["files_read"] == 0
    assert all(rec["sub_results"][s] == "incomplete" for s in scan_config.SUB_RESULTS)
    assert "skipped_paths" not in rec["sub_results"]
    assert "and 2 more" not in rec["note"] and "unused497" not in rec["note"]
    assert "501 skipped path(s)" in rec["note"]
    assert "cannot be named in full" in rec["note"]


def test_a_check_list_past_what_the_record_can_store_is_not_shortened(repo):
    names = [f"CKV_U_{i}" for i in range(scan_config.MAX_DISCLOSED + 1)]
    _commit(repo, "open.tf", "public = true\n", "public")
    _commit(repo, ".checkov.yaml",
            _block("skip-path", ["samples"]) + _block("skip-check", names), "config")
    rec = _run(repo)
    assert rec["result"] == "incomplete"
    assert _skipped(rec, "skipped_paths") == ["samples"]
    assert "skipped_checks" not in rec["sub_results"]
    assert "and " not in rec["note"]
    assert f"{len(names)} turned-off check(s)" in rec["note"]
    assert "cannot be named in full" in rec["note"]
    assert [f["path"] for f in rec["findings"]] == ["open.tf"]


@pytest.mark.parametrize("key,field,kind", [
    ("skip-path", "skipped_paths", "skipped path(s)"),
    ("skip-check", "skipped_checks", "turned-off check(s)"),
])
def test_a_name_longer_than_the_record_can_store_is_not_cut(repo, key, field, kind):
    long = "p" * (scan_config._MAX_DISCLOSED_LEN + 1)
    _commit(repo, "open.tf", "public = true\n", "public")
    _commit(repo, ".checkov.yaml", _block(key, [long]), "config")
    rec = _run(repo)
    assert rec["result"] == "incomplete"
    assert field not in rec["sub_results"]
    assert long[:scan_config._MAX_DISCLOSED_LEN] not in json.dumps(rec["sub_results"])
    assert long[:scan_config._MAX_DISCLOSED_LEN] not in rec["note"]
    assert f"1 {kind}" in rec["note"] and "cannot be named in full" in rec["note"]
