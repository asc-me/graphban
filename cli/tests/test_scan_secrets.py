"""The `secrets` scanner (GRPH-3185, P152 S2): gitleaks over the working tree and history.

gitleaks is faked by a runner that reads the real repository the way gitleaks does: `dir`
reads the files under its cwd, `git --log-opts=<range>` reads `git log -p <range>`. So which
commits a run reads is decided by real git, not by the fake.
"""
from __future__ import annotations

import json
import re
import subprocess
from pathlib import Path

import pytest

from gban import codemap, scan, scan_secrets
from test_codemap import _git

SECRET = "AKIAABCDEFGHIJKLMNOP"  # a value no record, note or line may carry
_PATTERN = re.compile(r"AKIA[0-9A-Z]{16}")


class FakeGitleaks:
    def __init__(self, version="8.21.2"):
        self.version = version
        self.log_opts: list[str] = []
        self.calls: list[list[str]] = []
        self.report_text: str | None = None  # overrides the report gitleaks writes
        self.fail: str | None = None  # "dir" | "git": that command exits 1

    def _entry(self, redact, rule_file, line, commit=None):
        secret = "REDACTED" if redact else SECRET
        e = {"RuleID": "aws-access-token", "Description": "AWS", "File": rule_file,
             "StartLine": line, "Secret": secret, "Match": f"key = {secret}"}
        if commit:
            e["Commit"] = commit
        return e

    def __call__(self, argv, cwd, timeout):
        self.calls.append(list(argv))
        assert argv[0] == "gitleaks"
        if argv[1] == "version":
            return 0, f"v{self.version}\n", ""
        report = Path(argv[argv.index("--report-path") + 1])
        redact = "--redact" in argv
        if self.fail == argv[1]:
            return 1, "", f"error near {SECRET}"
        entries = []
        if argv[1] == "dir":
            for p in sorted(Path(cwd).rglob("*")):
                if ".git" in p.relative_to(cwd).parts or not p.is_file():
                    continue
                for n, text in enumerate(p.read_text(errors="replace").splitlines(), 1):
                    if _PATTERN.search(text):
                        entries.append(self._entry(redact, str(p.relative_to(cwd)), n))
        else:
            opts = next(a.split("=", 1)[1] for a in argv if a.startswith("--log-opts="))
            self.log_opts.append(opts)
            log = subprocess.run(["git", "log", "-p", "--format=COMMIT %H", opts], cwd=str(cwd),
                                 capture_output=True, text=True, check=True).stdout
            commit = path = None
            for text in log.splitlines():
                if text.startswith("COMMIT "):
                    commit = text.split()[1]
                elif text.startswith("+++ b/"):
                    path = text[6:]
                elif text.startswith("+") and not text.startswith("+++") and _PATTERN.search(text):
                    entries.append(self._entry(redact, path, 1, commit))
        report.write_text(self.report_text if self.report_text is not None else json.dumps(entries))
        return 0, f"leaks found: {len(entries)}", ""


class Box:
    """The server: stores records newest first; scan_status reads them back."""

    def __init__(self, lose_state=False):
        self.records: list[dict] = []
        self.lose_state = lose_state

    def __call__(self, tool, args, timeout=None):
        if tool == "scan_status":
            rows = [{"scanner_id": r["scanner_id"], "result": r["result"],
                     "scan_state": None if self.lose_state else r.get("scan_state"),
                     "findings": r.get("findings", [])}
                    for r in reversed(self.records) if r["scanner_id"] == args["scanner_id"]]
            return {"scans": rows}
        assert tool == "record_scan"
        self.records.append(json.loads(json.dumps(args)))
        return {}


def _commit(repo: Path, name: str, text: str, msg: str) -> str:
    (repo / name).write_text(text)
    _git(repo, "add", "-A")
    _git(repo, "commit", "-m", msg)
    return codemap.head(repo)


@pytest.fixture()
def repo(tmp_path):
    _git(tmp_path, "init", "-b", "main")
    _commit(tmp_path, "a.txt", "hello\n", "c1")
    return tmp_path


@pytest.fixture(autouse=True)
def _gitleaks_installed(monkeypatch):
    real = scan_secrets.shutil.which
    monkeypatch.setattr(scan_secrets.shutil, "which",
                        lambda b: "/bin/gitleaks" if b == "gitleaks" else real(b))


def _run(repo, box, fake, env=None):
    sha = codemap.head(repo)
    result, plan = scan_secrets.scan(repo, sha, box, fake, 60, 10, env=env or {})
    scan_secrets.record(box, sha, result, 10)
    return box.records[-1], plan


def test_a_secret_in_history_is_found_and_a_clean_fixture_records_clean(repo):
    box, fake = Box(), FakeGitleaks()
    clean, _ = _run(repo, box, fake)
    assert clean["result"] == "complete" and clean["findings"] == []
    assert clean["scanned_sha"] == codemap.head(repo) and clean["category"] == "secrets"
    assert clean["path"] == "." and clean["scanner_id"] == "gitleaks"
    assert clean["scan_state"]["last_commit"] == codemap.head(repo)

    _commit(repo, "creds.txt", f"key = {SECRET}\n", "oops")
    _commit(repo, "creds.txt", "key = gone\n", "remove it")  # gone from the tree, kept in history
    rec, _ = _run(repo, box, fake)
    assert rec["result"] == "complete"
    assert [f["path"] for f in rec["findings"]] == ["creds.txt"]
    assert rec["findings"][0]["summary"].startswith("history: aws-access-token")
    assert rec["findings"][0]["severity"] == "high"


def test_a_secret_in_the_working_tree_is_found(repo):
    _commit(repo, "creds.txt", f"key = {SECRET}\n", "oops")
    rec, _ = _run(repo, Box(), FakeGitleaks())
    kinds = sorted(f["summary"].split(":")[0] for f in rec["findings"])
    assert kinds == ["history", "working tree"]


def test_with_gitleaks_absent_it_records_tool_missing(repo, monkeypatch):
    monkeypatch.setattr(scan_secrets.shutil, "which", lambda b: None)
    box, fake = Box(), FakeGitleaks()
    rec, _ = _run(repo, box, fake)
    assert rec["result"] == "tool_missing" and "findings" not in rec and "scan_state" not in rec
    assert fake.calls == []


def test_a_gitleaks_that_vanishes_mid_run_is_tool_missing(repo):
    def gone(argv, cwd, timeout):
        raise FileNotFoundError(argv[0])
    rec, _ = _run(repo, Box(), gone)
    assert rec["result"] == "tool_missing"


def test_a_second_run_reads_only_the_commits_added_since_the_first(repo):
    box, fake = Box(), FakeGitleaks()
    first = codemap.head(repo)
    _, plan = _run(repo, box, fake)
    assert plan.mode == "full" and fake.log_opts == [first]
    _commit(repo, "b.txt", "two\n", "c2")
    head = _commit(repo, "c.txt", "three\n", "c3")
    rec, plan = _run(repo, box, fake)
    assert plan.mode == "since"
    assert fake.log_opts[-1] == f"{first}..{head}"
    assert "2 commit(s) read" in rec["note"]


def test_an_incremental_run_keeps_the_history_findings_of_the_last_complete_run(repo):
    box, fake = Box(), FakeGitleaks()
    _commit(repo, "creds.txt", f"key = {SECRET}\n", "oops")
    _commit(repo, "creds.txt", "key = gone\n", "remove it")
    _run(repo, box, fake)
    _commit(repo, "b.txt", "two\n", "c2")
    rec, plan = _run(repo, box, fake)
    assert plan.mode == "since"
    assert [f["path"] for f in rec["findings"]] == ["creds.txt"]  # not read again, still held


def test_a_run_at_the_commit_already_scanned_reads_no_history(repo):
    box, fake = Box(), FakeGitleaks()
    _run(repo, box, fake)
    rec, plan = _run(repo, box, fake)
    assert plan.mode == "none" and len(fake.log_opts) == 1
    assert rec["result"] == "complete"


def test_a_rules_change_reads_the_full_history(repo):
    box, fake = Box(), FakeGitleaks()
    _run(repo, box, fake)
    head = _commit(repo, ".gitleaks.toml", "[extend]\nuseDefault = true\n", "rules")
    _, plan = _run(repo, box, fake)
    assert plan.mode == "full" and "rules hash changed" in plan.reason
    assert fake.log_opts[-1] == head


def test_a_rules_file_named_by_gitleaks_config_is_part_of_the_hash(repo, tmp_path_factory):
    cfg = tmp_path_factory.mktemp("cfg") / "rules.toml"
    cfg.write_text("a")
    one = scan_secrets.rules_hash(repo, {"GITLEAKS_CONFIG": str(cfg)})
    cfg.write_text("b")
    assert scan_secrets.rules_hash(repo, {"GITLEAKS_CONFIG": str(cfg)}) != one
    assert scan_secrets.rules_hash(repo, {}) != one


def test_a_tool_version_change_reads_the_full_history(repo):
    box = Box()
    _run(repo, box, FakeGitleaks("8.21.2"))
    _commit(repo, "b.txt", "two\n", "c2")
    _, plan = _run(repo, box, FakeGitleaks("8.22.0"))
    assert plan.mode == "full" and "version changed" in plan.reason


def test_a_lost_scan_state_reads_the_full_history(repo):
    box, fake = Box(), FakeGitleaks()
    _run(repo, box, fake)
    box.lose_state = True
    head = _commit(repo, "b.txt", "two\n", "c2")
    _, plan = _run(repo, box, fake)
    assert plan.mode == "full" and fake.log_opts[-1] == head


def test_an_unreadable_scan_state_reads_the_full_history(repo):
    box, fake = Box(), FakeGitleaks()
    _run(repo, box, fake)
    box.records[-1]["scan_state"] = "not an object"
    _commit(repo, "b.txt", "two\n", "c2")
    _, plan = _run(repo, box, fake)
    assert plan.mode == "full"


def test_a_rewritten_history_reads_the_full_history(repo):
    box, fake = Box(), FakeGitleaks()
    base = codemap.head(repo)
    _commit(repo, "b.txt", "two\n", "c2")
    _run(repo, box, fake)
    _git(repo, "reset", "--hard", base)
    head = _commit(repo, "c.txt", "three\n", "c3 rewritten")
    _, plan = _run(repo, box, fake)
    assert plan.mode == "full" and "rewritten" in plan.reason
    assert fake.log_opts[-1] == head


def test_a_run_after_a_merge_finds_a_secret_in_a_commit_the_merge_brought_in(repo):
    box, fake = Box(), FakeGitleaks()
    fork = codemap.head(repo)
    _git(repo, "checkout", "-b", "side")
    _commit(repo, "side.txt", f"key = {SECRET}\n", "secret on a side branch")
    _commit(repo, "side.txt", "key = gone\n", "removed on the side branch")
    _git(repo, "checkout", "main")
    _commit(repo, "b.txt", "two\n", "c2 on main")
    _run(repo, box, fake)  # main only: the side branch is not reachable yet
    assert box.records[-1]["findings"] == []
    _git(repo, "merge", "--no-ff", "-m", "merge side", "side")
    rec, plan = _run(repo, box, fake)
    assert plan.mode == "since" and fake.log_opts[-1].split("..")[0] != fork
    assert [f["path"] for f in rec["findings"]] == ["side.txt"]
    assert rec["findings"][0]["summary"].startswith("history: ")


@pytest.mark.parametrize("report", ["not json", json.dumps({"leaks": []}),
                                    json.dumps([{"File": "a.txt"}])])
def test_a_report_that_cannot_be_parsed_records_incomplete(repo, report):
    box, fake = Box(), FakeGitleaks()
    fake.report_text = report
    rec, _ = _run(repo, box, fake)
    assert rec["result"] == "incomplete" and "scan_state" not in rec
    assert rec["findings"] and "gitleaks did not finish" in rec["findings"][0]["summary"]


def test_an_unparseable_version_records_incomplete(repo):
    def run(argv, cwd, timeout):
        return 0, "who knows", ""
    rec, _ = _run(repo, Box(), run)
    assert rec["result"] == "incomplete"


def test_an_incomplete_run_stores_no_state_so_the_next_reads_from_the_last_complete(repo):
    box, fake = Box(), FakeGitleaks()
    first = codemap.head(repo)
    _run(repo, box, fake)
    _commit(repo, "b.txt", "two\n", "c2")
    fake.fail = "git"
    assert _run(repo, box, fake)[0]["result"] == "incomplete"
    fake.fail = None
    head = _commit(repo, "c.txt", "three\n", "c3")
    _, plan = _run(repo, box, fake)
    assert plan.mode == "since" and fake.log_opts[-1] == f"{first}..{head}"


def test_a_timeout_records_incomplete(repo):
    def run(argv, cwd, timeout):
        raise subprocess.TimeoutExpired(argv, timeout)
    rec, _ = _run(repo, Box(), run)
    assert rec["result"] == "incomplete" and "timed out" in rec["note"]


def test_no_secret_value_reaches_a_record_a_line_or_an_error(repo):
    _commit(repo, "creds.txt", f"key = {SECRET}\n", "oops")
    box, fake = Box(), FakeGitleaks()
    _run(repo, box, fake)  # found
    assert box.records[-1]["findings"]
    assert all("--redact" in c for c in fake.calls if c[1] in ("dir", "git"))
    fake.fail = "dir"  # the tool's stderr names the value: it must not be quoted
    _run(repo, box, fake)
    assert box.records[-1]["result"] == "incomplete"
    assert SECRET not in json.dumps(box.records)


def test_gban_scan_runs_gitleaks_once_at_the_repo_cell_when_secrets_is_due(repo, monkeypatch):
    _commit(repo, "creds.txt", f"key = {SECRET}\n", "oops")
    lines: list[str] = []

    class Srv(Box):
        def __call__(self, tool, args, timeout=None):
            if tool == "get_context":
                return {"project_id": "p", "repo_url": None}
            if tool == "scans_due":
                return {"due": [{"component": "repo", "path": ".", "category": "secrets"}]}
            if tool == "scan_status" and args.get("scanner_id") != "gitleaks":
                return {"scans": []}
            return super().__call__(tool, args, timeout)

    srv, fake = Srv(), FakeGitleaks()
    counts = scan.run_scan(repo, codemap.head(repo), srv, run=fake, out=lines.append)
    assert [r["scanner_id"] for r in srv.records] == ["gitleaks"]
    assert srv.records[0]["result"] == "complete" and srv.records[0]["findings"]
    assert counts["recorded"] == 1
    assert SECRET not in "\n".join(lines)


def test_gban_scan_does_not_run_gitleaks_when_secrets_is_not_due(repo):
    class Srv(Box):
        def __call__(self, tool, args, timeout=None):
            if tool == "get_context":
                return {"project_id": "p", "repo_url": None}
            if tool == "scans_due":
                return {"due": [{"component": "repo", "path": ".", "category": "branch_protection"}]}
            return super().__call__(tool, args, timeout)

    srv, fake = Srv(), FakeGitleaks()
    scan.run_scan(repo, codemap.head(repo), srv, run=fake)
    assert srv.records == [] and fake.calls == []
