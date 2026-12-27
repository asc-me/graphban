"""`gban scan` (GRPH-1827): faked tool runs, fake server."""
from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
from pathlib import Path

import pytest

from gban import codemap, config, scan
from gban.cli import main
from gban.client import TIMEOUT, Client, TimedOut
from test_codemap import _git


def _repo(tmp_path: Path) -> Path:
    (tmp_path / "pkg").mkdir()
    (tmp_path / "pkg/a.py").write_text("x = 1\n")
    (tmp_path / "pkg/pyproject.toml").write_text("[project]\nname='p'\n")
    _git(tmp_path, "init", "-b", "main")
    _git(tmp_path, "add", "-A")
    _git(tmp_path, "commit", "-m", "init")
    return tmp_path


class Server:
    def __init__(self, paths=("pkg/",), refuse=(), repo_url=None, empty_reason=None,
                 categories=("security", "deadcode", "refactor")):
        self.paths = paths
        self.categories = categories  # the due categories scans_due names at every path
        self.empty_reason = empty_reason
        self.repo_url = repo_url  # the project's, as get_context reports it (GRPH-2167)
        self.refuse = set(refuse)  # scanner ids whose record the server refuses
        self.records: list[dict] = []
        self.timeouts: list[tuple] = []
        self.due_timeouts = 0
        self.current: list[dict] = []  # rows scan_status reports as the cell's current rows

    def __call__(self, tool, args, timeout=None):
        self.timeouts.append((tool, timeout))
        if tool == "get_context":
            return {"project_id": "agentledger", "repo_url": self.repo_url}
        if tool == "list_projects":
            return {"results": [{"id": "agentledger", "name": "Agent Ledger"}]}
        if tool == "scans_due":
            if self.due_timeouts:
                self.due_timeouts -= 1
                raise TimedOut("could not reach: timed out", 120.0)
            return {"due": [{"component": "pkg", "path": p, "category": c}
                            for p in self.paths for c in self.categories],
                    "empty_reason": self.empty_reason}
        if tool == "scan_status":
            return {"scans": [{"path": args["path"], "current": True, "scan_id": f"cs_{r['scanner_id']}",
                               **r} for r in self.current]}
        assert tool == "record_scan"
        # Same rule as backend/app/services/scans.py _EMPTY_INCOMPLETE.
        if args["result"] == "incomplete" and not args.get("findings"):
            raise codemap.MapError("record_scan: result 'incomplete' requires findings; nothing was stored")
        if args["scanner_id"] in self.refuse:
            raise codemap.MapError("record_scan: refused")
        self.records.append(args)
        return {}


def _installed(monkeypatch, names):
    monkeypatch.setattr(scan.shutil, "which", lambda b: f"/bin/{b}" if b in names else None)


def _runner(outputs):
    def run(argv, cwd, timeout):
        val = outputs[argv[0]]
        if isinstance(val, BaseException):
            raise val
        return val
    return run


def _by(server):
    return {r["scanner_id"]: r for r in server.records}


def test_records_findings_at_sha_with_category(tmp_path, monkeypatch):
    repo = _repo(tmp_path)
    _installed(monkeypatch, {"vulture", "pip-audit", "bandit", "radon"})
    srv = Server()
    run = _runner({
        "vulture": (3, "a.py:1: unused function 'f' (90% confidence)\n", ""),
        "pip-audit": (0, json.dumps({"dependencies": []}), ""),
        "bandit": (0, json.dumps({"results": []}), ""),
        "radon": (0, "{}", ""),
    })
    sha = codemap.head(repo)
    counts = scan.run_scan(repo, sha, srv, run=run)
    rec = _by(srv)
    assert counts["recorded"] == 4 and counts["sha"] == sha
    assert rec["vulture"]["category"] == "deadcode" and rec["vulture"]["scanned_sha"] == sha
    assert rec["vulture"]["result"] == "complete" and len(rec["vulture"]["findings"]) == 1
    assert rec["radon"]["category"] == "refactor"
    assert rec["bandit"]["category"] == "security" and rec["bandit"]["path"] == "pkg/"


def test_zero_findings_complete_is_clean(tmp_path, monkeypatch):
    repo = _repo(tmp_path)
    _installed(monkeypatch, {"vulture"})
    srv = Server()
    scan.run_scan(repo, codemap.head(repo), srv, run=_runner({"vulture": (0, "", "")}))
    r = _by(srv)["vulture"]
    assert r["result"] == "complete" and r["findings"] == []


def test_missing_tool_is_tool_missing_never_clean(tmp_path, monkeypatch):
    repo = _repo(tmp_path)
    _installed(monkeypatch, set())
    srv = Server()
    counts = scan.run_scan(repo, codemap.head(repo), srv, run=_runner({}))
    assert counts["tool_missing"] == counts["recorded"] > 0
    assert all(r["result"] == "tool_missing" for r in srv.records)
    assert not any(r["result"] == "complete" for r in srv.records)  # sabotage: clean-as-missing fails here


def test_crash_and_timeout_are_incomplete(tmp_path, monkeypatch):
    repo = _repo(tmp_path)
    _installed(monkeypatch, {"vulture", "radon", "bandit"})
    srv = Server()
    run = _runner({
        "vulture": (2, "", "boom"),
        "radon": subprocess.TimeoutExpired("radon", 1),
        "bandit": (0, "not json", ""),
    })
    counts = scan.run_scan(repo, codemap.head(repo), srv, run=run)
    rec = _by(srv)
    assert {rec[k]["result"] for k in ("vulture", "radon", "bandit")} == {"incomplete"}
    assert counts["incomplete"] == 3 and counts["failed"] == 0
    for k in ("vulture", "radon", "bandit"):
        assert rec[k]["findings"] and k in rec[k]["findings"][0]["summary"]
        assert rec[k]["note"] in rec[k]["findings"][0]["summary"]


def test_refused_row_is_counted_and_the_run_carries_on(tmp_path, monkeypatch):
    repo = _repo(tmp_path)
    _installed(monkeypatch, {"vulture", "radon", "bandit"})
    srv = Server(refuse={"bandit"})
    run = _runner({"vulture": (0, "", ""), "radon": (0, "{}", ""), "bandit": (0, '{"results": []}', "")})
    lines = []
    counts = scan.run_scan(repo, codemap.head(repo), srv, run=run, out=lines.append)
    assert counts["failed"] == 1 and counts["recorded"] == 3
    assert {r["scanner_id"] for r in srv.records} == {"vulture", "radon", "pip-audit"}
    assert any("bandit" in ln and "failed" in ln for ln in lines)


def test_later_failure_does_not_unrecord_earlier(tmp_path, monkeypatch):
    repo = _repo(tmp_path)
    _installed(monkeypatch, {"vulture", "radon"})
    srv = Server()
    run = _runner({"vulture": (0, "", ""), "radon": (9, "", "x")})
    scan.run_scan(repo, codemap.head(repo), srv, run=run)
    assert _by(srv)["vulture"]["result"] == "complete"
    assert _by(srv)["radon"]["result"] == "incomplete"


def test_knip_rollup_and_missing_without_node_modules(tmp_path):
    out = json.dumps({"issues": [{"file": "a.ts", "exports": [{"name": "a"}, {"name": "b"}], "types": [{"name": "T"}]}]})
    found = scan.parse_knip(out, 1)
    kinds = {f.get("kind"): f.get("count") for f in found}
    assert kinds == {"unused_export": 2, "unused_type": 1}
    sc = next(s for s in scan.SCANNERS if s.id == "knip")
    assert scan.resolve_argv(sc, tmp_path) is None


def test_worktree_removed_after_failure(tmp_path, monkeypatch):
    repo = _repo(tmp_path)
    _installed(monkeypatch, {"vulture"})
    seen = []

    def run(argv, cwd, timeout):
        seen.append(cwd)
        raise RuntimeError("fatal")

    with pytest.raises(RuntimeError):
        scan.run_scan(repo, codemap.head(repo), Server(), run=run)
    assert seen and not seen[0].exists()
    listing = subprocess.run(["git", "-C", str(repo), "worktree", "list"], capture_output=True, text=True).stdout
    assert len(listing.strip().splitlines()) == 1


def test_dry_run_records_nothing(tmp_path, monkeypatch, capsys):
    repo = _repo(tmp_path)
    _installed(monkeypatch, {"vulture"})
    srv = Server()

    def run(*a):
        raise AssertionError("dry run must not execute scanners")

    counts = scan.run_scan(repo, codemap.head(repo), srv, dry_run=True, run=run)
    assert srv.records == [] and counts["dry_run"]
    out = capsys.readouterr().out
    assert "vulture\tinstalled" in out and "radon\tnot installed" in out


@pytest.mark.parametrize("dry_run", [False, True])
def test_cli_empty_plan_names_reason_and_exits_nonzero(tmp_path, monkeypatch, capsys, dry_run):
    """GRPH-2168: scans_due naming no components is not success; say the server's reason."""
    repo = _repo(tmp_path)
    _installed(monkeypatch, {"vulture"})
    srv = Server(paths=(), empty_reason="unmapped")
    monkeypatch.setenv(config.URL_ENV, "http://example.invalid")
    monkeypatch.setenv("GBFLEET_API_KEY", "k")
    monkeypatch.setattr(codemap, "mcp_caller", lambda client, project: srv)
    argv = ["--project", "p", "scan", "--sha", codemap.head(repo), "--repo", str(repo)]
    argv += ["--dry-run"] if dry_run else []
    assert main(argv) != 0
    out, err = capsys.readouterr()
    assert "planned nothing" in err and "no stack record" in err and "(unmapped)" in err
    assert "recorded" not in out and srv.records == []


def test_run_scan_empty_plan_without_reason(tmp_path, monkeypatch):
    repo = _repo(tmp_path)
    counts = scan.run_scan(repo, codemap.head(repo), Server(paths=()))
    assert counts["empty_reason"] == "" and counts["recorded"] == 0
    assert "no reason" in scan.empty_reason_words(counts["empty_reason"])


def test_cli_summary_line(tmp_path, monkeypatch, capsys):
    repo = _repo(tmp_path)
    _installed(monkeypatch, set())
    srv = Server()
    monkeypatch.setenv(config.URL_ENV, "http://example.invalid")
    monkeypatch.setenv("GBFLEET_API_KEY", "k")
    monkeypatch.setattr(codemap, "mcp_caller", lambda client, project: srv)
    assert main(["--project", "p", "scan", "--sha", codemap.head(repo), "--repo", str(repo)]) == 0
    assert "4 tool_missing, 0 incomplete, 0 failed at " in capsys.readouterr().out
    assert os.environ["GBFLEET_API_KEY"] == "k"


def _pip_audit():
    return next(s for s in scan.SCANNERS if s.id == "pip-audit")


def test_pip_audit_argv_audits_the_component_not_gbans_env(tmp_path, monkeypatch):
    _installed(monkeypatch, {"pip-audit", "uv"})
    plain = tmp_path / "plain"
    plain.mkdir()
    (plain / "pyproject.toml").write_text("[project]\nname='p'\n")
    argv = scan.resolve_argv(_pip_audit(), plain)
    assert argv[0] == "pip-audit" and argv[-1] == "."  # local-project mode, never bare

    locked = tmp_path / "locked"
    locked.mkdir()
    (locked / "pyproject.toml").write_text("[project]\nname='p'\n")
    (locked / "uv.lock").write_text("version = 1\n")
    argv = scan.resolve_argv(_pip_audit(), locked)
    assert argv[-4:-1] == ["--disable-pip", "--no-deps", "-r"] and "." not in argv

    _installed(monkeypatch, {"pip-audit"})  # uv.lock but no uv: cannot audit the lockfile
    assert scan.resolve_argv(_pip_audit(), locked) is None


def test_pip_audit_uv_lock_runs_export_then_audits_it(tmp_path, monkeypatch):
    _installed(monkeypatch, {"pip-audit", "uv"})
    comp = tmp_path / "c"
    comp.mkdir()
    (comp / "uv.lock").write_text("version = 1\n")
    calls = []

    def run(argv, cwd, timeout):
        calls.append(argv)
        if argv[0] == "uv":
            Path(argv[argv.index("-o") + 1]).write_text("requests==2.0\n")
            return 0, "", ""
        reqs = argv[argv.index("-r") + 1]
        assert Path(reqs).read_text() == "requests==2.0\n"
        return 0, json.dumps({"dependencies": []}), ""

    status, out = scan.execute(_pip_audit(), comp, run, 5)
    assert status == "complete" and out.findings == []
    assert calls[0][:3] == ["uv", "export", "--frozen"] and "--no-emit-project" in calls[0]
    assert calls[1][0] == "pip-audit"


def test_pip_audit_failed_export_is_incomplete_not_clean(tmp_path, monkeypatch):
    _installed(monkeypatch, {"pip-audit", "uv"})
    comp = tmp_path / "c"
    comp.mkdir()
    (comp / "uv.lock").write_text("version = 1\n")
    status, out = scan.execute(_pip_audit(), comp, _runner({"uv": (2, "", "lock stale")}), 5)
    assert status == "incomplete" and "uv export failed" in out.note


def test_pnpm_audit_uses_ci_scanner_id():
    assert any(s.id == "npm-audit" and s.category == "security" for s in scan.SCANNERS)


def test_server_calls_use_long_timeouts(tmp_path, monkeypatch):
    repo = _repo(tmp_path)
    _installed(monkeypatch, {"vulture"})
    srv = Server()
    scan.run_scan(repo, codemap.head(repo), srv, run=_runner({"vulture": (0, "", "")}))
    due = [t for tool, t in srv.timeouts if tool == "scans_due"]
    assert due and all(t >= 120 for t in due)
    assert all(t is not None for _, t in srv.timeouts)


def test_scans_due_timeout_is_retried_once(tmp_path, monkeypatch):
    repo = _repo(tmp_path)
    _installed(monkeypatch, {"vulture"})
    srv = Server()
    srv.due_timeouts = 1
    counts = scan.run_scan(repo, codemap.head(repo), srv, run=_runner({"vulture": (0, "", "")}))
    assert counts["recorded"] > 0 and srv.records
    assert [t for t, _ in srv.timeouts].count("scans_due") == 2


def test_two_scans_due_timeouts_fail_naming_the_call(tmp_path, monkeypatch):
    repo = _repo(tmp_path)
    srv = Server()
    srv.due_timeouts = 2
    with pytest.raises(scan.ScanError, match=r"scans_due timed out after 120s"):
        scan.run_scan(repo, codemap.head(repo), srv)
    assert srv.records == []


def test_client_default_timeout_is_30_and_override_is_per_call(monkeypatch):
    seen = []

    class R:
        status = 200
        def read(self): return b"{}"
        def __enter__(self): return self
        def __exit__(self, *a): return False

    def fake(request, timeout):
        seen.append(timeout)
        return R()

    monkeypatch.setattr("gban.client.urllib.request.urlopen", fake)
    c = Client("http://x")
    c.call("GET", "/a")
    c.call("GET", "/b", timeout=120.0)
    c.call("GET", "/c")
    assert TIMEOUT == 30.0 and seen == [30.0, 120.0, 30.0]


def _js_repo(tmp_path: Path) -> Path:
    (tmp_path / "web").mkdir()
    (tmp_path / "web/package.json").write_text("{}\n")
    (tmp_path / "web/a.ts").write_text("export const x = 1\n")
    _git(tmp_path, "init", "-b", "main")
    _git(tmp_path, "add", "-A")
    _git(tmp_path, "commit", "-m", "init")
    return tmp_path


_LIZARD_HIT = '"30","12","200","2","35","big@5-40@./src/a.ts","./src/a.ts","big","big(a)","5","40"\n'
_LIZARD_LOW = '"3","2","20","0","3","ok@1-3@./src/a.ts","./src/a.ts","ok","ok()","1","3"\n'


def _js_scan(tmp_path, monkeypatch, installed, outputs):
    repo = _js_repo(tmp_path)
    _installed(monkeypatch, installed)
    srv = Server(paths=("web/",))
    scan.run_scan(repo, codemap.head(repo), srv, run=_runner(outputs))
    return srv


def test_js_component_gets_complexity_finding(tmp_path, monkeypatch):
    srv = _js_scan(tmp_path, monkeypatch, {"lizard"}, {"lizard": (0, _LIZARD_HIT + _LIZARD_LOW, "")})
    r = _by(srv)["complexity"]
    assert r["category"] == "refactor" and r["path"] == "web/" and r["result"] == "complete"
    assert len(r["findings"]) == 1 and r["findings"][0]["path"] == "./src/a.ts:5"


def test_js_complexity_no_findings_is_clean(tmp_path, monkeypatch):
    srv = _js_scan(tmp_path, monkeypatch, {"lizard"}, {"lizard": (0, _LIZARD_LOW, "")})
    r = _by(srv)["complexity"]
    assert r["result"] == "complete" and r["findings"] == []


def test_js_complexity_missing_lizard_is_tool_missing(tmp_path, monkeypatch):
    srv = _js_scan(tmp_path, monkeypatch, set(), {})
    assert _by(srv)["complexity"]["result"] == "tool_missing"


@pytest.mark.parametrize("res", [(2, "", "boom"), (0, "garbage not csv\n", "")])
def test_js_complexity_bad_run_is_incomplete(tmp_path, monkeypatch, res):
    srv = _js_scan(tmp_path, monkeypatch, {"lizard"}, {"lizard": res})
    assert _by(srv)["complexity"]["result"] == "incomplete"


def test_dry_run_lists_complexity(tmp_path, monkeypatch, capsys):
    repo = _js_repo(tmp_path)
    _installed(monkeypatch, set())
    scan.run_scan(repo, codemap.head(repo), Server(paths=("web/",)), dry_run=True)
    assert "complexity\tnot installed" in capsys.readouterr().out


def _manifestless(tmp_path, files):
    comp = tmp_path / "c"
    comp.mkdir()
    for name in files:
        (comp / name).write_text("x\n")
    return tmp_path


def test_manifestless_python_plans_bandit_not_pip_audit(tmp_path):
    root = _manifestless(tmp_path, ["a.py"])
    ids = {r["scanner"].id for r in scan.plan(root, [{"path": "c"}])}
    assert "bandit" in ids and "pip-audit" not in ids


def test_requirements_python_still_plans_pip_audit(tmp_path):
    root = _manifestless(tmp_path, ["a.py", "requirements.txt"])
    ids = {r["scanner"].id for r in scan.plan(root, [{"path": "c"}])}
    assert {"bandit", "pip-audit"} <= ids


_NPM_HIT = json.dumps({"vulnerabilities": {"left-pad": {
    "name": "left-pad", "severity": "high", "isDirect": True, "via": [{"title": "Bad thing"}],
    "fixAvailable": {"name": "left-pad", "version": "1.3.0"}}}})


def _npm_kinds(tmp_path, files):
    return scan.component_kinds(_manifestless(tmp_path, files), "c")


def test_package_lock_component_plans_npm_audit(tmp_path):
    root = _manifestless(tmp_path, ["package.json", "package-lock.json"])
    rows = [r for r in scan.plan(root, [{"path": "c"}]) if r["scanner"].id == "npm-audit"]
    assert len(rows) == 1 and rows[0]["scanner"].binary == "npm"


def test_pnpm_lock_component_has_no_second_npm_audit(tmp_path):
    root = _manifestless(tmp_path, ["package.json", "package-lock.json", "pnpm-lock.yaml"])
    rows = [r for r in scan.plan(root, [{"path": "c"}]) if r["scanner"].id == "npm-audit"]
    assert len(rows) == 1 and rows[0]["scanner"].binary == "pnpm"


def _npm(tmp_path):
    return next(s for s in scan.SCANNERS if s.id == "npm-audit" and s.kind == "npm")


def test_npm_audit_one_advisory_is_one_finding(tmp_path, monkeypatch):
    _installed(monkeypatch, {"npm"})
    status, out = scan.execute(_npm(tmp_path), tmp_path, _runner({"npm": (1, _NPM_HIT, "")}), 5)
    assert status == "complete" and len(out.findings) == 1
    f = out.findings[0]
    assert "left-pad" in f["summary"] and f["severity"] == "high"
    assert f["dependency"] == "direct" and f["fixed_version"] == "1.3.0"


def test_npm_audit_dependency_is_direct_or_transitive(tmp_path):
    # record_scan refuses any other `dependency` value, so a package name there loses the finding.
    out = json.dumps({"vulnerabilities": {"minimist": {
        "name": "minimist", "severity": "moderate", "isDirect": False, "via": ["mkdirp"],
        "fixAvailable": {"name": "mkdirp", "version": "1.0.4", "isSemVerMajor": True}}}})
    (f,) = scan.parse_npm_audit(out, 1)
    assert f["dependency"] == "transitive"
    assert "fixed_version" not in f  # 1.0.4 is mkdirp's version, not minimist's


def test_npm_audit_zero_vulns_is_complete_clean(tmp_path, monkeypatch):
    _installed(monkeypatch, {"npm"})
    status, out = scan.execute(_npm(tmp_path), tmp_path,
                               _runner({"npm": (0, json.dumps({"vulnerabilities": {}}), "")}), 5)
    assert status == "complete" and out.findings == []


def test_npm_audit_missing_and_bad_runs(tmp_path, monkeypatch):
    _installed(monkeypatch, set())
    assert scan.execute(_npm(tmp_path), tmp_path, _runner({}), 5)[0] == "tool_missing"
    _installed(monkeypatch, {"npm"})
    assert scan.execute(_npm(tmp_path), tmp_path, _runner({"npm": (2, "", "boom")}), 5)[0] == "incomplete"
    assert scan.execute(_npm(tmp_path), tmp_path, _runner({"npm": (0, "not json", "")}), 5)[0] == "incomplete"


def _knip_repo(tmp_path: Path, with_modules: bool) -> Path:
    repo = _js_repo(tmp_path)
    if with_modules:
        bin_dir = repo / "web/node_modules/.bin"
        bin_dir.mkdir(parents=True)
        (bin_dir / "knip").write_text("#!/bin/sh\n")
    return repo


def _knip_dry(tmp_path, monkeypatch, with_modules):
    repo = _knip_repo(tmp_path, with_modules)
    _installed(monkeypatch, set())
    lines: list[str] = []
    scan.run_scan(repo, codemap.head(repo), Server(paths=("web/",)), dry_run=True, out=lines.append)
    return [ln for ln in lines if "\tknip\t" in ln]


def test_knip_installed_via_source_node_modules_link(tmp_path, monkeypatch):
    assert _knip_dry(tmp_path, monkeypatch, True) == ["web/\tknip\tinstalled"]


def test_knip_runs_with_linked_binary_and_source_node_modules_survives(tmp_path, monkeypatch):
    repo = _knip_repo(tmp_path, True)
    _installed(monkeypatch, set())
    srv = Server(paths=("web/",))
    calls = []

    def run(argv, cwd, timeout):
        calls.append(argv)
        return (0, json.dumps({"issues": []}), "")

    scan.run_scan(repo, codemap.head(repo), srv, run=run)
    knip_calls = [a for a in calls if Path(a[0]).as_posix().endswith(("node_modules/.bin/knip", "node_modules/.bin/knip.cmd"))]
    assert len(knip_calls) == 1 and "gban-scan-" in knip_calls[0][0]
    assert _by(srv)["knip"]["result"] == "complete"
    assert (repo / "web/node_modules/.bin/knip").exists()


def test_knip_tool_missing_without_any_node_modules(tmp_path, monkeypatch):
    assert _knip_dry(tmp_path, monkeypatch, False) == ["web/\tknip\tnot installed"]
    repo = _knip_repo(tmp_path / "x", False) if (tmp_path / "x").mkdir() is None else None
    srv = Server(paths=("web/",))
    _installed(monkeypatch, set())
    scan.run_scan(repo, codemap.head(repo), srv, run=_runner({}))
    assert _by(srv)["knip"]["result"] == "tool_missing"


def test_knip_bad_exit_code_is_incomplete(tmp_path, monkeypatch):
    repo = _knip_repo(tmp_path, True)
    _installed(monkeypatch, set())
    srv = Server(paths=("web/",))
    scan.run_scan(repo, codemap.head(repo), srv, run=lambda a, c, t: (2, "", "boom"))
    assert _by(srv)["knip"]["result"] == "incomplete"


def test_unplanned_scanner_with_a_current_row_is_retired(tmp_path, monkeypatch):
    repo = _repo(tmp_path)
    _installed(monkeypatch, {"bandit"})
    srv = Server()
    srv.current = [{"scanner_id": "npm-audit", "category": "security", "result": "incomplete"},
                   {"scanner_id": "bandit", "category": "security", "result": "complete"}]
    counts = scan.run_scan(repo, codemap.head(repo), srv, run=_runner({
        "bandit": (0, json.dumps({"results": []}), ""),
        "vulture": (0, "", ""), "radon": (0, "{}", "")}))
    retired = [r for r in srv.records if r["result"] == "retired"]
    # npm-audit does not apply to a Python component; bandit is planned and so kept.
    assert [r["scanner_id"] for r in retired] == ["npm-audit"]
    assert counts["retired"] == 1


def test_planned_scanner_that_failed_is_never_retired(tmp_path, monkeypatch):
    repo = _repo(tmp_path)
    _installed(monkeypatch, set())  # every planned scanner is tool_missing
    srv = Server()
    srv.current = [{"scanner_id": "bandit", "category": "security", "result": "tool_missing"}]
    counts = scan.run_scan(repo, codemap.head(repo), srv, run=_runner({}))
    assert counts["retired"] == 0
    assert not [r for r in srv.records if r["result"] == "retired"]


def test_another_producers_row_is_never_retired(tmp_path, monkeypatch):
    repo = _repo(tmp_path)
    _installed(monkeypatch, {"bandit"})
    srv = Server()
    srv.current = [{"scanner_id": "stubscan", "category": "stub", "result": "complete"},
                   {"scanner_id": "npm-audit", "category": "security", "result": "incomplete"}]
    scan.run_scan(repo, codemap.head(repo), srv, run=_runner({
        "bandit": (0, json.dumps({"results": []}), ""),
        "vulture": (0, "", ""), "radon": (0, "{}", "")}))
    retired = [r["scanner_id"] for r in srv.records if r["result"] == "retired"]
    assert retired == ["npm-audit"]


# GRPH-2165: a scanner that read nothing is never clean.

def _bandit_scan(tmp_path, monkeypatch, payload):
    repo = _repo(tmp_path)
    _installed(monkeypatch, {"bandit"})
    srv = Server()
    scan.run_scan(repo, codemap.head(repo), srv, run=_runner({"bandit": (0, json.dumps(payload), "")}))
    return _by(srv)["bandit"]


def test_bandit_parse_errors_are_incomplete_naming_files(tmp_path, monkeypatch):
    errors = [{"filename": f"./m{i}.py", "reason": "syntax error while parsing AST from file"}
              for i in range(5)]
    r = _bandit_scan(tmp_path, monkeypatch, {"errors": errors, "results": []})
    assert r["result"] == "incomplete"
    assert "5 file(s)" in r["note"] and "./m0.py" in r["note"] and "./m2.py" in r["note"]
    assert "./m4.py" not in r["note"] and "+2 more" in r["note"]


def test_bandit_no_errors_no_results_is_clean(tmp_path, monkeypatch):
    r = _bandit_scan(tmp_path, monkeypatch, {"errors": [], "results": []})
    assert r["result"] == "complete" and r["findings"] == []


@pytest.mark.parametrize("out", ["", "\n\n"])
def test_js_complexity_empty_output_is_incomplete(tmp_path, monkeypatch, out):
    srv = _js_scan(tmp_path, monkeypatch, {"lizard"}, {"lizard": (0, out, "")})
    r = _by(srv)["complexity"]
    assert r["result"] == "incomplete" and "no file was read" in r["note"]


# GRPH-2166: an ecosystem with no scanner for a category keeps that category from reading clean.

def _mixed_repo(tmp_path: Path, files: dict[str, str]) -> Path:
    (tmp_path / "pkg").mkdir()
    for name, text in files.items():
        (tmp_path / "pkg" / name).write_text(text)
    _git(tmp_path, "init", "-b", "main")
    _git(tmp_path, "add", "-A")
    _git(tmp_path, "commit", "-m", "init")
    return tmp_path


_CLEAN_PY = {"pip-audit": (0, json.dumps({"dependencies": []}), ""),
             "bandit": (0, json.dumps({"results": []}), ""),
             "vulture": (0, "", ""), "radon": (0, "{}", "")}


def _merged(records: list[dict]) -> dict[str, str]:
    """The server's category merge in miniature: any blocked or incomplete row wins over clean."""
    out: dict[str, str] = {}
    for r in records:
        cat, res = r["category"], r["result"]
        if res != "complete" or r.get("findings"):
            out[cat] = "not_clean"
        else:
            out.setdefault(cat, "clean")
    return out


def test_python_plus_yarn_component_security_is_not_clean(tmp_path, monkeypatch):
    repo = _mixed_repo(tmp_path, {"a.py": "x = 1\n", "pyproject.toml": "[project]\nname='p'\n",
                                  "yarn.lock": "# yarn\n"})
    _installed(monkeypatch, {"pip-audit", "bandit", "vulture", "radon"})
    srv = Server()
    counts = scan.run_scan(repo, codemap.head(repo), srv, run=_runner(_CLEAN_PY))
    gap = _by(srv)["ecosystem-gap-security"]
    assert gap["result"] == "tool_missing" and gap["category"] == "security"
    assert "yarn" in gap["note"]
    assert _by(srv)["bandit"]["result"] == "complete" and _by(srv)["pip-audit"]["result"] == "complete"
    merged = _merged(srv.records)
    assert merged["security"] == "not_clean"
    # yarn has no deadcode/refactor claim of its own: the Python scanners decide those.
    assert merged["deadcode"] == "clean" and merged["refactor"] == "clean"
    assert counts["tool_missing"] == 1


def test_dotnet_component_with_one_py_file_is_not_clean_for_scanners_that_did_not_run(tmp_path, monkeypatch):
    repo = _mixed_repo(tmp_path, {"app.csproj": "<Project/>\n", "Program.cs": "class P {}\n",
                                  "tool.py": "x = 1\n"})
    _installed(monkeypatch, {"bandit", "vulture", "radon"})
    srv = Server()
    scan.run_scan(repo, codemap.head(repo), srv, run=_runner(_CLEAN_PY))
    by = _by(srv)
    assert by["ecosystem-gap-deadcode"]["result"] == "tool_missing"
    assert "dotnet" in by["ecosystem-gap-deadcode"]["note"]
    assert by["semgrep"]["result"] == "tool_missing"
    assert by["complexity"]["result"] == "tool_missing"
    assert _merged(srv.records)["security"] == "not_clean"
    assert _merged(srv.records)["deadcode"] == "not_clean"


@pytest.mark.parametrize("marker", [
    "build.gradle", "build.gradle.kts", "settings.gradle", "settings.gradle.kts"])
def test_a_gradle_build_is_java_with_only_dead_code_uncovered(tmp_path, marker):
    # GRPH-2274: a Gradle build with no lockfile is a JVM component; semgrep and lizard cover it.
    root = _manifestless(tmp_path, [marker])
    assert scan.uncovered(root, "c") == {"deadcode": ["java"]}


def test_covered_js_ecosystems_have_no_gap(tmp_path):
    assert scan.uncovered(_manifestless(tmp_path, ["package.json", "pnpm-lock.yaml"]), "c") == {}


def test_package_lock_and_yarn_lock_is_covered_by_the_yarn_scanners(tmp_path):
    root = _manifestless(tmp_path, ["package.json", "package-lock.json", "yarn.lock"])
    assert scan.uncovered(root, "c") == {}


def test_pure_python_component_still_reads_clean(tmp_path, monkeypatch):
    repo = _repo(tmp_path)
    _installed(monkeypatch, {"pip-audit", "bandit", "vulture", "radon"})
    srv = Server()
    scan.run_scan(repo, codemap.head(repo), srv, run=_runner(_CLEAN_PY))
    assert not [r for r in srv.records if r["scanner_id"].startswith("ecosystem-gap-")]
    assert _merged(srv.records) == {"security": "clean", "deadcode": "clean", "refactor": "clean"}


def test_closed_gap_is_recorded_not_applicable_never_retired(tmp_path, monkeypatch):
    repo = _repo(tmp_path)
    _installed(monkeypatch, {"pip-audit", "bandit", "vulture", "radon"})
    srv = Server()
    srv.current = [{"scanner_id": "ecosystem-gap-security", "category": "security",
                    "result": "tool_missing"}]
    counts = scan.run_scan(repo, codemap.head(repo), srv, run=_runner(_CLEAN_PY))
    gap = _by(srv)["ecosystem-gap-security"]
    # The server refuses to retire a non-SCANNERS id; not_applicable neither blocks nor reads clean.
    assert gap["result"] == "not_applicable" and gap["scanned_sha"] == codemap.head(repo)
    assert counts["retired"] == 0


def test_open_gap_is_not_reset_by_the_retire_pass(tmp_path, monkeypatch):
    repo = _mixed_repo(tmp_path, {"a.py": "x = 1\n", "yarn.lock": "# yarn\n"})
    _installed(monkeypatch, {"bandit", "vulture", "radon"})
    srv = Server()
    srv.current = [{"scanner_id": "ecosystem-gap-security", "category": "security",
                    "result": "tool_missing"}]
    scan.run_scan(repo, codemap.head(repo), srv, run=_runner(_CLEAN_PY))
    rows = [r for r in srv.records if r["scanner_id"] == "ecosystem-gap-security"]
    assert [r["result"] for r in rows] == ["tool_missing"]


def test_dry_run_lists_gaps(tmp_path, monkeypatch, capsys):
    repo = _mixed_repo(tmp_path, {"a.py": "x = 1\n", "yarn.lock": "# yarn\n"})
    _installed(monkeypatch, set())
    srv = Server()
    scan.run_scan(repo, codemap.head(repo), srv, dry_run=True, out=print)
    assert "pkg/\tecosystem-gap-security\tno scanner for yarn" in capsys.readouterr().out
    assert not srv.records


# --- GRPH-2167: the repo scanned must be the project's ---------------------------------------

def _origin(repo: Path, url: str) -> Path:
    _git(repo, "remote", "add", "origin", url)
    return repo


def test_a_foreign_repo_is_refused_before_planning_naming_both(tmp_path):
    repo = _origin(_repo(tmp_path), "git@github.com:someone/basedrate.git")
    srv = Server(repo_url="github.com/asc-me/agentledger")
    with pytest.raises(scan.ScanError) as exc:
        scan.run_scan(repo, codemap.head(repo), srv, dry_run=True, out=lambda s: None)
    assert "github.com/someone/basedrate" in str(exc.value)
    assert "github.com/asc-me/agentledger" in str(exc.value)
    assert [t for t, _ in srv.timeouts] == ["get_context"]  # nothing planned, nothing recorded
    assert srv.records == []


def test_a_repo_with_no_origin_is_refused_when_the_project_names_one(tmp_path):
    repo = _repo(tmp_path)
    srv = Server(repo_url="github.com/asc-me/agentledger")
    with pytest.raises(scan.ScanError, match="no origin remote"):
        scan.run_scan(repo, codemap.head(repo), srv, dry_run=True, out=lambda s: None)
    assert "scans_due" not in [t for t, _ in srv.timeouts]


def test_the_projects_own_repo_matches_on_owner_name_across_remote_forms(tmp_path):
    repo = _origin(_repo(tmp_path), "git@github.com-work:Asc-Me/AgentLedger.git")
    srv = Server(repo_url="github.com/asc-me/agentledger")
    lines: list[str] = []
    counts = scan.run_scan(repo, codemap.head(repo), srv, dry_run=True, run=_runner({}),
                           out=lines.append)
    assert counts["dry_run"] and "scans_due" in [t for t, _ in srv.timeouts]
    assert not any("could not confirm" in ln or "anyway" in ln for ln in lines)


def test_a_named_project_scans_a_foreign_repo_with_a_note(tmp_path):
    repo = _origin(_repo(tmp_path), "https://github.com/someone/basedrate")
    srv = Server(repo_url="github.com/asc-me/agentledger")
    lines: list[str] = []
    counts = scan.run_scan(repo, codemap.head(repo), srv, dry_run=True, run=_runner({}),
                           out=lines.append, project_named=True)
    assert counts["dry_run"]
    assert any("scanning it anyway because --project was named" in ln for ln in lines)


def test_no_repo_url_proceeds_and_says_it_could_not_confirm(tmp_path):
    repo = _origin(_repo(tmp_path), "https://github.com/someone/basedrate")
    srv = Server(repo_url=None)
    lines: list[str] = []
    counts = scan.run_scan(repo, codemap.head(repo), srv, dry_run=True, run=_runner({}),
                           out=lines.append)
    assert counts["dry_run"] and "scans_due" in [t for t, _ in srv.timeouts]
    assert any("could not confirm" in ln and "no repo_url" in ln and "agentledger" in ln
               for ln in lines)


def _cli_env(monkeypatch, srv, home):
    monkeypatch.setenv(config.HOME_ENV, str(home))  # never this machine's session or default
    monkeypatch.setenv(config.URL_ENV, "http://example.invalid")
    monkeypatch.setenv("GBFLEET_API_KEY", "k")
    monkeypatch.delenv(config.PROJECT_ENV, raising=False)
    monkeypatch.setattr(codemap, "mcp_caller", lambda client, project: srv)


def test_cli_refuses_a_foreign_repo_without_project(tmp_path, monkeypatch, capsys):
    repo = _origin(_repo(tmp_path), "https://github.com/someone/basedrate")
    srv = Server(repo_url="github.com/asc-me/agentledger")
    _cli_env(monkeypatch, srv, tmp_path / "gbhome")
    assert main(["scan", "--dry-run", "--repo", str(repo)]) != 0
    err = capsys.readouterr().err
    assert "github.com/someone/basedrate" in err and "github.com/asc-me/agentledger" in err


def test_cli_with_project_named_scans_a_foreign_repo(tmp_path, monkeypatch, capsys):
    repo = _origin(_repo(tmp_path), "https://github.com/someone/basedrate")
    srv = Server(repo_url="github.com/asc-me/agentledger")
    _cli_env(monkeypatch, srv, tmp_path / "gbhome")
    assert main(["--project", "p", "scan", "--dry-run", "--sha", codemap.head(repo),
                 "--repo", str(repo)]) == 0
    assert "--project was named" in capsys.readouterr().out


# --- GRPH-2169: plan only the scanners whose category is due ---------------------------------

_ALL_PY = {"pip-audit", "bandit", "vulture", "radon"}


def _planned(tmp_path, monkeypatch, categories, capsys):
    repo = _repo(tmp_path)
    _installed(monkeypatch, _ALL_PY)
    srv = Server(categories=categories)
    counts = scan.run_scan(repo, codemap.head(repo), srv, dry_run=True, out=print)
    lines = [l for l in capsys.readouterr().out.splitlines() if l.startswith("pkg/\t")]
    return counts, sorted({l.split("\t")[1] for l in lines})


def test_only_tests_and_stub_due_plans_nothing(tmp_path, monkeypatch, capsys):
    counts, planned = _planned(tmp_path, monkeypatch, ("tests", "stub"), capsys)
    assert planned == []
    assert counts["empty_reason"] == scan.NOTHING_PRODUCED_DUE
    assert "tests, stub" in scan.empty_reason_words(counts["empty_reason"])


def test_only_security_due_plans_only_security_scanners(tmp_path, monkeypatch, capsys):
    counts, planned = _planned(tmp_path, monkeypatch, ("security", "tests", "stub"), capsys)
    assert planned == ["bandit", "pip-audit"]
    assert "empty_reason" not in counts


def test_due_categories_pick_their_scanners(tmp_path, monkeypatch, capsys):
    _, planned = _planned(tmp_path, monkeypatch, ("refactor", "coverage"), capsys)
    assert planned == ["radon"]


def test_unproducible_categories_never_make_a_component_due():
    srv_rows = [{"component": "a", "path": "a/", "category": c}
                for c in ("tests", "stub", "coverage", "work")]
    srv_rows.append({"component": "b", "path": "b/", "category": "deadcode"})
    comps = scan.components_from_server(lambda t, a, timeout=None: {"due": srv_rows}, "sha")
    assert [c["path"] for c in comps] == ["b/"]
    assert scan.due_categories(comps[0]) == {"deadcode"}


def test_a_row_without_category_is_due_for_every_scanner():
    comps = scan.components_from_server(
        lambda t, a, timeout=None: {"due": [{"component": "a", "path": "a/"}]}, "sha")
    assert scan.due_categories(comps[0]) == scan.PRODUCED_CATEGORIES


def test_a_current_category_runs_nothing_and_its_row_is_not_retired(tmp_path, monkeypatch):
    repo = _repo(tmp_path)
    _installed(monkeypatch, _ALL_PY)
    srv = Server(categories=("security",))
    srv.current = [{"scanner_id": "vulture", "category": "deadcode", "result": "complete"},
                   {"scanner_id": "radon", "category": "refactor", "result": "complete"}]
    ran = []

    def run(argv, cwd, timeout):
        ran.append(argv[0])
        return _CLEAN_PY[argv[0]]
    counts = scan.run_scan(repo, codemap.head(repo), srv, run=run)
    assert sorted(ran) == ["bandit", "pip-audit"]
    assert sorted(r["scanner_id"] for r in srv.records) == ["bandit", "pip-audit"]
    assert counts["retired"] == 0


def test_a_gap_in_a_current_category_is_neither_recorded_nor_reset(tmp_path, monkeypatch):
    repo = _mixed_repo(tmp_path, {"a.py": "x = 1\n", "yarn.lock": "# yarn\n"})
    _installed(monkeypatch, {"bandit", "vulture", "radon"})
    srv = Server(categories=("deadcode",))
    srv.current = [{"scanner_id": "ecosystem-gap-security", "category": "security",
                    "result": "tool_missing"}]
    scan.run_scan(repo, codemap.head(repo), srv, run=_runner(_CLEAN_PY))
    assert [r["scanner_id"] for r in srv.records] == ["vulture"]


# --- Go (GRPH-2186) ---------------------------------------------------------------------------

GO_FIXTURE = Path(__file__).parent / "fixtures" / "go"


def _go_repo(tmp_path: Path) -> Path:
    import shutil
    shutil.copytree(GO_FIXTURE, tmp_path / "pkg")
    _git(tmp_path, "init", "-b", "main")
    _git(tmp_path, "add", "-A")
    _git(tmp_path, "commit", "-m", "init")
    return tmp_path


_GO_TOOLS = {"osv-scanner", "semgrep", "lizard", "staticcheck"}
_GO_OSV_OUT = json.dumps({"results": [{"source": {"path": "go.mod", "type": "lockfile"}, "packages": [{
    "package": {"name": "github.com/google/uuid", "version": "1.6.0", "ecosystem": "Go"},
    "vulnerabilities": [
        {"id": "GHSA-c3h9-896r-86jm", "aliases": ["CVE-2021-3121"],
         "database_specific": {"severity": "HIGH"},
         "affected": [{"package": {"name": "github.com/google/uuid"},
                       "ranges": [{"events": [{"introduced": "0"}, {"fixed": "1.6.1"}]}]}]},
        {"id": "GO-2021-0053", "aliases": ["CVE-2021-3121", "GHSA-c3h9-896r-86jm"]}],
    "groups": [{"ids": ["GHSA-c3h9-896r-86jm", "GO-2021-0053"]}]}]}]})
_GO_SEMGREP_OUT = json.dumps({"results": [{
    "check_id": "go.lang.security.audit.x", "path": "main.go", "start": {"line": 3},
    "extra": {"message": "bad call", "severity": "ERROR"}}], "errors": []})
_GO_LIZARD_OUT = "1,1,5,0,1,\"main@3-3@main.go\",\"main.go\",\"main\",\"main()\",3,3\n"


def _go_outputs(**over):
    out = {"osv-scanner": (1, _GO_OSV_OUT, ""), "semgrep": (0, json.dumps({"results": [], "errors": []}), ""),
           "staticcheck": (0, "", ""), "lizard": (0, _GO_LIZARD_OUT, "")}
    out.update(over)
    return out


def test_go_dry_run_plans_osv_semgrep_lizard_and_no_gap(tmp_path, monkeypatch, capsys):
    repo = _go_repo(tmp_path)
    _installed(monkeypatch, _GO_TOOLS)
    scan.run_scan(repo, codemap.head(repo), Server(), dry_run=True)
    lines = capsys.readouterr().out
    for sid in ("osv-scanner", "semgrep", "complexity", "staticcheck"):
        assert f"pkg/\t{sid}\tinstalled" in lines or f"pkg\t{sid}\tinstalled" in lines
    assert "no scanner for" not in lines


def test_osv_findings_use_the_shared_dependency_shape(tmp_path, monkeypatch):
    repo = _go_repo(tmp_path)
    _installed(monkeypatch, _GO_TOOLS)
    srv = Server()
    scan.run_scan(repo, codemap.head(repo), srv, run=_runner(_go_outputs()))
    rec = _by(srv)["osv-scanner"]
    assert rec["result"] == "complete" and rec["category"] == "security"
    (f,) = rec["findings"]
    assert f["advisory_id"] == "GHSA-c3h9-896r-86jm"
    assert f["aliases"] == ["CVE-2021-3121", "GO-2021-0053"]
    assert (f["package"], f["installed_version"], f["fixed_version"]) == (
        "github.com/google/uuid", "1.6.0", "1.6.1")
    assert f["severity"] == "high" and f["tool"] == "osv-scanner"


def test_unreachable_advisory_database_is_incomplete_only_for_dependencies(tmp_path, monkeypatch):
    repo = _go_repo(tmp_path)
    _installed(monkeypatch, _GO_TOOLS)
    srv = Server()
    outs = _go_outputs(**{"osv-scanner": (127, "", "dial tcp: lookup api.osv.dev: no such host")})
    scan.run_scan(repo, codemap.head(repo), srv, run=_runner(outs))
    by = _by(srv)
    assert by["osv-scanner"]["result"] == "incomplete"
    assert by["osv-scanner"]["note"] == "advisory database unreachable"
    for sid in ("semgrep", "staticcheck", "complexity"):
        assert by[sid]["result"] == "complete"


def test_semgrep_finding_keeps_the_bandit_record_and_no_advisory_id(tmp_path, monkeypatch):
    repo = _go_repo(tmp_path)
    _installed(monkeypatch, _GO_TOOLS)
    srv = Server()
    scan.run_scan(repo, codemap.head(repo), srv,
                  run=_runner(_go_outputs(semgrep=(0, _GO_SEMGREP_OUT, ""))))
    (f,) = _by(srv)["semgrep"]["findings"]
    assert f["summary"] == "go.lang.security.audit.x: bad call"
    assert f["path"] == "main.go:3" and f["severity"] == "high"
    assert "advisory_id" not in f


def test_go_semgrep_absent_is_tool_missing_not_clean(tmp_path, monkeypatch):
    repo = _go_repo(tmp_path)
    _installed(monkeypatch, _GO_TOOLS - {"semgrep"})
    srv = Server()
    scan.run_scan(repo, codemap.head(repo), srv, run=_runner(_go_outputs()))
    by = _by(srv)
    assert by["semgrep"]["result"] == "tool_missing" and by["semgrep"]["category"] == "security"
    assert by["osv-scanner"]["result"] == "complete"


def test_staticcheck_unused_finding_and_missing_tool(tmp_path, monkeypatch):
    repo = _go_repo(tmp_path)
    # Real staticcheck shape: `-fail` defaults to all, so a finding's severity is "error".
    line = json.dumps({"code": "U1000", "severity": "error", "message": "func unused is unused",
                       "location": {"file": "main.go", "line": 5, "column": 6}})
    _installed(monkeypatch, _GO_TOOLS)
    srv = Server()
    scan.run_scan(repo, codemap.head(repo), srv,
                  run=_runner(_go_outputs(staticcheck=(1, line + "\n", ""))))
    (f,) = _by(srv)["staticcheck"]["findings"]
    assert f["summary"].startswith("U1000:") and f["path"] == "main.go:5"
    _installed(monkeypatch, _GO_TOOLS - {"staticcheck"})
    srv = Server()
    scan.run_scan(repo, codemap.head(repo), srv, run=_runner(_go_outputs()))
    assert _by(srv)["staticcheck"]["result"] == "tool_missing"


def test_go_lizard_empty_read_is_incomplete(tmp_path, monkeypatch):
    repo = _go_repo(tmp_path)
    _installed(monkeypatch, _GO_TOOLS)
    srv = Server()
    scan.run_scan(repo, codemap.head(repo), srv, run=_runner(_go_outputs(lizard=(0, "", ""))))
    assert _by(srv)["complexity"]["result"] == "incomplete"
# --- GRPH-2185: yarn scanners ----------------------------------------------------------------

FIXTURE = Path(__file__).parent / "fixtures" / "yarn"
YARN_COMP = "packages/web/"


def _yarn_repo(tmp_path: Path) -> Path:
    import shutil
    repo = tmp_path / "repo"
    shutil.copytree(FIXTURE, repo)
    (repo / "osv-scanner.json").unlink()  # the mocked tool output is not part of the repo
    _git(repo, "init", "-b", "main")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-m", "init")
    return repo


def _yarn_scan(tmp_path, monkeypatch, installed, outputs):
    repo = _yarn_repo(tmp_path)
    _installed(monkeypatch, installed)
    srv = Server(paths=(YARN_COMP,))
    scan.run_scan(repo, codemap.head(repo), srv, run=_runner(outputs))
    return srv


_YARN_TOOLS = {"osv-scanner", "semgrep", "lizard", "knip"}
_OSV_OUT = (FIXTURE / "osv-scanner.json").read_text()
_LIZARD_OK = _LIZARD_LOW
_SEMGREP_CLEAN = json.dumps({"results": [], "errors": []})


def test_yarn_dry_run_plans_osv_semgrep_lizard_and_names_no_gap(tmp_path, monkeypatch, capsys):
    repo = _yarn_repo(tmp_path)
    _installed(monkeypatch, set())
    scan.run_scan(repo, codemap.head(repo), Server(paths=(YARN_COMP,)), dry_run=True, out=print)
    out = capsys.readouterr().out
    for sid in ("osv-scanner", "semgrep", "complexity"):
        assert f"{YARN_COMP}\t{sid}\t" in out
    assert "ecosystem-gap" not in out  # yarn security is covered; deadcode/refactor by the JS tools


def test_yarn_component_without_lock_gets_no_yarn_scanners(tmp_path):
    root = _manifestless(tmp_path, ["package.json"])
    assert "yarn" not in scan.component_kinds(root, "c")


def test_osv_scanner_records_the_shared_finding_shape(tmp_path, monkeypatch):
    srv = _yarn_scan(tmp_path, monkeypatch, _YARN_TOOLS, {
        "osv-scanner": (1, _OSV_OUT, ""), "semgrep": (0, _SEMGREP_CLEAN, ""),
        "lizard": (0, _LIZARD_OK, "")})
    rec = _by(srv)["osv-scanner"]
    assert rec["category"] == "security" and rec["result"] == "complete"
    (f,) = rec["findings"]
    assert f["advisory_id"] == "GHSA-35jh-r3h4-6jhm" and f["aliases"] == ["CVE-2021-23337"]
    assert (f["package"], f["installed_version"], f["fixed_version"]) == ("lodash", "4.17.15", "4.17.21")
    assert f["severity"] == "high" and f["tool"] == "osv-scanner"


def test_osv_scanner_clean_run_is_complete_with_no_findings(tmp_path, monkeypatch):
    srv = _yarn_scan(tmp_path, monkeypatch, _YARN_TOOLS, {
        "osv-scanner": (0, '{"results": []}', ""), "semgrep": (0, _SEMGREP_CLEAN, ""),
        "lizard": (0, _LIZARD_OK, "")})
    rec = _by(srv)["osv-scanner"]
    assert rec["result"] == "complete" and rec["findings"] == []


def test_unreachable_advisory_database_is_incomplete_for_dependencies_only(tmp_path, monkeypatch):
    srv = _yarn_scan(tmp_path, monkeypatch, _YARN_TOOLS, {
        "osv-scanner": (127, "", "Get https://api.osv.dev/v1/querybatch: dial tcp: no such host"),
        "semgrep": (0, _SEMGREP_CLEAN, ""), "lizard": (0, _LIZARD_OK, "")})
    by = _by(srv)
    assert by["osv-scanner"]["result"] == "incomplete"
    assert by["osv-scanner"]["note"] == "advisory database unreachable"
    assert by["semgrep"]["result"] == "complete" and by["complexity"]["result"] == "complete"


def test_semgrep_absent_is_tool_missing_not_clean(tmp_path, monkeypatch):
    srv = _yarn_scan(tmp_path, monkeypatch, _YARN_TOOLS - {"semgrep"}, {
        "osv-scanner": (0, '{"results": []}', ""), "lizard": (0, _LIZARD_OK, "")})
    by = _by(srv)
    assert by["semgrep"]["result"] == "tool_missing" and by["semgrep"]["category"] == "security"
    assert "findings" not in by["semgrep"] or not by["semgrep"]["findings"]


def test_semgrep_finding_keeps_the_bandit_record_shape(tmp_path, monkeypatch):
    hit = json.dumps({"results": [{"check_id": "javascript.lang.eval", "path": "packages/web/index.ts",
                                   "start": {"line": 7}, "extra": {"message": "eval is unsafe",
                                                                     "severity": "ERROR"}}],
                      "errors": []})
    srv = _yarn_scan(tmp_path, monkeypatch, _YARN_TOOLS, {
        "osv-scanner": (0, '{"results": []}', ""), "semgrep": (0, hit, ""), "lizard": (0, _LIZARD_OK, "")})
    (f,) = _by(srv)["semgrep"]["findings"]
    assert f["summary"] == "javascript.lang.eval: eval is unsafe"
    assert f["path"] == "packages/web/index.ts:7" and f["severity"] == "high"
    assert "advisory_id" not in f  # a rule id is never an advisory id


def test_semgrep_scan_errors_are_incomplete(tmp_path, monkeypatch):
    bad = json.dumps({"results": [], "errors": [{"type": "ParseError"}]})
    srv = _yarn_scan(tmp_path, monkeypatch, _YARN_TOOLS, {
        "osv-scanner": (0, '{"results": []}', ""), "semgrep": (0, bad, ""), "lizard": (0, _LIZARD_OK, "")})
    assert _by(srv)["semgrep"]["result"] == "incomplete"


_SEMGREP_HIT = {"check_id": "java.lang.security.audit.sqli", "path": "src/Owner.java", "start": {"line": 9},
                "extra": {"message": "possible SQL injection", "severity": "ERROR"}}


def _partial(path, *, level="warn"):
    return {"code": 3, "level": level, "type": ["PartialParsing", [{"path": path}]],
            "message": f"Syntax error at line {path}:1", "path": path}


def test_semgrep_warn_partial_parse_is_complete_and_names_every_file(tmp_path, monkeypatch):
    out = json.dumps({"results": [_SEMGREP_HIT],
                      "errors": [_partial("gradlew"), _partial("src/Pet.cs"), _partial("gradlew")]})
    srv = _yarn_scan(tmp_path, monkeypatch, _YARN_TOOLS, {
        "osv-scanner": (0, '{"results": []}', ""), "semgrep": (0, out, ""), "lizard": (0, _LIZARD_OK, "")})
    row = _by(srv)["semgrep"]
    assert row["result"] == "complete"
    (f,) = row["findings"]
    assert f["summary"] == "java.lang.security.audit.sqli: possible SQL injection"
    # The note is on the recorded row, so no reader takes it as a clean scan of the unparsed files.
    assert "gradlew" in row["note"] and "src/Pet.cs" in row["note"] and "2 file(s)" in row["note"]


def test_semgrep_warn_partial_parse_with_no_findings_still_names_the_files(tmp_path, monkeypatch):
    out = json.dumps({"results": [], "errors": [{"level": "warn", "type": "PartialParsing",
                                                  "spans": [{"file": "gradlew"}]}]})
    srv = _yarn_scan(tmp_path, monkeypatch, _YARN_TOOLS, {
        "osv-scanner": (0, '{"results": []}', ""), "semgrep": (0, out, ""), "lizard": (0, _LIZARD_OK, "")})
    row = _by(srv)["semgrep"]
    assert row["result"] == "complete" and row["findings"] == [] and "gradlew" in row["note"]


def test_semgrep_error_not_at_warn_level_stays_incomplete(tmp_path, monkeypatch):
    out = json.dumps({"results": [_SEMGREP_HIT], "errors": [_partial("gradlew"), _partial("x.cs", level="error")]})
    srv = _yarn_scan(tmp_path, monkeypatch, _YARN_TOOLS, {
        "osv-scanner": (0, '{"results": []}', ""), "semgrep": (0, out, ""), "lizard": (0, _LIZARD_OK, "")})
    assert _by(srv)["semgrep"]["result"] == "incomplete"


def test_semgrep_warn_error_that_is_not_partial_parsing_stays_incomplete(tmp_path, monkeypatch):
    out = json.dumps({"results": [], "errors": [{"level": "warn", "type": "Timeout", "path": "big.js"}]})
    srv = _yarn_scan(tmp_path, monkeypatch, _YARN_TOOLS, {
        "osv-scanner": (0, '{"results": []}', ""), "semgrep": (0, out, ""), "lizard": (0, _LIZARD_OK, "")})
    assert _by(srv)["semgrep"]["result"] == "incomplete"


def test_clean_complete_row_records_no_note(tmp_path, monkeypatch):
    srv = _yarn_scan(tmp_path, monkeypatch, _YARN_TOOLS, {
        "osv-scanner": (0, '{"results": []}', ""), "semgrep": (0, _SEMGREP_CLEAN, ""), "lizard": (0, _LIZARD_OK, "")})
    assert "note" not in _by(srv)["semgrep"]


# --- GRPH-2188: Java and Kotlin scanners -----------------------------------------------------

JVM_FIXTURE = Path(__file__).parent / "fixtures" / "jvm"
JVM_COMP = "app/"
_JVM_TOOLS = {"osv-scanner", "semgrep", "lizard"}
_JVM_OSV_OUT = (JVM_FIXTURE / "osv-scanner.json").read_text()


def _jvm_repo(tmp_path: Path) -> Path:
    import shutil
    repo = tmp_path / "repo"
    shutil.copytree(JVM_FIXTURE, repo)
    (repo / "osv-scanner.json").unlink()  # the mocked tool output is not part of the repo
    _git(repo, "init", "-b", "main")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-m", "init")
    return repo


def _jvm_scan(tmp_path, monkeypatch, installed, outputs):
    repo = _jvm_repo(tmp_path)
    _installed(monkeypatch, installed)
    srv = Server(paths=(JVM_COMP,))
    scan.run_scan(repo, codemap.head(repo), srv, run=_runner(outputs))
    return srv


def test_jvm_dry_run_plans_osv_semgrep_lizard_and_names_deadcode_gap(tmp_path, monkeypatch, capsys):
    repo = _jvm_repo(tmp_path)
    _installed(monkeypatch, set())
    scan.run_scan(repo, codemap.head(repo), Server(paths=(JVM_COMP,)), dry_run=True, out=print)
    out = capsys.readouterr().out
    for sid in ("osv-scanner", "semgrep", "complexity"):
        assert f"{JVM_COMP}\t{sid}\t" in out
    assert f"{JVM_COMP}\tecosystem-gap-deadcode\tno scanner for java" in out
    assert "ecosystem-gap-security" not in out and "ecosystem-gap-refactor" not in out


def test_jvm_osv_scanner_reads_both_files_and_never_runs_a_build(tmp_path, monkeypatch):
    _installed(monkeypatch, {"osv-scanner"})
    sc = next(s for s in scan.SCANNERS if s.kind == "jvm" and s.id == "osv-scanner")
    argv = scan.resolve_argv(sc, JVM_FIXTURE / "app")
    assert argv[0] == "osv-scanner" and argv.count("--lockfile") == 2
    assert not {"mvn", "gradle"} & set(argv)


def test_jvm_osv_scanner_records_the_shared_finding_shape(tmp_path, monkeypatch):
    srv = _jvm_scan(tmp_path, monkeypatch, _JVM_TOOLS, {
        "osv-scanner": (1, _JVM_OSV_OUT, ""), "semgrep": (0, _SEMGREP_CLEAN, ""),
        "lizard": (0, _LIZARD_OK, "")})
    rec = _by(srv)["osv-scanner"]
    assert rec["category"] == "security" and rec["result"] == "complete"
    (f,) = rec["findings"]
    assert f["advisory_id"] == "GHSA-5mg8-w23w-74h3" and f["aliases"] == ["CVE-2023-2976"]
    assert (f["package"], f["installed_version"], f["fixed_version"]) == (
        "com.google.guava:guava", "30.0-jre", "32.0.0-android")
    assert f["severity"] == "high" and f["tool"] == "osv-scanner"


def test_jvm_unreachable_advisory_database_is_incomplete_for_dependencies_only(tmp_path, monkeypatch):
    srv = _jvm_scan(tmp_path, monkeypatch, _JVM_TOOLS, {
        "osv-scanner": (127, "", "Get https://api.osv.dev/v1/querybatch: dial tcp: no such host"),
        "semgrep": (0, _SEMGREP_CLEAN, ""), "lizard": (0, _LIZARD_OK, "")})
    by = _by(srv)
    assert by["osv-scanner"]["result"] == "incomplete"
    assert by["osv-scanner"]["note"] == "advisory database unreachable"
    assert by["semgrep"]["result"] == "complete" and by["complexity"]["result"] == "complete"


def test_jvm_semgrep_absent_is_tool_missing_not_clean(tmp_path, monkeypatch):
    srv = _jvm_scan(tmp_path, monkeypatch, _JVM_TOOLS - {"semgrep"}, {
        "osv-scanner": (0, '{"results": []}', ""), "lizard": (0, _LIZARD_OK, "")})
    by = _by(srv)
    assert by["semgrep"]["result"] == "tool_missing" and by["semgrep"]["category"] == "security"
    assert not by["semgrep"].get("findings")


def test_mixed_yarn_and_jvm_component_runs_each_scanner_once(tmp_path, monkeypatch):
    """A component with yarn.lock and pom.xml/gradle.lockfile: one osv-scanner run reads every
    lockfile, so a later JVM row never overwrites the yarn findings at the same cell (GRPH-2188)."""
    import shutil
    repo = _yarn_repo(tmp_path)
    for f in ("pom.xml", "gradle.lockfile"):
        shutil.copy(JVM_FIXTURE / "app" / f, repo / YARN_COMP / f)
    _git(repo, "add", "-A")
    _git(repo, "commit", "-m", "jvm too")
    _installed(monkeypatch, _YARN_TOOLS)
    calls: list[list[str]] = []

    def run(argv, cwd, timeout):
        calls.append(argv)
        return {"osv-scanner": (1, _OSV_OUT, ""), "semgrep": (0, _SEMGREP_CLEAN, ""),
                "lizard": (0, _LIZARD_OK, ""), "knip": (0, "{}", "")}[Path(argv[0]).name]

    srv = Server(paths=(YARN_COMP,))
    scan.run_scan(repo, codemap.head(repo), srv, run=run)
    for tool in ("osv-scanner", "semgrep", "lizard"):
        assert sum(Path(a[0]).name == tool for a in calls) == 1, tool
    (osv_argv, ) = [a for a in calls if a[0] == "osv-scanner"]
    locks = {Path(osv_argv[i + 1]).name for i, a in enumerate(osv_argv) if a == "--lockfile"}
    assert locks == {"yarn.lock", "pom.xml", "gradle.lockfile"}
    rows = [r for r in srv.records if r["scanner_id"] == "osv-scanner"]
    assert len(rows) == 1 and rows[0]["result"] == "complete" and rows[0]["findings"]
    for sid in ("semgrep", "complexity"):
        assert sum(r["scanner_id"] == sid for r in srv.records) == 1, sid


def test_go_mod_joins_the_components_one_osv_run(tmp_path, monkeypatch):
    # osv-scanner 2.x has no go.sum extractor (exit 127, GRPH-2271): the run reads go.mod.
    comp = tmp_path / "svc"
    comp.mkdir()
    for f in ("go.mod", "go.sum", "pom.xml"):
        (comp / f).write_text("x\n")
    assert scan.osv_lockfiles(comp) == [comp / "pom.xml", comp / "go.mod"]
    _installed(monkeypatch, {"osv-scanner"})
    osv = next(s for s in scan.SCANNERS if s.id == "osv-scanner" and s.kind == "gosum")
    argv = scan.resolve_argv(osv, comp)
    assert argv[-4:] == ["--lockfile", str(comp / "pom.xml"), "--lockfile", str(comp / "go.mod")]
    assert not any(a.endswith("go.sum") for a in argv)


def test_go_without_go_mod_gets_no_go_lockfile(tmp_path):
    comp = tmp_path / "svc"
    comp.mkdir()
    (comp / "go.sum").write_text("x\n")
    assert scan.osv_lockfiles(comp) == []
    assert "go" not in scan.component_kinds(tmp_path, "svc")


@pytest.mark.skipif(shutil.which("osv-scanner") is None, reason="osv-scanner not installed")
def test_real_osv_scanner_reads_the_go_fixture():
    osv = next(s for s in scan.SCANNERS if s.id == "osv-scanner" and s.kind == "gosum")
    argv = scan.resolve_argv(osv, GO_FIXTURE)
    assert argv is not None
    proc = subprocess.run(argv, cwd=GO_FIXTURE, capture_output=True, text=True, timeout=300)
    if proc.returncode not in osv.ok_codes and scan._UNREACHABLE.search(f"{proc.stderr}\n{proc.stdout}"):
        pytest.skip("osv advisory database unreachable")
    assert proc.returncode in osv.ok_codes, proc.stderr[-500:]


def test_staticcheck_load_failure_is_incomplete_not_clean(tmp_path, monkeypatch):
    repo = _go_repo(tmp_path)
    line = json.dumps({"code": "compile", "severity": "error", "message": "could not import fmt",
                       "location": {"file": "main.go", "line": 1, "column": 1}})
    _installed(monkeypatch, _GO_TOOLS)
    srv = Server()
    scan.run_scan(repo, codemap.head(repo), srv,
                  run=_runner(_go_outputs(staticcheck=(1, line + "\n", ""))))
    rec = _by(srv)["staticcheck"]
    assert rec["result"] == "incomplete"
    assert all("U1000" not in f["summary"] for f in rec["findings"])
    assert "could not load the packages" in rec["findings"][0]["summary"]


# --- GRPH-2187: Rust scanners ----------------------------------------------------------------

RUST_FIXTURE = Path(__file__).parent / "fixtures" / "rust"
RUST_COMP = "."
_RUST_TOOLS = {"osv-scanner", "semgrep", "lizard"}
_RUST_OSV_OUT = (RUST_FIXTURE / "osv-scanner.json").read_text()


def _rust_repo(tmp_path: Path) -> Path:
    import shutil
    repo = tmp_path / "repo"
    shutil.copytree(RUST_FIXTURE, repo)
    (repo / "osv-scanner.json").unlink()  # the mocked tool output is not part of the repo
    _git(repo, "init", "-b", "main")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-m", "init")
    return repo


def _rust_scan(tmp_path, monkeypatch, installed, outputs):
    repo = _rust_repo(tmp_path)
    _installed(monkeypatch, installed)
    srv = Server(paths=(RUST_COMP,))
    scan.run_scan(repo, codemap.head(repo), srv, run=_runner(outputs))
    return srv


def test_rust_dry_run_plans_osv_semgrep_lizard_and_names_deadcode_gap(tmp_path, monkeypatch, capsys):
    repo = _rust_repo(tmp_path)
    _installed(monkeypatch, set())
    scan.run_scan(repo, codemap.head(repo), Server(paths=(RUST_COMP,)), dry_run=True, out=print)
    out = capsys.readouterr().out
    for sid in ("osv-scanner", "semgrep", "complexity"):
        assert f"{RUST_COMP}\t{sid}\t" in out
    assert f"{RUST_COMP}\tecosystem-gap-deadcode\tno scanner for rust" in out
    assert "ecosystem-gap-security" not in out and "ecosystem-gap-refactor" not in out


def test_rust_osv_scanner_reads_cargo_lock_and_never_runs_cargo(monkeypatch):
    _installed(monkeypatch, {"osv-scanner"})
    sc = next(s for s in scan.SCANNERS if s.kind == "rust" and s.id == "osv-scanner")
    argv = scan.resolve_argv(sc, RUST_FIXTURE)
    assert argv[0] == "osv-scanner" and argv.count("--lockfile") == 1
    assert Path(argv[argv.index("--lockfile") + 1]).name == "Cargo.lock"
    assert "cargo" not in argv


def test_rust_workspace_member_crate_audits_the_workspace_root_cargo_lock(tmp_path, monkeypatch):
    """A Cargo workspace keeps one Cargo.lock at its root: a member crate must still be audited."""
    repo = tmp_path / "repo"
    member = repo / "crates" / "core"
    (member / "src").mkdir(parents=True)
    (repo / "Cargo.toml").write_text('[workspace]\nmembers = ["crates/core"]\n')
    shutil.copy(RUST_FIXTURE / "Cargo.lock", repo / "Cargo.lock")
    (member / "Cargo.toml").write_text('[package]\nname = "core"\nversion = "0.1.0"\nedition = "2021"\n')
    (member / "src" / "lib.rs").write_text("pub fn f() {}\n")
    _git(repo, "init", "-b", "main")
    _installed(monkeypatch, {"osv-scanner"})
    assert "rust" in scan.component_kinds(repo, "crates/core")
    sc = next(s for s in scan.SCANNERS if s.kind == "rust" and s.id == "osv-scanner")
    argv = scan.resolve_argv(sc, member)
    assert argv is not None and argv.count("--lockfile") == 1
    assert Path(argv[argv.index("--lockfile") + 1]) == repo / "Cargo.lock"


def test_rust_cargo_lock_search_stops_at_the_repo_root(tmp_path, monkeypatch):
    (tmp_path / "Cargo.lock").write_text("# outside the repo\n")
    repo = tmp_path / "repo"
    (repo / "src").mkdir(parents=True)
    (repo / "Cargo.toml").write_text('[package]\nname = "x"\nversion = "0.1.0"\n')
    _git(repo, "init", "-b", "main")
    _installed(monkeypatch, {"osv-scanner"})
    sc = next(s for s in scan.SCANNERS if s.kind == "rust" and s.id == "osv-scanner")
    assert scan.resolve_argv(sc, repo) is None


def test_rust_osv_scanner_records_the_shared_finding_shape(tmp_path, monkeypatch):
    srv = _rust_scan(tmp_path, monkeypatch, _RUST_TOOLS, {
        "osv-scanner": (1, _RUST_OSV_OUT, ""), "semgrep": (0, _SEMGREP_CLEAN, ""),
        "lizard": (0, _LIZARD_OK, "")})
    rec = _by(srv)["osv-scanner"]
    assert rec["category"] == "security" and rec["result"] == "complete"
    (f,) = rec["findings"]
    assert f["advisory_id"] == "GHSA-wcg3-cvx6-7396"
    assert f["aliases"] == ["CVE-2020-26235", "RUSTSEC-2020-0071"]
    assert (f["package"], f["installed_version"], f["fixed_version"]) == ("time", "0.1.43", "0.2.23")
    assert f["severity"] == "med" and f["tool"] == "osv-scanner"


def test_rust_unreachable_advisory_database_is_incomplete_for_dependencies_only(tmp_path, monkeypatch):
    srv = _rust_scan(tmp_path, monkeypatch, _RUST_TOOLS, {
        "osv-scanner": (127, "", "Get https://api.osv.dev/v1/querybatch: dial tcp: no such host"),
        "semgrep": (0, _SEMGREP_CLEAN, ""), "lizard": (0, _LIZARD_OK, "")})
    by = _by(srv)
    assert by["osv-scanner"]["result"] == "incomplete"
    assert by["osv-scanner"]["note"] == "advisory database unreachable"
    assert by["semgrep"]["result"] == "complete" and by["complexity"]["result"] == "complete"


def test_rust_semgrep_absent_is_tool_missing_not_clean(tmp_path, monkeypatch):
    srv = _rust_scan(tmp_path, monkeypatch, _RUST_TOOLS - {"semgrep"}, {
        "osv-scanner": (0, '{"results": []}', ""), "lizard": (0, _LIZARD_OK, "")})
    by = _by(srv)
    assert by["semgrep"]["result"] == "tool_missing" and by["semgrep"]["category"] == "security"
    assert not by["semgrep"].get("findings")


def test_go_and_rust_component_runs_one_semgrep_with_one_argv(tmp_path, monkeypatch):
    """semgrep is one scanner id: a Go + Rust component runs it once, and every kind's row asks for
    the same command, so the run never depends on which row SCANNERS lists first."""
    repo = tmp_path / "repo"
    (repo / "src").mkdir(parents=True)
    (repo / "Cargo.toml").write_text('[package]\nname = "x"\nversion = "0.1.0"\n')
    (repo / "go.mod").write_text("module example.com/x\n")
    _git(repo, "init", "-b", "main")
    assert {"go", "rust"} <= scan.component_kinds(repo, ".")
    rows = [s for s in scan.SCANNERS if s.id == "semgrep"]
    assert {s.kind for s in rows} >= {"go", "rust", "yarn", "jvm"}
    assert len({(s.argv, s.ok_codes) for s in rows}) == 1
    _installed(monkeypatch, {"semgrep"})
    planned = [r for r in scan.applicable(repo, [{"path": "."}]) if r["scanner"].id == "semgrep"]
    assert len(planned) == 1
    assert scan.resolve_argv(planned[0]["scanner"], repo) == [*scan._SEMGREP_ARGV, "."]


def test_php_only_lacks_a_dead_code_scanner(tmp_path):
    assert scan.uncovered(_manifestless(tmp_path, ["composer.lock"]), "c") == {"deadcode": ["php"]}


# --- GRPH-2190: PHP scanners -----------------------------------------------------------------

PHP_FIXTURE = Path(__file__).parent / "fixtures" / "php"
_PHP_TOOLS = {"osv-scanner", "semgrep", "lizard"}


def _php_scan(tmp_path, monkeypatch, installed, outputs, **kw):
    import shutil
    repo = tmp_path / "repo"
    shutil.copytree(PHP_FIXTURE, repo)
    (repo / "osv-scanner.json").unlink()
    _git(repo, "init", "-b", "main")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-m", "init")
    _installed(monkeypatch, installed)
    srv = Server(paths=("./",))
    scan.run_scan(repo, codemap.head(repo), srv, **kw) if kw else \
        scan.run_scan(repo, codemap.head(repo), srv, run=_runner(outputs))
    return srv


def test_php_dry_run_plans_three_tools_and_names_dead_code_uncovered(tmp_path, monkeypatch, capsys):
    _php_scan(tmp_path, monkeypatch, set(), {}, dry_run=True, out=print)
    out = capsys.readouterr().out
    for sid in ("osv-scanner", "semgrep", "complexity"):
        assert f"\t{sid}\t" in out
    assert "ecosystem-gap-deadcode" in out
    assert "ecosystem-gap-security" not in out and "ecosystem-gap-refactor" not in out


def test_php_osv_records_shared_finding_shape(tmp_path, monkeypatch):
    out = (PHP_FIXTURE / "osv-scanner.json").read_text()
    srv = _php_scan(tmp_path, monkeypatch, _PHP_TOOLS, {
        "osv-scanner": (1, out, ""), "semgrep": (0, json.dumps({"results": [], "errors": []}), ""),
        "lizard": (0, _LIZARD_LOW, "")})
    (f,) = _by(srv)["osv-scanner"]["findings"]
    assert f["advisory_id"] == "GHSA-fake-0000-php1" and f["aliases"] == ["CVE-2099-0001"]
    assert (f["package"], f["installed_version"], f["fixed_version"]) == ("monolog/monolog", "2.0.0", "2.0.1")
    assert f["severity"] == "med" and f["tool"] == "osv-scanner"


def test_php_unreachable_database_is_incomplete_for_dependencies_only(tmp_path, monkeypatch):
    srv = _php_scan(tmp_path, monkeypatch, _PHP_TOOLS, {
        "osv-scanner": (127, "", "dial tcp: no such host"),
        "semgrep": (0, json.dumps({"results": [], "errors": []}), ""), "lizard": (0, _LIZARD_LOW, "")})
    by = _by(srv)
    assert by["osv-scanner"]["result"] == "incomplete"
    assert by["osv-scanner"]["note"] == "advisory database unreachable"
    assert by["semgrep"]["result"] == "complete" and by["complexity"]["result"] == "complete"


def test_php_semgrep_absent_is_tool_missing(tmp_path, monkeypatch):
    srv = _php_scan(tmp_path, monkeypatch, _PHP_TOOLS - {"semgrep"}, {
        "osv-scanner": (0, '{"results": []}', ""), "lizard": (0, _LIZARD_LOW, "")})
    assert _by(srv)["semgrep"]["result"] == "tool_missing"


def test_mixed_yarn_and_composer_component_runs_each_scanner_once(tmp_path, monkeypatch):
    """The Laravel shape: package.json + yarn.lock + composer.json + composer.lock in one component.
    One osv-scanner run reads both lockfiles, semgrep and lizard run once, and lizard skips vendor/,
    so neither the yarn nor the composer findings are overwritten at the same cell (GRPH-2190)."""
    import shutil
    repo = _yarn_repo(tmp_path)
    for f in ("composer.json", "composer.lock"):
        shutil.copy(PHP_FIXTURE / f, repo / YARN_COMP / f)
    _git(repo, "add", "-A")
    _git(repo, "commit", "-m", "composer too")
    assert {"yarn", "php", "js"} <= scan.component_kinds(repo, YARN_COMP)
    _installed(monkeypatch, _YARN_TOOLS)
    calls: list[list[str]] = []

    def run(argv, cwd, timeout):
        calls.append(argv)
        return {"osv-scanner": (1, _OSV_OUT, ""), "semgrep": (0, _SEMGREP_CLEAN, ""),
                "lizard": (0, _LIZARD_OK, ""), "knip": (0, "{}", "")}[Path(argv[0]).name]

    srv = Server(paths=(YARN_COMP,))
    scan.run_scan(repo, codemap.head(repo), srv, run=run)
    for tool in ("osv-scanner", "semgrep", "lizard"):
        assert sum(Path(a[0]).name == tool for a in calls) == 1, tool
    (osv_argv, ) = [a for a in calls if a[0] == "osv-scanner"]
    locks = {Path(osv_argv[i + 1]).name for i, a in enumerate(osv_argv) if a == "--lockfile"}
    assert locks == {"yarn.lock", "composer.lock"}
    (lizard_argv, ) = [a for a in calls if Path(a[0]).name == "lizard"]
    assert "*/vendor/*" in lizard_argv and "*/node_modules/*" in lizard_argv
    rows = [r for r in srv.records if r["scanner_id"] == "osv-scanner"]
    assert len(rows) == 1 and rows[0]["result"] == "complete" and rows[0]["findings"]
    for sid in ("semgrep", "complexity"):
        assert sum(r["scanner_id"] == sid for r in srv.records) == 1, sid


def test_php_osv_scanner_reads_composer_lock_and_never_runs_composer(monkeypatch):
    _installed(monkeypatch, {"osv-scanner"})
    sc = next(s for s in scan.SCANNERS if s.kind == "php" and s.id == "osv-scanner")
    argv = scan.resolve_argv(sc, PHP_FIXTURE)
    assert argv[argv.index("--lockfile") + 1] == str(PHP_FIXTURE / "composer.lock")
    assert "composer" not in argv


def test_ruby_only_lacks_a_dead_code_scanner(tmp_path):
    assert scan.uncovered(_manifestless(tmp_path, ["Gemfile.lock"]), "c") == {"deadcode": ["ruby"]}


# --- GRPH-2189: Ruby scanners ----------------------------------------------------------------

RUBY_FIXTURE = Path(__file__).parent / "fixtures" / "ruby"
_RUBY_TOOLS = {"osv-scanner", "semgrep", "lizard"}


def _ruby_scan(tmp_path, monkeypatch, installed, outputs, **kw):
    import shutil
    repo = tmp_path / "repo"
    shutil.copytree(RUBY_FIXTURE, repo)
    (repo / "osv-scanner.json").unlink()
    _git(repo, "init", "-b", "main")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-m", "init")
    _installed(monkeypatch, installed)
    srv = Server(paths=("./",))
    scan.run_scan(repo, codemap.head(repo), srv, **kw) if kw else \
        scan.run_scan(repo, codemap.head(repo), srv, run=_runner(outputs))
    return srv


def test_ruby_dry_run_plans_three_tools_and_names_dead_code_uncovered(tmp_path, monkeypatch, capsys):
    _ruby_scan(tmp_path, monkeypatch, set(), {}, dry_run=True, out=print)
    out = capsys.readouterr().out
    for sid in ("osv-scanner", "semgrep", "complexity"):
        assert f"\t{sid}\t" in out
    assert "ecosystem-gap-deadcode" in out
    assert "ecosystem-gap-security" not in out and "ecosystem-gap-refactor" not in out


def test_ruby_osv_records_shared_finding_shape(tmp_path, monkeypatch):
    out = (RUBY_FIXTURE / "osv-scanner.json").read_text()
    srv = _ruby_scan(tmp_path, monkeypatch, _RUBY_TOOLS, {
        "osv-scanner": (1, out, ""), "semgrep": (0, json.dumps({"results": [], "errors": []}), ""),
        "lizard": (0, _LIZARD_LOW, "")})
    (f,) = _by(srv)["osv-scanner"]["findings"]
    assert f["advisory_id"] == "GHSA-fake-0000-rb01" and f["aliases"] == ["CVE-2099-0002"]
    assert (f["package"], f["installed_version"], f["fixed_version"]) == ("json", "2.0.0", "2.0.1")
    assert f["severity"] == "med" and f["tool"] == "osv-scanner"


def test_ruby_unreachable_database_is_incomplete_for_dependencies_only(tmp_path, monkeypatch):
    srv = _ruby_scan(tmp_path, monkeypatch, _RUBY_TOOLS, {
        "osv-scanner": (127, "", "dial tcp: no such host"),
        "semgrep": (0, json.dumps({"results": [], "errors": []}), ""), "lizard": (0, _LIZARD_LOW, "")})
    by = _by(srv)
    assert by["osv-scanner"]["result"] == "incomplete"
    assert by["osv-scanner"]["note"] == "advisory database unreachable"
    assert by["semgrep"]["result"] == "complete" and by["complexity"]["result"] == "complete"


def test_ruby_semgrep_absent_is_tool_missing(tmp_path, monkeypatch):
    srv = _ruby_scan(tmp_path, monkeypatch, _RUBY_TOOLS - {"semgrep"}, {
        "osv-scanner": (0, '{"results": []}', ""), "lizard": (0, _LIZARD_LOW, "")})
    by = _by(srv)
    assert by["semgrep"]["result"] == "tool_missing" and not by["semgrep"].get("findings")


def test_ruby_osv_scanner_reads_gemfile_lock_and_never_runs_bundler(monkeypatch):
    _installed(monkeypatch, {"osv-scanner"})
    sc = next(s for s in scan.SCANNERS if s.kind == "ruby" and s.id == "osv-scanner")
    argv = scan.resolve_argv(sc, RUBY_FIXTURE)
    assert argv[argv.index("--lockfile") + 1] == str(RUBY_FIXTURE / "Gemfile.lock")
    assert "bundle" not in argv and "bundler" not in argv


def test_dotnet_only_lacks_a_dead_code_scanner(tmp_path):
    assert scan.uncovered(_manifestless(tmp_path, ["app.csproj"]), "c") == {"deadcode": ["dotnet"]}


# --- GRPH-2192: .NET scanners ----------------------------------------------------------------

DOTNET_FIXTURE = Path(__file__).parent / "fixtures" / "dotnet"
_DOTNET_TOOLS = {"osv-scanner", "semgrep", "lizard"}


def _dotnet_scan(tmp_path, monkeypatch, installed, outputs, **kw):
    import shutil
    repo = tmp_path / "repo"
    shutil.copytree(DOTNET_FIXTURE / "App", repo)
    _git(repo, "init", "-b", "main")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-m", "init")
    _installed(monkeypatch, installed)
    srv = Server(paths=("./",))
    if kw:
        scan.run_scan(repo, codemap.head(repo), srv, **kw)
    else:
        scan.run_scan(repo, codemap.head(repo), srv, run=_runner(outputs))
    return srv


def test_dotnet_dry_run_plans_three_tools_and_names_dead_code_uncovered(tmp_path, monkeypatch, capsys):
    _dotnet_scan(tmp_path, monkeypatch, set(), {}, dry_run=True, out=print)
    out = capsys.readouterr().out
    for sid in ("osv-scanner", "semgrep", "complexity"):
        assert f"\t{sid}\t" in out
    assert "ecosystem-gap-deadcode" in out
    assert "ecosystem-gap-security" not in out and "ecosystem-gap-refactor" not in out


def test_dotnet_osv_records_shared_finding_shape(tmp_path, monkeypatch):
    out = (DOTNET_FIXTURE / "osv-scanner.json").read_text()
    srv = _dotnet_scan(tmp_path, monkeypatch, _DOTNET_TOOLS, {
        "osv-scanner": (1, out, ""), "semgrep": (0, json.dumps({"results": [], "errors": []}), ""),
        "lizard": (0, _LIZARD_LOW, "")})
    (f,) = _by(srv)["osv-scanner"]["findings"]
    assert f["advisory_id"] == "GHSA-fake-0000-nu01" and f["aliases"] == ["CVE-2099-0003"]
    assert (f["package"], f["installed_version"], f["fixed_version"]) == ("Newtonsoft.Json", "12.0.1", "13.0.1")
    assert f["severity"] == "high" and f["tool"] == "osv-scanner"


def test_dotnet_unreachable_database_is_incomplete_for_dependencies_only(tmp_path, monkeypatch):
    srv = _dotnet_scan(tmp_path, monkeypatch, _DOTNET_TOOLS, {
        "osv-scanner": (127, "", "dial tcp: no such host"),
        "semgrep": (0, json.dumps({"results": [], "errors": []}), ""), "lizard": (0, _LIZARD_LOW, "")})
    by = _by(srv)
    assert by["osv-scanner"]["result"] == "incomplete"
    assert by["osv-scanner"]["note"] == "advisory database unreachable"
    assert by["semgrep"]["result"] == "complete" and by["complexity"]["result"] == "complete"


def test_dotnet_semgrep_absent_is_tool_missing(tmp_path, monkeypatch):
    srv = _dotnet_scan(tmp_path, monkeypatch, _DOTNET_TOOLS - {"semgrep"}, {
        "osv-scanner": (0, '{"results": []}', ""), "lizard": (0, _LIZARD_LOW, "")})
    by = _by(srv)
    assert by["semgrep"]["result"] == "tool_missing" and not by["semgrep"].get("findings")


def test_dotnet_osv_scanner_reads_packages_lock_and_never_runs_dotnet(monkeypatch):
    _installed(monkeypatch, {"osv-scanner"})
    sc = next(s for s in scan.SCANNERS if s.kind == "dotnet" and s.id == "osv-scanner")
    argv = scan.resolve_argv(sc, DOTNET_FIXTURE / "App")
    assert argv[argv.index("--lockfile") + 1] == str(DOTNET_FIXTURE / "App" / "packages.lock.json")
    assert "dotnet" not in argv


# --- GRPH-2273: osv-scanner installed, no lockfile -------------------------------------------

def _php_no_lock_repo(tmp_path):
    import shutil
    repo = tmp_path / "repo"
    shutil.copytree(PHP_FIXTURE, repo)
    (repo / "osv-scanner.json").unlink()
    (repo / "composer.lock").unlink()
    _git(repo, "init", "-b", "main")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-m", "init")
    return repo


def test_installed_osv_with_no_lockfile_names_composer_lock_and_is_never_clean(tmp_path, monkeypatch):
    repo = _php_no_lock_repo(tmp_path)
    _installed(monkeypatch, _PHP_TOOLS)
    calls: list[list[str]] = []

    def run(argv, cwd, timeout):
        calls.append(argv)
        return {"semgrep": (0, json.dumps({"results": [], "errors": []}), ""),
                "lizard": (0, _LIZARD_LOW, "")}[argv[0]]

    srv = Server(paths=("./",))
    counts = scan.run_scan(repo, codemap.head(repo), srv, run=run)
    row = _by(srv)["osv-scanner"]
    assert row["result"] == "incomplete"  # not tool_missing, not complete
    assert "composer.lock" in row["note"] and "installed" in row["note"]
    assert row["findings"] and all("composer.lock" in f["summary"] for f in row["findings"])
    assert not any(a[0] == "osv-scanner" for a in calls)  # nothing to read, nothing run
    assert counts["incomplete"] >= 1


def test_missing_osv_with_no_lockfile_stays_tool_missing(tmp_path, monkeypatch):
    repo = _php_no_lock_repo(tmp_path)
    _installed(monkeypatch, _PHP_TOOLS - {"osv-scanner"})
    srv = Server(paths=("./",))
    scan.run_scan(repo, codemap.head(repo), srv, run=_runner({
        "semgrep": (0, json.dumps({"results": [], "errors": []}), ""), "lizard": (0, _LIZARD_LOW, "")}))
    row = _by(srv)["osv-scanner"]
    assert row["result"] == "tool_missing" and not row.get("findings")


def test_dry_run_says_installed_but_no_lockfile(tmp_path, monkeypatch, capsys):
    repo = _php_no_lock_repo(tmp_path)
    _installed(monkeypatch, _PHP_TOOLS)
    scan.run_scan(repo, codemap.head(repo), Server(paths=("./",)), dry_run=True, out=print)
    assert "\tosv-scanner\tinstalled, no lockfile" in capsys.readouterr().out


def test_no_lockfile_note_names_each_manifests_lockfile(tmp_path, monkeypatch):
    _installed(monkeypatch, {"osv-scanner"})
    sc = next(s for s in scan.SCANNERS if s.id == "osv-scanner")
    (tmp_path / ".git").mkdir()
    (tmp_path / "Gemfile").write_text("source 'https://rubygems.org'\n")
    (tmp_path / "App.csproj").write_text("<Project/>\n")
    note = scan.osv_no_lockfile_note(sc, tmp_path)
    assert "Gemfile.lock" in note and "packages.lock.json" in note and "composer.lock" not in note
    (tmp_path / "Gemfile.lock").write_text("GEM\n")
    assert scan.osv_no_lockfile_note(sc, tmp_path) is None  # a lockfile to read: it runs


# --- GRPH-2274: a Gradle build with no gradle.lockfile ---------------------------------------

def _gradle_no_lock_repo(tmp_path):
    repo = tmp_path / "repo"
    comp = repo / "moshi"
    (comp / "src").mkdir(parents=True)
    (repo / "settings.gradle.kts").write_text('include(":moshi")\n')
    (comp / "build.gradle.kts").write_text('plugins { kotlin("jvm") }\n')
    (comp / "src" / "Json.kt").write_text("class Json\n")
    _git(repo, "init", "-b", "main")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-m", "init")
    return repo


def test_gradle_without_lockfile_plans_semgrep_and_complexity(tmp_path, monkeypatch, capsys):
    repo = _gradle_no_lock_repo(tmp_path)
    assert "jvm" in scan.component_kinds(repo, "moshi/")
    assert "jvm" in scan.component_kinds(repo, "./")  # settings.gradle.kts alone is a Gradle build
    ids = {r["scanner"].id for r in scan.plan(repo, [{"path": "moshi/"}])}
    assert {"semgrep", "complexity", "osv-scanner"} <= ids
    _installed(monkeypatch, _JVM_TOOLS)
    scan.run_scan(repo, codemap.head(repo), Server(paths=("moshi/",)), dry_run=True, out=print)
    out = capsys.readouterr().out
    assert "ecosystem-gap-security" not in out and "ecosystem-gap-refactor" not in out
    assert "moshi/\tosv-scanner\tinstalled, no lockfile" in out


def test_gradle_without_lockfile_runs_semgrep_and_lizard_and_its_dependency_row_is_never_clean(
        tmp_path, monkeypatch):
    repo = _gradle_no_lock_repo(tmp_path)
    _installed(monkeypatch, _JVM_TOOLS)
    calls: list[list[str]] = []

    def run(argv, cwd, timeout):
        calls.append(argv)
        return {"semgrep": (0, _SEMGREP_CLEAN, ""), "lizard": (0, _LIZARD_OK, "")}[argv[0]]

    srv = Server(paths=("moshi/",))
    scan.run_scan(repo, codemap.head(repo), srv, run=run)
    by = _by(srv)
    assert by["semgrep"]["result"] == "complete" and by["complexity"]["result"] == "complete"
    assert {a[0] for a in calls} == {"semgrep", "lizard"}  # osv-scanner has nothing to read
    dep = by["osv-scanner"]
    assert dep["result"] not in ("complete", "tool_missing")
    assert dep["findings"] and "gradle.lockfile" in dep["note"]
    assert _merged(srv.records)["security"] == "not_clean"


def test_scan_help_names_every_scanner_the_command_runs(monkeypatch, capsys):
    """GRPH-3192: the help is a fixed string, so compare it with what `run_scan` can run."""
    monkeypatch.setenv("COLUMNS", "10000")  # no wrapping, so no name is split across lines
    with pytest.raises(SystemExit) as exc:
        main(["scan", "--help"])
    assert exc.value.code == 0
    text = " ".join(capsys.readouterr().out.split())
    # Per-component tools come from the table; a package manager's row is its `audit` subcommand.
    names = {f"{sc.binary} audit" if sc.binary in ("pnpm", "npm") else sc.binary
             for sc in scan.SCANNERS}
    # Whole-repository scanners are the `scan_*` modules scan.py imports, so a new one is covered.
    names |= {mod.SCANNER_ID.replace("_", " ") for attr, mod in vars(scan).items()
              if attr.startswith("scan_") and hasattr(mod, "SCANNER_ID")}
    assert {"gitleaks", "syft", "checkov", "branch protection"} <= names
    missing = sorted(n for n in names
                     if not re.search(rf"(?<![\w-]){re.escape(n)}(?![\w-])", text, re.IGNORECASE))
    assert not missing, f"gban scan --help does not name: {', '.join(missing)}"
    assert "read by the box" in text
