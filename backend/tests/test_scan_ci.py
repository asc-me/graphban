"""The CI `Security scans` job and its `scans_clean` attestation (GRPH-P57 S3, GRPH-1110).

Every test runs `scripts/scan_ci.py` against a real git repository in a temp dir with FAKE
scanner binaries on PATH — no network, no real pip-audit. The fakes print what the real tools
print (JSON on stdout, nonzero exit on findings) so the script's parsing is what is tested,
not a stub of it. Numbers in the test names are the PRD's acceptance criteria.
"""
from __future__ import annotations

import json
import os
import pathlib
import stat
import subprocess
import sys
import textwrap
import time

import pytest
import yaml

REPO = pathlib.Path(__file__).resolve().parents[2]
sys.path.insert(0, str(REPO / "scripts"))
import attest_ci  # noqa: E402
import scan_ci  # noqa: E402

WORKFLOW = REPO / ".github/workflows/ci.yml"

# ---- fakes ------------------------------------------------------------------------------

# Each fake logs `<name> <cwd> <argv...>` to $FAKE_LOG and obeys $FAKE_<TOOL>:
#   clean | findings | crash | garbage | empty | exit1-clean | hang | neterror
_FAKES = {
    "uv": r'''
        import sys, pathlib
        out = pathlib.Path(sys.argv[sys.argv.index("-o") + 1])
        out.write_text(pathlib.Path("uv.lock").read_text())
    ''',
    "pip-audit": r'''
        import json, os, pathlib, sys, time
        mode = os.environ.get("FAKE_PIP_AUDIT", "lock")
        if mode == "neterror":
            sys.stderr.write("requests.exceptions.ReadTimeout: pypi.org timed out\n"); sys.exit(1)
        if mode == "hang":
            time.sleep(30)
        if mode == "garbage":
            print("<html>proxy error</html>"); sys.exit(1)
        src = sys.argv[sys.argv.index("-r") + 1] if "-r" in sys.argv else "pyproject.toml"
        text = pathlib.Path(src).read_text()
        deps = []
        for line in text.splitlines():
            if "==" in line:
                name, ver = line.strip().split("==")
                vulns = ([{"id": "PYSEC-1", "fix_versions": ["9.9"], "description": "bad"}]
                         if "vulnerable" in name else [])
                deps.append({"name": name, "version": ver, "vulns": vulns})
        print(json.dumps({"dependencies": deps, "fixes": []}))
        sys.exit(1 if any(d["vulns"] for d in deps) else 0)
    ''',
    "bandit": r'''
        import json, os, sys
        mode = os.environ.get("FAKE_BANDIT", "clean")
        if mode == "crash":
            sys.stderr.write("Traceback: KeyError 'x'\n"); sys.exit(2)
        if mode == "empty":
            sys.exit(0)
        if mode == "garbage":
            print("not json"); sys.exit(0)
        results = []
        if mode == "findings":
            results = [{"test_id": "B602", "issue_text": "shell=True", "issue_severity": "HIGH",
                        "filename": "./app/x.py", "line_number": 3}]
        print(json.dumps({"results": results, "errors": [], "metrics": {}}))
        sys.exit(1 if results or mode == "exit1-clean" else 0)
    ''',
    "pnpm": r'''
        import json, os, sys
        mode = os.environ.get("FAKE_NPM_AUDIT", "clean")
        adv = {}
        if mode == "findings":
            adv = {"1": {"module_name": "lodash", "severity": "high", "title": "Prototype pollution"}}
        print(json.dumps({"actions": [], "advisories": adv, "metadata": {}}))
        sys.exit(1 if adv else 0)
    ''',
}


@pytest.fixture()
def fakes(tmp_path, monkeypatch):
    bindir = tmp_path / "bin"
    bindir.mkdir()
    log = tmp_path / "calls.log"
    for name, body in _FAKES.items():
        script = bindir / name
        script.write_text(
            f"#!{sys.executable}\n"
            "import os, sys\n"
            "with open(os.environ['FAKE_LOG'], 'a') as fh:\n"
            "    fh.write(' '.join([os.path.basename(sys.argv[0]), os.getcwd()] + sys.argv[1:]) + '\\n')\n"
            + textwrap.dedent(body))
        script.chmod(script.stat().st_mode | stat.S_IEXEC)
    monkeypatch.setenv("PATH", f"{bindir}{os.pathsep}{os.environ['PATH']}")
    monkeypatch.setenv("FAKE_LOG", str(log))
    for k in ("GRAPHBAN_URL", "GRAPHBAN_GATE_KEY", "GITHUB_STEP_SUMMARY"):
        monkeypatch.delenv(k, raising=False)
    return log


def _git(repo, *args):
    return subprocess.run(["git", *args], cwd=repo, check=True, capture_output=True,
                          text=True).stdout.strip()


def _write(repo, files):
    for path, text in files.items():
        p = repo / path
        if text is None:
            p.unlink()
            continue
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(text)


def _commit(repo, files, msg="change"):
    _write(repo, files)
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", msg)
    return _git(repo, "rev-parse", "HEAD")


BASE_TREE = {
    "backend/pyproject.toml": "[project]\nname='b'\n",
    "backend/uv.lock": "fastapi==0.1\nvulnerable-dep==1.0\n",
    "backend/app/x.py": "x = 1\n",
    "backend/tests/test_x.py": "def test(): pass\n",
    "fleet/pyproject.toml": "[project]\nname='f'\n",
    "fleet/uv.lock": "httpx==1.0\n",
    "fleet/src/f.py": "f = 1\n",
    "cli/pyproject.toml": "[project]\nname='c'\ndependencies=['click==8.0']\nclick==8.0\n",
    "cli/c.py": "c = 1\n",
    "web/package.json": "{}\n",
    "web/pnpm-lock.yaml": "lockfileVersion: 9\n",
    "web/src/a.ts": "export {}\n",
    "scripts/foo.py": "pass\n",
    "docs/guide.md": "# g\n",
    "README.md": "# r\n",
    ".gitignore": "*.pyc\n",
}


class _Repo(type(pathlib.Path())):
    """The repository path, carrying the PR's base commit as `.base`."""
    base: str


@pytest.fixture()
def repo(tmp_path):
    r = _Repo(tmp_path / "repo")
    r.mkdir()
    _git(r, "init", "-q", "-b", "main")
    _git(r, "config", "user.email", "t@example.invalid")
    _git(r, "config", "user.name", "t")
    tree = dict(BASE_TREE)
    # The base lockfile is clean; the "vulnerable pin" tests put it there on purpose.
    tree["backend/uv.lock"] = "fastapi==0.1\n"
    base = _commit(r, tree, "base")
    _git(r, "checkout", "-q", "-b", "feature")
    r.base = base
    return r


def _pr(repo, files, msg="pr"):
    """Commit `files` on the feature branch and return its head."""
    return _commit(repo, files, msg)


def _eval(repo, head, **kw):
    return scan_ci.evaluate(repo, base=repo.base, head=head, timeout=kw.pop("timeout", 20), **kw)


def _states(verdict):
    return {(r.tool, r.prefix): r.state for r in verdict.results}


# ---- constants agree with the server ----------------------------------------------------

def test_components_and_tools_match_the_server_constants():
    """The script repeats COMPONENT_PATHS (it runs on bare python3); drift would scan a set
    of components the Stack does not know, or skip one it does."""
    from app.services import scans as scans_svc

    assert set(scan_ci.COMPONENTS) == set(scans_svc.COMPONENT_PATHS.values())
    assert set(scan_ci.TOOLS) == set(scan_ci.COMPONENTS)
    six = {"pip-audit", "bandit", "npm-audit", "osv-scanner", "semgrep", "trivy"}
    for prefix, tools in scan_ci.TOOLS.items():
        assert tools, f"{prefix} has no security tool — it could never pass"
        # Only the six named tools count; the aliases `security`/`osv`/`safety` do not.
        assert set(tools) <= six, tools
        assert set(tools) <= scans_svc._SECURITY_SCANNERS
        assert set(tools) <= set(scan_ci.RUNNERS)


# ---- proposed fleet-only comparison (GRPH-2952) ----------------------------------------

_WRITER = "fleet/src/gbfleet/new_writer.py"
_BLOCKERS = "backend/tests/test_fleet_blocker_contract.py"


def _add_readers(repo):
    return _commit(repo, {f"backend/tests/test_{name}.py": "def test_reader(): pass\n"
                          for readers in scan_ci.FLEET_READERS.values() for name in readers})


def test_fleet_plan_selects_the_real_blocker_contract_and_imports():
    plan = scan_ci.fleet_plan(REPO, [_WRITER, "fleet/tests/test_new_writer.py"])
    assert plan["mode"] == "shadow", plan
    assert plan["tests"] == [
        _BLOCKERS, "backend/tests/test_fleet_observations.py",
        "backend/tests/test_glob_collides_by_match.py", "backend/tests/test_mcp_contract_snapshot.py",
        "backend/tests/test_prd_key_machine_notices.py",
        "backend/tests/test_prd_key_observation_probe.py", "backend/tests/test_reservation_shrink.py",
    ]
    assert plan["cost"] == "unmeasured"
    assert _WRITER in plan["reasons"][0] and "fleet_blocker_contract" in plan["reasons"][0]
    assert "fleet suite" in plan["reasons"][1]


@pytest.mark.parametrize(("path", "readers"), [
    ("src/gbfleet/until.py", {"runs", "runs_lifecycle", "fleet_blocker_contract"}),
    ("src/gbfleet/block.py", {"blocks", "fleet_blocker_contract"}),
    ("src/gbfleet/watcher.py", {"deploy_docs"}),
    ("src/gbfleet/until_merge.py", {"red_hold_bounce", "group_trial_search_row"}),
    ("src/gbfleet/scheduler.py", {"group_trial_search_row", "fleet_blocker_contract"}),
    ("src/gbfleet/worktree.py", {"group_trial_search_row"}),
    ("src/gbfleet/propose.py", {"group_trial_search_row"}),
    ("src/gbfleet/github_token.py", {"group_trial_search_row"}),
    ("src/gbfleet/gitlab_remote.py", {"group_trial_search_row"}),
    ("src/gbfleet/adapters/claude.py", {"mcp_contract_snapshot", "fleet_observations"}),
    ("src/gbfleet/bench/run.py", {"mcp_contract_snapshot"}),
    ("src/gbagent/coord.py", {"agent_calls", "mcp_contract_snapshot"}),
    ("src/gbfleet/matrix.toml", {"fleet_matrix"}),
    ("src/gbfleet/server_compat.py", {"graphban_release", "fleet_blocker_contract"}),
    ("pyproject.toml", {"mcp_contract_snapshot", "release_cut", "ci_shape", "graphban_release"}),
    ("uv.lock", {"ci_shape", "graphban_release"}),
])
def test_fleet_plan_maps_direct_and_generated_inputs(repo, path, readers):
    _add_readers(repo)
    plan = scan_ci.fleet_plan(repo, ["fleet/" + path])
    assert plan["mode"] == "shadow", plan
    assert {f"backend/tests/test_{name}.py" for name in readers} <= set(plan["tests"])
    assert path in plan["reasons"][0]


_TRIAL = "backend/tests/test_group_trial_search_row.py"
_TRIAL_FILES = ("until_merge", "scheduler", "worktree", "propose", "github_token",
                "gitlab_remote")


def test_the_group_trial_reader_is_real_and_selected_only_by_the_files_it_runs():
    """GRPH-3612: the real test file imports gbfleet, so the real checkout must map it."""
    text = (REPO / _TRIAL).read_text(encoding="utf-8")
    assert scan_ci._FLEET_READ.search(text), "the reader no longer imports gbfleet"
    assert "um.trial_cycle(" in text
    rows = {pattern for pattern, readers in scan_ci.FLEET_READERS.items()
            if "group_trial_search_row" in readers}
    assert rows == {f"fleet/src/gbfleet/{name}.py" for name in _TRIAL_FILES}
    for path in sorted(rows):
        assert (REPO / path).is_file(), path
        plan = scan_ci.fleet_plan(REPO, [path])
        assert plan["mode"] == "shadow" and _TRIAL in plan["tests"], (path, plan)
    # A fleet file the trial does not run leaves it out.
    plan = scan_ci.fleet_plan(REPO, ["fleet/src/gbfleet/block.py"])
    assert plan["mode"] == "shadow" and _TRIAL not in plan["tests"], plan


@pytest.mark.parametrize("unknown", [
    "fleet/src/gbfleet/unknown.dat", "fleet/src/gbfleet/unmapped/sub.py",
    "fleet/scripts/other.py", "README.md", "backend/tests/test_x.py", "scripts/scan_ci.py",
    ".github/workflows/ci.yml", "other/x.py",
])
def test_one_unknown_or_nonfleet_path_discards_the_partial_selection(repo, unknown):
    _add_readers(repo)
    plan = scan_ci.fleet_plan(repo, [_WRITER, unknown])
    assert plan["mode"] == "full" and plan["tests"] == [] and plan["cost"] == "unmeasured"
    assert unknown in plan["reasons"][0]


def test_missing_and_unmapped_backend_readers_keep_full_ci(repo):
    _add_readers(repo)
    other = "backend/tests/test_unknown.py"
    _write(repo, {other: "from gbfleet.client import Graphban\n"})
    plan = scan_ci.fleet_plan(repo, [_WRITER])
    assert plan["mode"] == "full" and other in plan["reasons"][0]
    _write(repo, {other: None, _BLOCKERS: None})
    plan = scan_ci.fleet_plan(repo, [_WRITER])
    assert plan["mode"] == "full" and _BLOCKERS in plan["reasons"][0]


def test_fleet_plan_cli_uses_the_diff_and_never_scans_or_attests(repo, fakes, capsys, monkeypatch):
    def unexpected(*args, **kwargs):
        pytest.fail("a shadow plan must not evaluate scans or write a receipt")

    monkeypatch.setattr(scan_ci, "evaluate", unexpected)
    monkeypatch.setattr(attest_ci, "receipt", unexpected)

    def run(base, head):
        assert scan_ci.main(["--fleet-plan", "--repo", str(repo), "--base", base, "--head", head]) == 0
        return json.loads(capsys.readouterr().out)

    base = _add_readers(repo)
    assert run(base, base)["mode"] == "full"
    head = _pr(repo, {_WRITER: "update_item(blocker='waiting')\n"})
    plan = run(base, head)
    assert plan["mode"] == "shadow" and _BLOCKERS in plan["tests"]
    assert run(base, base)["mode"] == "full"  # checkout no longer at base
    assert run("absent", head)["mode"] == "full"
    # The new side is covered, the old one isn't.
    moved = _pr(repo, {"fleet/src/f.py": None, "fleet/src/gbfleet/moved.py": "f = 1\n"})
    fallback = run(head, moved)
    assert fallback["mode"] == "full" and "fleet/src/f.py" in fallback["reasons"][0]
    assert not fakes.exists()


# ---- AC 3 / 4: the three failures, and exit codes are not verdicts -----------------------

def test_clean_tools_at_the_head_pass(repo, fakes):
    head = _pr(repo, {"backend/app/x.py": "x = 2\n"})
    v = _eval(repo, head)
    assert v.passed, v.detail
    assert _states(v) == {("pip-audit", "backend/"): "clean", ("bandit", "backend/"): "clean"}
    assert "touched: backend/" in v.detail


def test_findings_are_a_failed_check_naming_tool_and_prefix(repo, fakes, monkeypatch):
    monkeypatch.setenv("FAKE_BANDIT", "findings")
    head = _pr(repo, {"backend/app/x.py": "x = 2\n"})
    v = _eval(repo, head)
    assert not v.passed
    assert _states(v)[("bandit", "backend/")] == scan_ci.FAILED
    assert "failed check bandit backend/: 1 finding(s): B602" in v.detail


def test_no_output_is_never_run_not_clean(repo, fakes, monkeypatch):
    monkeypatch.setenv("FAKE_BANDIT", "empty")
    head = _pr(repo, {"backend/app/x.py": "x = 2\n"})
    v = _eval(repo, head)
    assert not v.passed
    assert "never-run bandit backend/: no output from this run" in v.detail


def test_a_missing_tool_is_never_run(repo, fakes, monkeypatch):
    monkeypatch.setitem(scan_ci.RUNNERS, "bandit", (
        lambda root, t: scan_ci._exec(["bandit-not-installed"], root, t), scan_ci._parse_bandit))
    head = _pr(repo, {"backend/app/x.py": "x = 2\n"})
    v = _eval(repo, head)
    assert _states(v)[("bandit", "backend/")] == scan_ci.NEVER_RUN
    assert "never-run bandit backend/: tool error: bandit exit not found" in v.detail


def test_exit_one_with_no_findings_is_clean(repo, fakes, monkeypatch):
    """AC4: parseable output with no findings is clean whatever the exit code."""
    monkeypatch.setenv("FAKE_BANDIT", "exit1-clean")
    head = _pr(repo, {"backend/app/x.py": "x = 2\n"})
    assert _eval(repo, head).passed


@pytest.mark.parametrize("mode,expect", [
    ("crash", "tool error: bandit exit 2: Traceback"),
    ("garbage", "tool error: bandit exit 0: unparseable output"),
])
def test_crash_and_unparseable_output_are_tool_errors(repo, fakes, monkeypatch, mode, expect):
    monkeypatch.setenv("FAKE_BANDIT", mode)
    head = _pr(repo, {"backend/app/x.py": "x = 2\n"})
    v = _eval(repo, head)
    assert _states(v)[("bandit", "backend/")] == scan_ci.NEVER_RUN
    assert f"never-run bandit backend/: {expect}" in v.detail


def test_a_pip_audit_network_timeout_is_never_run_not_a_failed_check(repo, fakes, monkeypatch):
    """AC4 sabotage: "nonzero means findings" would read this as a failed check."""
    monkeypatch.setenv("FAKE_PIP_AUDIT", "neterror")
    head = _pr(repo, {"backend/app/x.py": "x = 2\n"})
    v = _eval(repo, head)
    assert _states(v)[("pip-audit", "backend/")] == scan_ci.NEVER_RUN
    assert "tool error: pip-audit exit 1: requests.exceptions.ReadTimeout" in v.detail
    assert "failed check pip-audit" not in v.detail


def test_a_hung_tool_times_out_as_never_run(repo, fakes, monkeypatch):
    monkeypatch.setenv("FAKE_PIP_AUDIT", "hang")
    head = _pr(repo, {"backend/app/x.py": "x = 2\n"})
    v = scan_ci.evaluate(repo, base=repo.base, head=head, timeout=1)
    assert _states(v)[("pip-audit", "backend/")] == scan_ci.NEVER_RUN
    assert "tool error: pip-audit exit timeout" in v.detail


def test_a_checkout_that_is_not_the_head_is_stale(repo, fakes):
    """AC3: the PR's merge commit (GitHub's default checkout) is not the head."""
    head = _pr(repo, {"backend/app/x.py": "x = 2\n"})
    _git(repo, "checkout", "-q", "main")
    _git(repo, "merge", "-q", "--no-ff", "-m", "merge", "feature")  # the "merge commit"
    v = _eval(repo, head)
    assert not v.passed
    assert set(_states(v).values()) == {scan_ci.STALE}
    assert f"stale bandit backend/: checked out {_git(repo, 'rev-parse', 'HEAD')[:12]}" \
        in v.detail
    assert not pathlib.Path(os.environ["FAKE_LOG"]).exists(), "a stale run scanned anyway"


def test_the_three_failure_details_are_distinct_strings(repo, fakes, monkeypatch):
    monkeypatch.setenv("FAKE_BANDIT", "findings")
    monkeypatch.setenv("FAKE_PIP_AUDIT", "neterror")
    head = _pr(repo, {"backend/app/x.py": "x = 2\n"})
    lines = {r.state: r.line() for r in _eval(repo, head).results}
    _git(repo, "checkout", "-q", "main")
    lines.update({r.state: r.line() for r in _eval(repo, head).results})
    assert set(lines) == {scan_ci.NEVER_RUN, scan_ci.FAILED, scan_ci.STALE}
    assert len(set(lines.values())) == 3
    assert all("backend/" in v for v in lines.values())


# ---- AC 6 / 7: whole roots, every mapped tool --------------------------------------------

def test_one_tool_failing_of_two_fails_the_component(repo, fakes, monkeypatch):
    monkeypatch.setenv("FAKE_BANDIT", "findings")
    head = _pr(repo, {"backend/app/x.py": "x = 2\n"})
    v = _eval(repo, head)
    assert _states(v)[("pip-audit", "backend/")] == scan_ci.CLEAN
    assert not v.passed


def test_tools_run_on_the_component_root_and_see_the_untouched_lockfile(repo, fakes):
    """AC7. Sabotage: pass the changed files to the tool, and the lockfile goes unseen."""
    _git(repo, "checkout", "-q", "main")
    repo.base = _commit(repo, {"backend/uv.lock": "fastapi==0.1\nvulnerable-dep==1.0\n"})
    _git(repo, "checkout", "-q", "-B", "feature")
    head = _pr(repo, {"backend/app/x.py": "x = 2\n"})  # does not touch the lockfile
    v = _eval(repo, head)
    assert _states(v)[("pip-audit", "backend/")] == scan_ci.FAILED, v.detail
    assert "vulnerable-dep 1.0: PYSEC-1" in v.detail
    calls = pathlib.Path(os.environ["FAKE_LOG"]).read_text().splitlines()
    bandit = next(c for c in calls if c.startswith("bandit "))
    assert bandit.split()[1] == str(repo / "backend")
    assert "app/x.py" not in bandit, "bandit was given the changed files, not the root"


def test_npm_audit_covers_web(repo, fakes, monkeypatch):
    monkeypatch.setenv("FAKE_NPM_AUDIT", "findings")
    head = _pr(repo, {"web/src/a.ts": "export const a = 1\n"})
    v = _eval(repo, head)
    assert _states(v) == {("npm-audit", "web/"): scan_ci.FAILED}
    assert "lodash: Prototype pollution" in v.detail


def test_a_component_without_a_lockfile_audits_its_manifest(repo, fakes):
    head = _pr(repo, {"cli/c.py": "c = 2\n"})
    v = _eval(repo, head)
    assert v.passed, v.detail
    assert _states(v) == {("pip-audit", "cli/"): "clean", ("bandit", "cli/"): "clean"}


# ---- AC 8 / 9 / 10: the touched set ------------------------------------------------------

def test_a_deletion_only_pr_still_scans(repo, fakes):
    """AC8 sabotage: count only added/modified files, and this PR skips the scan."""
    head = _pr(repo, {"backend/app/x.py": None})
    v = _eval(repo, head)
    assert ("pip-audit", "backend/") in _states(v)


def test_a_rename_touches_both_sides(repo, fakes):
    head = _pr(repo, {"fleet/src/f.py": None, "cli/f.py": "f = 1\n"})
    t = scan_ci.touched(scan_ci.changed_files(repo, repo.base, head))
    assert set(t.components) == {"fleet/", "cli/"}


def test_tests_only_touches_backend(repo, fakes):
    head = _pr(repo, {"backend/tests/test_x.py": "def test(): assert 1\n"})
    assert set(_eval(repo, head).touched.components) == {"backend/"}


@pytest.mark.parametrize("path", [".github/workflows/ci.yml",
                                  ".github/workflows/stale-base.yml",
                                  ".github/workflows/backend-test-map.yml",
                                  ".github/workflows/group-trial.yml",
                                  ".github/workflows/release-fleet.yml",
                                  ".github/workflows/release-cli.yml", "scripts/foo.py",
                                  "docs/guide.md", "AGENTS.md",
                                  ".cursor/hooks/gb_session_start.py",
                                  ".cursor/hooks.json",
                                  ".grok/hooks/graphban-claim-manifest.json",
                                  "ruff.toml"])
def test_paths_filter_mappings_touch_backend_and_say_why(repo, fakes, path):
    head = _pr(repo, {path: "changed\n"})
    v = _eval(repo, head)
    assert set(v.touched.components) == {"backend/"}
    assert f"backend/ (via {path})" in v.detail


def test_gbagent_config_touches_fleet_and_ci_runs_the_fleet_suite_for_it(repo, fakes):
    """GRPH-2991: the fleet suite reads `.gbagent.toml`, so scan and filter both name it."""
    head = _pr(repo, {".gbagent.toml": "[setup]\ncommands = []\n"})
    v = _eval(repo, head)
    assert v.passed, v.detail
    assert set(v.touched.components) == {"fleet/"}
    assert "fleet/ (via .gbagent.toml)" in v.detail
    ci = (scan_ci.pathlib.Path(scan_ci.__file__).parents[1] / ".github/workflows/ci.yml").read_text()
    fleet_filter = ci.split("\n            fleet:\n", 1)[1].split("\n\n", 1)[0]
    assert "- '.gbagent.toml'" in fleet_filter


def test_checkov_config_touches_cli_and_ci_runs_the_cli_suite_for_it(repo, fakes):
    """GRPH-3510: the cli suite reads `.checkov.yaml`, so scan and filter both name it."""
    head = _pr(repo, {".checkov.yaml": "skip-path: []\n"})
    v = _eval(repo, head)
    assert v.passed, v.detail
    assert set(v.touched.components) == {"cli/"}
    assert "cli/ (via .checkov.yaml)" in v.detail
    ci = (scan_ci.pathlib.Path(scan_ci.__file__).parents[1] / ".github/workflows/ci.yml").read_text()
    cli_filter = ci.split("\n            cli:\n", 1)[1].split("\n            fleet:\n", 1)[0]
    assert "- '.checkov.yaml'" in cli_filter


def test_not_code_only_passes_with_touched_none(repo, fakes):
    head = _pr(repo, {"README.md": "# changed\n", ".gitignore": "*.log\n"})
    v = _eval(repo, head)
    assert v.passed, v.detail
    assert "touched: none (considered: " in v.detail
    assert not v.results


def test_gbfleet_servers_alone_is_not_code_and_not_never_run(repo, fakes):
    head = _pr(repo, {".gbfleet/servers": "context7\nbrowser?\n"})
    v = _eval(repo, head)
    assert v.passed, v.detail
    assert "never-run" not in v.detail
    assert not v.results


@pytest.mark.parametrize("path", ["docker-compose.yml", "start.sh", ".env.example"])
def test_deployment_wiring_is_not_code_and_not_never_run(repo, fakes, path):
    head = _pr(repo, {path: "changed\n"})
    v = _eval(repo, head)
    assert v.passed, v.detail
    assert "never-run" not in v.detail
    assert not v.results


@pytest.mark.parametrize("path", [".codex/agents/gb-verifier.toml", ".cursor/rules/graphban.mdc"])
def test_generated_agent_instructions_touch_nothing(repo, fakes, path):
    head = _pr(repo, {path: "prose\n"})
    v = _eval(repo, head)
    assert v.passed, v.detail
    assert not v.results


def test_an_unmapped_file_fails_as_never_run_naming_it(repo, fakes):
    """AC9 sabotage: let unmapped files touch nothing, and a new rust/ passes unscanned."""
    head = _pr(repo, {"rust/src/main.rs": "fn main() {}\n", "README.md": "x\n"})
    v = _eval(repo, head)
    assert not v.passed
    assert "never-run: no component covers rust/src/main.rs" in v.detail


def test_a_diff_that_cannot_be_computed_is_its_own_never_run(repo, fakes):
    v = scan_ci.evaluate(repo, base="0" * 40, head=_git(repo, "rev-parse", "HEAD"))
    assert not v.passed
    assert "never-run: diff not computed: git merge-base" in v.detail
    assert "(shallow clone? needs fetch-depth: 0)" in v.detail
    assert "no output from this run" not in v.detail


def test_a_rebase_recomputes_the_touched_set(repo, fakes):
    """AC10 sabotage: reuse the first run's set, and the rebased-in component goes unscanned."""
    first = _pr(repo, {"backend/app/x.py": "x = 2\n"})
    assert set(_eval(repo, first).touched.components) == {"backend/"}
    _git(repo, "reset", "-q", "--hard", repo.base)
    second = _pr(repo, {"web/src/a.ts": "export const b = 1\n"})
    v = _eval(repo, second)
    assert set(v.touched.components) == {"web/"}
    assert ("npm-audit", "web/") in _states(v)


# ---- AC 2 / 5: attests only from this process, posts head_commit, rows are side effects --

@pytest.fixture()
def ledger(monkeypatch):
    calls: list[tuple[str, dict]] = []
    failing: set[str] = set()

    def call_tool(url, key, name, arguments, *, timeout=15.0):
        calls.append((name, arguments))
        if name in failing:
            raise RuntimeError(f"{name} refused")

    monkeypatch.setenv("GRAPHBAN_URL", "https://example.invalid")
    monkeypatch.setenv("GRAPHBAN_GATE_KEY", "gb_sk_x")
    monkeypatch.setattr(attest_ci, "call_tool", call_tool)
    return calls, failing


def _main(repo, head, *extra):
    return scan_ci.main(["--repo", str(repo), "--base", repo.base, "--head", head,
                         "--branch", "gb/x", "--text", "Attests: GRPH-1110", *extra])


def _receipts(calls):
    return [a for n, a in calls if n == "update_item"]


def test_a_passing_run_attests_scans_clean_alone_with_head_commit(repo, fakes, ledger):
    calls, _ = ledger
    head = _pr(repo, {"backend/app/x.py": "x = 2\n"})
    assert _main(repo, head) == 0
    (upd,) = _receipts(calls)
    assert upd["head_commit"] == head
    (receipt,) = upd["evidence"]
    assert receipt["commit"] == head
    assert [p["name"] for p in receipt["predicates"]] == ["scans_clean"]
    assert receipt["predicates"][0]["passed"] is True


def test_a_failing_run_still_posts_head_commit_and_a_failing_predicate(repo, fakes, ledger,
                                                                         monkeypatch):
    calls, _ = ledger
    monkeypatch.setenv("FAKE_BANDIT", "findings")
    head = _pr(repo, {"backend/app/x.py": "x = 2\n"})
    assert _main(repo, head) == 1
    (upd,) = _receipts(calls)
    assert upd["head_commit"] == head
    pred = upd["evidence"][0]["predicates"][0]
    assert pred == {"name": "scans_clean", "passed": False, "detail": pred["detail"]}
    assert "failed check bandit backend/" in pred["detail"]


def test_the_script_never_reads_the_ledger(repo, fakes, ledger, monkeypatch):
    """AC2 sabotage: attest whenever the live cell is clean_at_sha. Nothing here asks — so an
    empty pip-audit row some other credential posted cannot make a run with no output pass."""
    calls, _ = ledger
    monkeypatch.setenv("FAKE_PIP_AUDIT", "neterror")
    head = _pr(repo, {"backend/app/x.py": "x = 2\n"})
    _main(repo, head)
    assert {n for n, _ in calls} <= {"record_scan", "update_item"}
    assert _receipts(calls)[0]["evidence"][0]["predicates"][0]["passed"] is False


@pytest.fixture()
def foreign_ledger(monkeypatch):
    """A ledger that refuses `unauthorized` for ids in `foreign`, as the server does for an
    item in a project the gate key cannot write."""
    calls: list[tuple[str, dict]] = []
    foreign: set[str] = set()

    def call_tool(url, key, name, arguments, *, timeout=15.0):
        calls.append((name, arguments))
        if name == "update_item" and arguments.get("id") in foreign:
            raise attest_ci.OutOfScope(f"{arguments['id']}: graphban refused the write")

    monkeypatch.setenv("GRAPHBAN_URL", "https://example.invalid")
    monkeypatch.setenv("GRAPHBAN_GATE_KEY", "gb_sk_x")
    monkeypatch.setattr(attest_ci, "call_tool", call_tool)
    # `items_on_branch` asks the server too, and would resolve example.invalid for real
    # (GRPH-2387). It is the unreachable server: nothing recorded on the branch.
    monkeypatch.setattr(attest_ci, "_search_items", lambda *a, **k: [])
    return calls, foreign


def test_a_foreign_id_in_the_pr_text_does_not_fail_a_clean_scan(repo, fakes, foreign_ledger,
                                                                capsys):
    """GRPH-1607: a PR body quoting `SA-1095` from its item turned a clean scan red."""
    calls, foreign = foreign_ledger
    foreign.add("SA-1095")
    head = _pr(repo, {"backend/app/x.py": "x = 2\n"})
    rc = scan_ci.main(["--repo", str(repo), "--base", repo.base, "--head", head,
                       "--branch", "gb/x", "--text", "GRPH-1110: SA-1095 only removed it"])
    assert rc == 0
    assert [a["id"] for a in _receipts(calls)] == ["GRPH-1110", "SA-1095"]
    assert "belongs to another project" in capsys.readouterr().out


def test_every_id_refused_still_fails_as_a_broken_key_would(repo, fakes, foreign_ledger):
    _, foreign = foreign_ledger
    foreign.add("SA-1095")
    head = _pr(repo, {"backend/app/x.py": "x = 2\n"})
    rc = scan_ci.main(["--repo", str(repo), "--base", repo.base, "--head", head,
                       "--branch", "gb/x", "--text", "Attests: SA-1095"])
    assert rc == 1


def test_a_failed_scan_row_post_does_not_change_the_attestation(repo, fakes, ledger, capsys):
    calls, failing = ledger
    head = _pr(repo, {"backend/app/x.py": "x = 2\n"})
    failing.add("record_scan")
    assert _main(repo, head) == 0
    assert "scan row not recorded" in capsys.readouterr().out
    assert _receipts(calls)[0]["evidence"][0]["predicates"][0]["passed"] is True


def test_rows_carry_category_and_the_component_root_and_come_before_the_attestation(
        repo, fakes, ledger, monkeypatch):
    """Explicit category (D5's 422 is never met), recorded at the root (a nested row would not
    cover the component), and recorded first: a run that dies after its rows leaves no
    attestation, which the merge reads as "CI has not attested"."""
    calls, _ = ledger
    monkeypatch.setenv("FAKE_BANDIT", "crash")
    head = _pr(repo, {"backend/app/x.py": "x = 2\n"})
    _main(repo, head)
    names = [n for n, _ in calls]
    assert names == ["record_scan", "update_item"]  # bandit never ran: no row for it
    row = calls[0][1]
    assert row["scanner_id"] == "pip-audit"
    assert row["path"] == "backend/"
    assert row["scanned_sha"] == head
    assert row["category"] == "security"
    assert row["findings"] == []
    assert row["result"] == "complete"


def test_open_work_stale_graph_and_failing_tests_are_not_inputs(repo, fakes):
    """AC5: only the security tools run. A failing pytest gates through suite_green."""
    head = _pr(repo, {"backend/app/x.py": "x = 2\n"})
    v = _eval(repo, head)
    assert v.passed
    assert {r.tool for r in v.results} <= {"pip-audit", "bandit", "npm-audit"}


def test_the_job_summary_carries_the_detail(repo, fakes, tmp_path, monkeypatch):
    summary = tmp_path / "summary.md"
    monkeypatch.setenv("GITHUB_STEP_SUMMARY", str(summary))
    monkeypatch.setenv("FAKE_BANDIT", "findings")
    head = _pr(repo, {"backend/app/x.py": "x = 2\n"})
    _main(repo, head)
    text = summary.read_text()
    assert "scans_clean` FAILED" in text
    assert "failed check bandit backend/" in text


def test_a_failing_scans_clean_does_not_void_suite_green(repo, fakes, ledger, monkeypatch):
    """Sabotage: put both predicates on one receipt, and a feature PR with a findings-bearing
    dependency loses `suite_green` — `valid_attestations` admits a receipt only when EVERY
    predicate on it passed."""
    from app.services import items as items_svc

    calls, _ = ledger
    monkeypatch.setenv("FAKE_BANDIT", "findings")
    head = _pr(repo, {"backend/app/x.py": "x = 2\n"})
    _main(repo, head)
    scans = _receipts(calls)[0]["evidence"][0]
    suite = attest_ci.attestation(commit=head, branch="gb/x")
    stored = items_svc.normalize_evidence([suite, scans])
    assert "suite_green" in items_svc.attested_predicates(stored, commit=head)
    assert "scans_clean" not in items_svc.attested_predicates(stored, commit=head)
    assert len(scans["predicates"]) == 1


def _latest_scans_clean(stored, head):
    """The reading GRPH-1111's merge gate makes: the LAST `scans_clean` verdict for `head`,
    in ledger (insertion) order."""
    verdicts = [p["passed"] for r in stored
                if r.get("kind") == "attestation" and r.get("commit") == head
                for p in r.get("predicates") or [] if p.get("name") == "scans_clean"]
    return verdicts[-1] if verdicts else None


def test_every_run_attempt_is_a_distinct_receipt_kept_in_order(repo, fakes, ledger,
                                                                 monkeypatch):
    """GRPH-1113. Every re-run shares `github.run_id`, and `append_evidence` drops a receipt
    identical to one already stored. Sabotage: drop the attempt from `run_ref`, and pass →
    fail (re-run) → pass (manual re-run) for one head stores pass, fail — the third receipt
    equals the first — so the latest verdict is a fail and the merge stays refused."""
    from app.services import items as items_svc

    calls, _ = ledger
    head = _pr(repo, {"backend/app/x.py": "x = 2\n"})
    run = "https://github.com/o/r/actions/runs/42"
    for attempt, bandit in (("1", "clean"), ("2", "findings"), ("3", "clean")):
        monkeypatch.setenv("FAKE_BANDIT", bandit)
        _main(repo, head, "--run-url", run, "--run-attempt", attempt)

    stored: list[dict] = []
    for upd in _receipts(calls):
        stored = items_svc.append_evidence(stored, upd["evidence"])

    assert _latest_scans_clean(stored, head) is True
    assert [r["predicates"][0]["passed"] for r in stored] == [True, False, True]
    assert [r["run_ref"] for r in stored] == [f"{run}/attempts/{n}" for n in "123"]


def test_the_attempt_defaults_from_the_actions_environment(repo, fakes, ledger, monkeypatch):
    """The workflow passes only `--run-url`; Actions sets GITHUB_RUN_ATTEMPT on every step."""
    calls, _ = ledger
    monkeypatch.setenv("GITHUB_RUN_ATTEMPT", "4")
    head = _pr(repo, {"backend/app/x.py": "x = 2\n"})
    _main(repo, head, "--run-url", "https://ci/runs/9")
    assert _receipts(calls)[0]["evidence"][0]["run_ref"] == "https://ci/runs/9/attempts/4"


def test_suite_green_carries_the_attempt_too():
    """Same exposure: `suite_green` is built by the same `receipt`, so re-runs of one run at
    one head must not collapse into a single receipt there either."""
    a = attest_ci.attestation(commit="c" * 40, branch="gb/x", run_url="https://ci/runs/9",
                              run_attempt="1")
    b = attest_ci.attestation(commit="c" * 40, branch="gb/x", run_url="https://ci/runs/9",
                              run_attempt="2")
    assert a["run_ref"] == "https://ci/runs/9/attempts/1"
    assert a != b
    assert attest_ci.attestation(commit="c" * 40, branch="gb/x",
                                 run_url="https://ci/runs/9")["run_ref"] == "https://ci/runs/9"


# ---- AC 11: the job --------------------------------------------------------------------

def _jobs():
    return yaml.safe_load(WORKFLOW.read_text())["jobs"]


def test_the_security_scans_job_is_not_part_of_the_required_check():
    """Sabotage: make it required, and a feature PR with a findings-bearing dependency is
    blocked at the forge — the gate belongs to the fleet merge into the release ref."""
    jobs = _jobs()
    job = jobs["security-scans"]
    assert job["name"] == "Security scans"
    assert "security-scans" not in jobs["ci"]["needs"]
    assert "needs" not in job or "ci" not in job["needs"]


def test_the_job_scans_the_head_with_full_history_and_cancels_older_runs():
    job = _jobs()["security-scans"]
    checkout = next(s for s in job["steps"] if str(s.get("uses", "")).startswith(
        "actions/checkout"))
    assert checkout["with"]["fetch-depth"] == 0
    assert checkout["with"]["ref"] == "${{ github.event.pull_request.head.sha }}"
    assert job["concurrency"]["cancel-in-progress"] is True
    assert "pull_request.number" in job["concurrency"]["group"]
    step = next(s for s in job["steps"] if "scan_ci.py" in (s.get("run") or ""))
    assert step["env"]["HEAD_SHA"] == "${{ github.event.pull_request.head.sha }}"
    assert step["env"]["BASE_SHA"] == "${{ github.event.pull_request.base.sha }}"
    assert "graphban-ledger" in job["runs-on"]


def test_a_bare_body_mention_gets_no_scans_clean(repo, fakes, foreign_ledger, monkeypatch,
                                                 capsys):
    """GRPH-1541: #1597 attached `scans_clean` to GRPH-1536 from a body mention on another
    branch. Only the title, the branch, a closing reference or `Attests:` binds."""
    calls, _ = foreign_ledger
    monkeypatch.setattr(attest_ci, "_search_items", lambda *a, **k: [])
    head = _pr(repo, {"backend/app/x.py": "x = 2\n"})
    rc = scan_ci.main(["--repo", str(repo), "--base", repo.base, "--head", head,
                       "--branch", "docs/standing-decisions", "--title", "Docs only",
                       "--body", "GRPH-1536 has worked examples. Fixes GRPH-1110."])
    assert rc == 0
    assert [a["id"] for a in _receipts(calls)] == ["GRPH-1110"]
    assert "GRPH-1536: only mentioned in the PR body" in capsys.readouterr().out


# ---- backend selection (GRPH-3610) ------------------------------------------------------

def _git_repo(tmp_path):
    def g(*a):
        return subprocess.run(["git", *a], cwd=tmp_path, check=True, capture_output=True,
                              text=True).stdout.strip()
    files = {
        "backend/app/__init__.py": "",
        "backend/app/services/__init__.py": "",
        "backend/app/services/items.py": "from app.services import util\n",
        "backend/app/services/util.py": "X = 1\n",
        "backend/app/services/orphan.py": "def _private(): return 1\n",
        "backend/tests/conftest.py":
            'PROJECT_GUARD_FILES = frozenset({"test_guard.py"})\n',
        "backend/tests/test_guard.py": "def test_g(): pass\n",
        "backend/tests/test_items.py": "from app.services import items\n",
        "backend/tests/test_other.py": "def test_o(): pass\n",
    }
    for rel, text in files.items():
        p = tmp_path / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(text)
    g("init", "-q")
    g("-c", "user.name=t", "-c", "user.email=t@t", "add", "-A")
    g("-c", "user.name=t", "-c", "user.email=t@t", "commit", "-qm", "init")
    return g("rev-parse", "HEAD")


def _map(commit, **files):
    return {"commit": commit, "recorded_at": 1000.0,
            "engines": {"sqlite": 3, "postgres": 4}, "shards": 7,
            "files": {"backend/app/services/" + k: v for k, v in files.items()}}


def test_backend_plan_selects_own_tests_and_every_guard_with_reasons(tmp_path):
    head = _git_repo(tmp_path)
    m = _map(head, **{"items.py": ["backend/tests/test_items.py"], "util.py": [],
                      "orphan.py": ["backend/tests/test_other.py"]})
    plan = scan_ci.backend_plan(tmp_path, ["backend/app/services/util.py"], test_map=m,
                                head=head, now=2000.0)
    assert plan["mode"] == "select"
    by = {t["path"]: t for t in plan["tests"]}
    # test_items imports items, which imports util: found through the chain.
    assert "imports backend/app/services/util.py" in by["backend/tests/test_items.py"]["reasons"][0]
    assert "guard" in by["backend/tests/test_guard.py"]["reasons"][0]
    assert "backend/tests/test_other.py" not in by
    assert all(t["engines"] == ["sqlite", "postgres"] for t in plan["tests"])


def test_backend_plan_private_helper_selects_every_test_that_ran_the_file(tmp_path):
    head = _git_repo(tmp_path)
    m = _map(head, **{"orphan.py": ["backend/tests/test_other.py", "backend/tests/test_items.py"]})
    plan = scan_ci.backend_plan(tmp_path, ["backend/app/services/orphan.py"], test_map=m,
                                head=head, now=2000.0)
    paths = {t["path"] for t in plan["tests"]}
    assert {"backend/tests/test_other.py", "backend/tests/test_items.py"} <= paths


def test_backend_plan_changed_test_file_is_selected(tmp_path):
    head = _git_repo(tmp_path)
    plan = scan_ci.backend_plan(tmp_path, ["backend/tests/test_other.py"],
                                test_map=_map(head), head=head, now=2000.0)
    other = next(t for t in plan["tests"] if t["path"].endswith("test_other.py"))
    assert other["reasons"] == ["changed in this diff"]


@pytest.mark.parametrize("path,rule", [
    ("backend/alembic/versions/0001_x.py", "migration"),
    ("backend/pyproject.toml", "dependencies"),
    ("backend/uv.lock", "dependencies"),
    ("backend/tests/conftest.py", "shared test setup"),
    ("scripts/scan_ci.py", "selection"),
    (".github/workflows/ci.yml", "ci workflow"),
    ("backend/app/services/brand_new.py", "unknown file"),
])
def test_backend_plan_runs_everything_and_names_the_rule(tmp_path, path, rule):
    head = _git_repo(tmp_path)
    plan = scan_ci.backend_plan(tmp_path, [path], test_map=_map(head, **{"items.py": []}),
                                head=head, now=2000.0)
    assert plan["mode"] == "full" and plan["rule"] == rule and rule in plan["reasons"][0]


def test_backend_plan_missing_or_stale_map_runs_everything(tmp_path):
    head = _git_repo(tmp_path)
    f = ["backend/app/services/util.py"]
    assert scan_ci.backend_plan(tmp_path, f, test_map=None, head=head)["rule"] == "stale or missing map"
    old = _map(head, **{"util.py": []})
    plan = scan_ci.backend_plan(tmp_path, f, test_map=old, head=head, now=1000.0 + 30 * 86400)
    assert plan["mode"] == "full" and "days old" in plan["reasons"][0]
    foreign = _map("0" * 40, **{"util.py": []})
    plan = scan_ci.backend_plan(tmp_path, f, test_map=foreign, head=head, now=2000.0)
    assert plan["mode"] == "full" and "ancestor" in plan["reasons"][0]


@pytest.mark.parametrize("change", [
    {"engines": None}, {"shards": None},
    {"engines": {"sqlite": 3}, "shards": 3},              # one engine only
    {"engines": {"sqlite": 3, "postgres": 0}, "shards": 3},
    {"engines": {"sqlite": 3, "postgres": 4}, "shards": 6},  # a shard short of its own count
    {"engines": ["sqlite", "postgres"], "shards": 7},
])
def test_a_map_that_does_not_say_every_shard_passed_runs_everything(tmp_path, change):
    """A map made from part of a run names too few tests and looks like any other map.
    `combine_shards` writes the shard count and the engines only for a complete run, so a
    map without them, or with them short, is refused and the plan runs everything.

    Sabotage: drop the `engines` check from `_map_problem`.
    """
    head = _git_repo(tmp_path)
    good = _map(head, **{"util.py": []})
    f = ["backend/app/services/util.py"]
    assert scan_ci.backend_plan(tmp_path, f, test_map=good, head=head, now=2000.0)["mode"] == "select"
    bad = {k: v for k, v in {**good, **change}.items() if v is not None}
    plan = scan_ci.backend_plan(tmp_path, f, test_map=bad, head=head, now=2000.0)
    assert plan["mode"] == "full" and plan["rule"] == "stale or missing map"
    assert "does not say every shard of sqlite and postgres passed" in plan["reasons"][0]


def test_every_project_wide_test_carries_the_guard_marker():
    assert scan_ci.unmarked_guards(REPO) == []


def test_a_new_route_listing_test_without_the_marker_fails_the_check(tmp_path):
    _git_repo(tmp_path)
    (tmp_path / "backend/tests/test_new_routes.py").write_text(
        "def test_all():\n    for r in app.routes:\n        pass\n")
    assert scan_ci.unmarked_guards(tmp_path) == ["test_new_routes.py"]


@pytest.mark.parametrize("name,body", [
    ("test_new_tools.py", "def test_all():\n    names = {t['name'] for t in TOOLS}\n"),
    ("test_new_locks.py", "def test_lock():\n    open('backend/uv.lock').read()\n"),
    ("test_new_docs.py", "def test_docs():\n    from pathlib import Path\n"
                         "    for p in Path('docs').glob('*.md'):\n        p.read_text()\n"),
    ("test_new_generated.py",
     "def test_gen():\n    open('scripts/gen_playbooks.py').read()\n"),
])
def test_a_new_project_wide_test_of_each_kind_without_the_marker_fails(tmp_path, name, body):
    _git_repo(tmp_path)
    (tmp_path / "backend/tests" / name).write_text(body)
    assert scan_ci.unmarked_guards(tmp_path) == [name]


def test_committed_file_checks_are_on_the_guard_list():
    marked = scan_ci.guard_files(REPO)
    for name in ("test_playbooks.py", "test_subagent_fleet.py", "test_docs_completeness.py",
                 "test_docs_sync.py", "test_tool_tiers.py", "test_refusals.py"):
        assert name in marked


def test_removing_the_guard_rule_drops_guards_from_the_selection(tmp_path, monkeypatch):
    head = _git_repo(tmp_path)
    f = ["backend/tests/test_other.py"]
    kw = dict(test_map=_map(head), head=head, now=2000.0)
    assert any(t["path"].endswith("test_guard.py")
               for t in scan_ci.backend_plan(tmp_path, f, **kw)["tests"])
    (tmp_path / "backend/tests/conftest.py").write_text("PROJECT_GUARD_FILES = frozenset()\n")
    assert not any(t["path"].endswith("test_guard.py")
                   for t in scan_ci.backend_plan(tmp_path, f, **kw)["tests"])


def test_an_unresolved_map_entry_runs_everything(tmp_path):
    head = _git_repo(tmp_path)
    m = _map(head, **{"util.py": ["not-a-test"]})
    plan = scan_ci.backend_plan(tmp_path, ["backend/app/services/util.py"], test_map=m,
                                head=head, now=2000.0)
    assert plan["mode"] == "full" and plan["rule"] == "unresolved map context"


def test_coverage_context_that_is_not_a_test_file_is_an_error():
    assert scan_ci.test_path_from_context(
        "tests/test_uses_fixture.py::test_uses_fixture|setup"
    ) == "backend/tests/test_uses_fixture.py"
    with pytest.raises(scan_ci.DiffError, match="does not resolve"):
        scan_ci.test_path_from_context("test_uses_fixture")


def _recorded_run(tmp_path):
    """A real pytest-cov run in which a fixture calls app code. Returns the data file."""
    (tmp_path / "app").mkdir()
    (tmp_path / "tests").mkdir()
    (tmp_path / "app" / "__init__.py").write_text("")
    (tmp_path / "app" / "mod.py").write_text(
        "def helper():\n    return 1\ndef cleanup():\n    return 2\n")
    (tmp_path / "tests" / "conftest.py").write_text(
        "import pytest\nfrom app.mod import helper, cleanup\n"
        "@pytest.fixture\ndef primed():\n    v = helper()\n    yield v\n    cleanup()\n")
    (tmp_path / "tests" / "test_uses_fixture.py").write_text(
        "def test_uses_fixture(primed):\n    assert primed == 1\n")
    env = {**os.environ, "PYTHONPATH": str(tmp_path), "COVERAGE_FILE": str(tmp_path / ".coverage")}
    ran = subprocess.run(
        [sys.executable, "-m", "pytest", "-q", "tests/test_uses_fixture.py",
         "--cov=app", "--cov-context=test", "--cov-report="],
        cwd=tmp_path, env=env, capture_output=True, text=True)
    assert ran.returncode == 0, ran.stdout + ran.stderr
    return str(tmp_path / ".coverage")


def test_map_from_coverage_credits_fixture_setup_and_teardown(tmp_path):
    """A real pytest-cov run: the fixture calls app code, and the map names the test file."""
    part = scan_ci.map_from_coverage(_recorded_run(tmp_path), commit="abc123",
                                     engine="sqlite", shard="2/3")
    assert part["files"]["backend/app/mod.py"] == ["backend/tests/test_uses_fixture.py"]
    assert (part["commit"], part["engine"], part["shard"], part["of"]) == ("abc123", "sqlite", 2, 3)
    assert part["tests"] == 1


def test_a_shard_that_recorded_no_test_has_no_part(tmp_path):
    """Coverage that recorded nothing would read as "no test ran this file", for every file."""
    import coverage
    empty = coverage.CoverageData(basename=str(tmp_path / "empty.dat"))
    empty.add_lines({str(tmp_path / "backend/app/mod.py"): [1]})  # import time, no test
    empty.write()
    with pytest.raises(scan_ci.DiffError, match="recorded no test"):
        scan_ci.map_from_coverage(str(tmp_path / "empty.dat"), commit="c", engine="sqlite",
                                  shard="1/3")
    for engine, shard in (("mysql", "1/3"), ("sqlite", "4/3"), ("sqlite", "one")):
        with pytest.raises(scan_ci.DiffError):
            scan_ci.map_from_coverage(str(tmp_path / "empty.dat"), commit="c", engine=engine,
                                      shard=shard)


ALL_SHARDS = [("sqlite", n, 3) for n in (1, 2, 3)] + [("postgres", n, 4) for n in (1, 2, 3, 4)]


def _shard_parts(root, commit="deadbeef", shards=ALL_SHARDS):
    """The parts the seven shard jobs upload, laid out as download-artifact leaves them."""
    for engine, n, of in shards:
        d = root / f"backend-test-map-shard-{engine}-{n}"
        d.mkdir(parents=True)
        (d / "shard.json").write_text(json.dumps({
            "commit": commit, "engine": engine, "shard": n, "of": of, "tests": 1,
            "files": {"backend/app/mod.py": [f"backend/tests/test_{engine}_{n}.py"],
                      f"backend/app/{engine}_{n}.py": ["backend/tests/test_shared.py"]}}))
    return root


def test_record_map_joins_every_shard_and_says_what_it_holds(tmp_path):
    out = tmp_path / "map.json"
    recorded = scan_ci.record_map(str(_shard_parts(tmp_path / "parts")), str(out),
                                  commit="deadbeef", recorded_at=1234.0)
    loaded = json.loads(out.read_text())
    assert loaded == recorded
    assert (loaded["commit"], loaded["recorded_at"]) == ("deadbeef", 1234.0)
    assert loaded["engines"] == {"sqlite": 3, "postgres": 4} and loaded["shards"] == 7
    # A file's tests are the union over the shards that ran it.
    assert loaded["files"]["backend/app/mod.py"] == sorted(
        f"backend/tests/test_{e}_{n}.py" for e, n, _ in ALL_SHARDS)
    assert loaded["files"]["backend/app/postgres_4.py"] == ["backend/tests/test_shared.py"]


@pytest.mark.parametrize("failed", ALL_SHARDS, ids=lambda s: f"{s[0]}-{s[1]}")
def test_one_failed_shard_and_no_map_is_written(tmp_path, failed, capsys):
    """GRPH-3610 bounce. A shard whose pytest step failed uploads no part. With any one of
    the seven missing, nothing is written and the command exits 1, so the upload step after
    it does not run and a later plan finds no map.

    Sabotage: make `combine_shards` join whatever parts are there.
    """
    parts = _shard_parts(tmp_path / "parts", shards=[s for s in ALL_SHARDS if s != failed])
    out = tmp_path / "map.json"
    with pytest.raises(scan_ci.DiffError, match=f"missing: {failed[0]} {failed[1]}/{failed[2]}"):
        scan_ci.record_map(str(parts), str(out), commit="deadbeef")
    assert not out.exists()
    rc = scan_ci.main(["--record-map", "--shard-dir", str(parts), "--head", "deadbeef",
                       "--map-out", str(out)])
    assert rc == 1 and not out.exists()
    assert "map not recorded" in capsys.readouterr().err


def test_a_whole_engine_missing_or_a_part_from_another_commit_is_no_map(tmp_path):
    sqlite_only = _shard_parts(tmp_path / "a", shards=[s for s in ALL_SHARDS if s[0] == "sqlite"])
    with pytest.raises(scan_ci.DiffError, match="every postgres shard"):
        scan_ci.combine_shards(str(sqlite_only), commit="deadbeef")
    mixed = _shard_parts(tmp_path / "b")
    stale = mixed / "backend-test-map-shard-postgres-2" / "shard.json"
    stale.write_text(stale.read_text().replace("deadbeef", "0ldc0mm1t"))
    with pytest.raises(scan_ci.DiffError, match="postgres shard 2/4 was recorded at 0ldc0mm1t"):
        scan_ci.combine_shards(str(mixed), commit="deadbeef")
    empty = _shard_parts(tmp_path / "c")
    part = empty / "backend-test-map-shard-sqlite-1" / "shard.json"
    part.write_text(part.read_text().replace('"tests": 1', '"tests": 0'))
    with pytest.raises(scan_ci.DiffError, match="sqlite shard 1/3 names no test"):
        scan_ci.combine_shards(str(empty), commit="deadbeef")
    with pytest.raises(scan_ci.DiffError, match="every sqlite shard"):
        scan_ci.combine_shards(str(tmp_path / "nothing-downloaded"), commit="deadbeef")


def test_the_shard_and_record_steps_run_as_the_workflow_runs_them(tmp_path, capsys):
    """`--shard-map` on a real coverage file, then `--record-map` over the parts, and the
    map that comes out is one `backend_plan` accepts."""
    (tmp_path / "run").mkdir()
    data = _recorded_run(tmp_path / "run")
    parts = tmp_path / "parts"
    for engine, n, of in ALL_SHARDS:
        rc = scan_ci.main(["--shard-map", "--coverage-data", data, "--engine", engine,
                           "--shard", f"{n}/{of}", "--head", "cafe",
                           "--map-out", str(parts / f"{engine}-{n}" / "shard.json")])
        assert rc == 0
    out = tmp_path / "backend-test-map.json"
    assert scan_ci.main(["--record-map", "--shard-dir", str(parts), "--head", "cafe",
                         "--map-out", str(out)]) == 0
    said = json.loads(capsys.readouterr().out.strip().splitlines()[-1])
    assert said["shards"] == 7 and said["engines"] == {"sqlite": 3, "postgres": 4}
    recorded = json.loads(out.read_text())
    assert recorded["files"]["backend/app/mod.py"] == ["backend/tests/test_uses_fixture.py"]
    (tmp_path / "repo").mkdir()
    head = _git_repo(tmp_path / "repo")
    recorded["commit"] = head
    assert scan_ci._map_problem(tmp_path / "repo", recorded, head, recorded["recorded_at"]) == ""
    # A data file that is not there is an error and writes no part. It used to give a map
    # with no files and exit 0.
    bad = tmp_path / "bad" / "shard.json"
    assert scan_ci.main(["--shard-map", "--coverage-data", str(tmp_path / "absent.dat"),
                         "--engine", "sqlite", "--shard", "1/3", "--head", "cafe",
                         "--map-out", str(bad)]) == 1
    assert not bad.exists()
    assert "absent.dat does not exist" in capsys.readouterr().err


DAY = 86400.0


def _edit(repo, path, text):
    """Commit one file to a `_git_repo` tree and return the new head."""
    p = repo / path
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(text)
    for args in (("add", "-A"), ("commit", "-qm", f"edit {path}")):
        subprocess.run(["git", "-c", "user.name=t", "-c", "user.email=t@t", *args], cwd=repo,
                       check=True, capture_output=True)
    return subprocess.run(["git", "rev-parse", "HEAD"], cwd=repo, check=True,
                          capture_output=True, text=True).stdout.strip()


def test_the_daily_recording_is_skipped_when_nothing_under_backend_changed(tmp_path):
    """A recording is the whole backend suite again, so the day is skipped while the last
    map is still right. It is not skipped when the map is near the age a plan refuses,
    when it cannot be found or compared, or when someone forces it.

    Sabotage: make `map_due` return due whenever a last map exists, or never check its age.
    """
    last = _git_repo(tmp_path)
    docs = _edit(tmp_path, "docs/guide.md", "words\n")
    quiet = scan_ci.map_due(tmp_path, last_commit=last, last_recorded_at=0.0, head=docs,
                            now=1 * DAY)
    assert quiet["due"] is False and "nothing under backend/ changed" in quiet["reason"]
    # Still nothing changed, but a plan refuses a map after 7 days: refresh before that.
    old = scan_ci.map_due(tmp_path, last_commit=last, last_recorded_at=0.0, head=docs,
                          now=5.5 * DAY)
    assert old["due"] is True and "days old" in old["reason"]
    assert scan_ci.MAP_REFRESH_DAYS < scan_ci.MAP_MAX_AGE_DAYS - 1
    forced = scan_ci.map_due(tmp_path, last_commit=last, last_recorded_at=0.0, head=docs,
                             now=1 * DAY, force=True)
    assert forced["due"] is True
    changed = _edit(tmp_path, "backend/app/services/util.py", "X = 2\n")
    due = scan_ci.map_due(tmp_path, last_commit=last, last_recorded_at=0.0, head=changed,
                          now=1 * DAY)
    assert due["due"] is True and "1 file(s) under backend/ changed" in due["reason"]
    test_only = scan_ci.map_due(tmp_path, last_commit=changed, last_recorded_at=0.0,
                                head=_edit(tmp_path, "backend/tests/test_new.py", "\n"),
                                now=1 * DAY)
    assert test_only["due"] is True
    for missing in ("", "0" * 40):
        answer = scan_ci.map_due(tmp_path, last_commit=missing, last_recorded_at=0.0,
                                 head=changed, now=1 * DAY)
        assert answer["due"] is True, missing


def test_map_due_prints_the_step_output_the_workflow_reads(tmp_path, capsys, monkeypatch):
    last = _git_repo(tmp_path)
    out = tmp_path / "github_output"
    monkeypatch.setenv("GITHUB_OUTPUT", str(out))
    recorded = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(time.time() - 3600))
    rc = scan_ci.main(["--map-due", "--repo", str(tmp_path), "--head", last,
                       "--last-commit", last, "--last-recorded", recorded])
    assert rc == 0
    lines = out.read_text().splitlines()
    assert lines[0] == "due=false" and lines[1].startswith("reason=nothing under backend/")
    assert capsys.readouterr().out.splitlines() == lines
    # No last map (the lookup failed or there is none yet): both values arrive empty.
    out.write_text("")
    assert scan_ci.main(["--map-due", "--repo", str(tmp_path), "--head", last,
                         "--last-commit", "", "--last-recorded", ""]) == 0
    assert out.read_text().splitlines()[0] == "due=true"
    out.write_text("")
    assert scan_ci.main(["--map-due", "--repo", str(tmp_path), "--head", last,
                         "--last-commit", last, "--last-recorded", recorded, "--force"]) == 0
    assert out.read_text().splitlines()[0] == "due=true"
    out.write_text("")
    assert scan_ci.main(["--map-due", "--repo", str(tmp_path), "--head", last,
                         "--last-commit", last, "--last-recorded", "yesterday"]) == 0
    assert out.read_text().splitlines()[0] == "due=true"
    assert len(out.read_text().splitlines()) == 2, "a reason must stay on one line"


def test_a_pure_test_passes_in_a_recording_run(tmp_path):
    """THE CALL: a real pytest process, this repository's conftest, a pure test, and
    `--cov-context=test`. Before the fix every pure test errored at its teardown switch
    ("Database access in a pure test (sqlite3.connect)") and the worker ended with an
    INTERNALERROR, so a recording could not pass. The second inner test shows the guard
    still refuses a database call made by anything else.

    Sabotage: remove the `coverage.sqlitedb` exemption from conftest's `_database_refused`.
    """
    import coverage
    (tmp_path / "conftest.py").write_text(
        "raise RuntimeError('the inner pytest looked above its --confcutdir')\n")
    root = tmp_path / "inner"
    root.mkdir()
    case = root / "test_pure_case.py"
    case.write_text(textwrap.dedent('''
        import sqlite3

        import pytest

        from app import hashing


        @pytest.mark.pure
        def test_pure_and_recorded():
            assert hashing.content_hash("x") != hashing.content_hash("y")


        @pytest.mark.pure
        def test_the_guard_still_refuses_a_database_call(database_refusals):
            with pytest.raises(pytest.fail.Exception):
                sqlite3.connect(":memory:")
            assert database_refusals.take() == ["sqlite3.connect"]
    '''))
    env = dict(os.environ)
    # Its own database and coverage file, and no xdist worker identity: a second, serial run.
    env["DATABASE_URL"] = f"sqlite:///{tmp_path / 'inner.db'}"
    env["COVERAGE_FILE"] = str(tmp_path / "coverage.dat")
    for name in ("PYTEST_XDIST_WORKER", "PYTEST_XDIST_WORKER_COUNT", "GRAPHBAN_TEST_SHARD",
                 "GB_SCHEMA_PROBE_DIR", "GB_STACKDUMP_DIR", "PYTEST_CURRENT_TEST",
                 "COVERAGE_PROCESS_START", "COVERAGE_PROCESS_CONFIG"):
        env.pop(name, None)
    run = subprocess.run(
        [sys.executable, "-m", "pytest", "-q", "-p", "tests.conftest", "-p", "no:cacheprovider",
         "-p", "no:xdist", "--rootdir", str(root), "--confcutdir", str(root), "-c", os.devnull,
         "--cov=app", "--cov-context=test", "--cov-report=", str(case)],
        cwd=REPO / "backend", env=env, capture_output=True, text=True, timeout=240)
    out = run.stdout + run.stderr
    assert run.returncode == 0, out
    assert "2 passed" in out and "INTERNALERROR" not in out, out
    data = coverage.CoverageData(basename=str(tmp_path / "coverage.dat"))
    data.read()
    assert any(c.endswith("::test_pure_and_recorded|run") for c in data.measured_contexts())


@pytest.mark.pure
def test_a_recording_run_writes_coverage_data_inside_a_pure_test(tmp_path, database_refusals):
    """GRPH-3610: `--cov-context=test` has coverage open its data file at every test's setup,
    call and teardown. The pure guard refused that as a database call, so each of the
    suite's pure tests errored in a recording run and its shard could never pass.

    Coverage's own file goes through; any other caller is refused as before.

    Sabotage: remove the `coverage.sqlitedb` exemption from conftest's `_database_refused`.
    """
    import sqlite3

    import coverage
    data = coverage.CoverageData(basename=str(tmp_path / "coverage.dat"))
    data.set_context("tests/test_x.py::test_y|run")
    data.add_lines({str(tmp_path / "app" / "mod.py"): [1, 2]})
    data.write()
    assert database_refusals.take() == []
    assert (tmp_path / "coverage.dat").exists()
    with pytest.raises(pytest.fail.Exception, match="Database access in a pure test"):
        sqlite3.connect(":memory:")
    assert database_refusals.take() == ["sqlite3.connect"]


def test_backend_history_replays_recent_commits(tmp_path):
    head = _git_repo(tmp_path)
    summary = scan_ci.backend_history(tmp_path, limit=5, ref=head, now=2000.0)
    assert summary["commits"] >= 1
    assert "median_selected" in summary and "unknown_file" in summary
    assert summary["map"] == "app files only" and summary["map_files"] == 0
    assert "median_selected_not_only_imports" in summary
    assert summary["rows"][0]["commit"] == head


def test_backend_history_with_a_recorded_map_counts_what_imports_add(tmp_path):
    """The replay a reviewer repeats with the map of a real recording. It also counts each
    plan without the tests that are there only through imports, so the two rules can be
    told apart on real history."""
    first = _git_repo(tmp_path)
    head = _edit(tmp_path, "backend/app/services/util.py", "X = 2\n")
    recorded = _map(first, **{"util.py": ["backend/tests/test_other.py"], "items.py": []})
    summary = scan_ci.backend_history(tmp_path, limit=1, test_map=recorded, ref=head, now=2000.0)
    assert summary["map"] == "recorded" and summary["map_commit"] == first
    assert summary["map_files"] == 2 and summary["selected"] == 1
    # test_other ran util.py, test_guard is a guard, test_items only imports it.
    assert summary["median_selected"] == 3
    assert summary["median_selected_not_only_imports"] == 2
