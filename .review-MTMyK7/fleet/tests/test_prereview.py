"""`gbfleet prereview`: the trunk and bandit checks a child runs before its own move to review (GRPH-2903).

Sabotage: make `worktree.prereview` skip `conflicted_paths` and the conflict test fails;
make `bandit_findings` ignore `exclude_dirs` and the exclude test fails; make it return []
when bandit is missing and the not-run test fails.
"""
from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

from gbfleet import cli
from gbfleet import worktree as wt_mod
from gbfleet.seat import (
    BATCH_INSTRUCTION, BOUND_INSTRUCTION, BOUND_ONLY_INSTRUCTION, INSTRUCTION, PREREVIEW,
)

_CFG = ["-c", "user.email=a@b.c", "-c", "user.name=t"]

_BANDIT_TOML = """[tool.bandit]
exclude_dirs = ["tests", "migrations"]
"""


def _git(repo: Path, *args: str) -> str:
    done = subprocess.run(["git", *args], cwd=repo, capture_output=True, text=True)
    assert done.returncode == 0, f"git {args}: {done.stderr}"
    return done.stdout


def _commit(repo: Path, files: dict[str, str], message: str) -> None:
    for name, text in files.items():
        path = repo / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text)
    _git(repo, "add", "-A")
    _git(repo, *_CFG, "commit", "-qm", message)


def _origin_and_clone(tmp_path: Path) -> tuple[Path, Path]:
    origin = tmp_path / "origin.git"
    subprocess.run(["git", "init", "-q", "--bare", "-b", "main", str(origin)], check=True)
    repo = tmp_path / "clone"
    subprocess.run(["git", "clone", "-q", str(origin), str(repo)], check=True)
    _commit(repo, {"docs/mcp.md": "| row | old |\n", "pkg/pyproject.toml": _BANDIT_TOML,
                   "pkg/src/ok.py": "x = 1\n"}, "base")
    _git(repo, "push", "-q", "origin", "main")
    _git(repo, "remote", "set-head", "origin", "main")
    _git(repo, "checkout", "-q", "-b", "gb/w-1")
    return origin, repo


def _trunk_moves(origin: Path, tmp_path: Path, files: dict[str, str]) -> None:
    other = tmp_path / "other"
    subprocess.run(["git", "clone", "-q", str(origin), str(other)], check=True)
    _commit(other, files, "trunk moves")
    _git(other, "push", "-q", "origin", "main")


def _fake_bandit(tmp_path: Path, results: list[dict], errors: list[dict] | None = None,
                 log: Path | None = None) -> list[str]:
    """A bandit stand-in run as `[python, script]`: logs its argv and prints the JSON given."""
    script = tmp_path / "fake_bandit.py"
    script.write_text(
        "import json, os, sys\n"
        f"log = {str(log)!r}\n"
        "if log != 'None':\n"
        "    open(log, 'a').write(json.dumps({'cwd': os.getcwd(), 'argv': sys.argv[1:]}) + '\\n')\n"
        f"print(json.dumps({{'results': {results!r}, 'errors': {errors or []!r}}}))\n"
    )
    return [sys.executable, str(script)]


def test_a_conflict_with_a_freshly_fetched_trunk_names_the_files(tmp_path):
    origin, repo = _origin_and_clone(tmp_path)
    _commit(repo, {"docs/mcp.md": "| row | mine |\n"}, "branch edits the row")
    # The trunk moves AFTER the clone last fetched: only a fresh fetch can see the conflict.
    _trunk_moves(origin, tmp_path, {"docs/mcp.md": "| row | theirs |\n"})
    got = wt_mod.prereview(repo, bandit=_fake_bandit(tmp_path, []))
    assert got.ref == "origin/main"
    assert got.conflicts == ["docs/mcp.md"]
    assert got.blocked
    text = cli.prereview_report(got)
    assert "docs/mcp.md" in text and "merge origin/main in" in text


def test_a_bandit_finding_is_returned_with_file_line_and_rule(tmp_path):
    _origin, repo = _origin_and_clone(tmp_path)
    _commit(repo, {"pkg/src/secret.py": 'password = "hunter2"\n'}, "adds a module")
    log = tmp_path / "bandit.log"
    fake = _fake_bandit(tmp_path, [{"filename": "src/secret.py", "line_number": 1,
                                    "test_id": "B105",
                                    "issue_text": "Possible hardcoded password"}], log=log)
    got = wt_mod.prereview(repo, bandit=fake)
    assert got.conflicts == []
    assert got.findings == ["pkg/src/secret.py:1 B105 Possible hardcoded password"]
    assert got.blocked
    ran = json.loads(log.read_text().splitlines()[0])
    # Run from the component, at its config, on the changed file only.
    assert Path(ran["cwd"]).resolve() == (repo / "pkg").resolve()
    assert ran["argv"][:2] == ["-c", "pyproject.toml"]
    assert ran["argv"][-1] == "src/secret.py"
    assert "pkg/src/secret.py:1 B105" in cli.prereview_report(got)


def test_files_under_the_components_exclude_dirs_are_not_scanned(tmp_path):
    _origin, repo = _origin_and_clone(tmp_path)
    _commit(repo, {"pkg/tests/test_x.py": "assert True\n",
                   "pkg/app/migrations/0001.py": "x = 1\n"}, "excluded only")
    log = tmp_path / "bandit.log"
    got = wt_mod.prereview(repo, bandit=_fake_bandit(tmp_path, [{"filename": "x"}], log=log))
    assert got.findings == [] and got.not_run == []
    assert not log.exists()


def test_files_bandit_could_not_scan_are_not_clean(tmp_path):
    _origin, repo = _origin_and_clone(tmp_path)
    _commit(repo, {"pkg/src/bad.py": "def (:\n"}, "unparseable")
    fake = _fake_bandit(tmp_path, [], errors=[{"filename": "src/bad.py", "reason": "syntax"}])
    got = wt_mod.prereview(repo, bandit=fake)
    assert not got.blocked
    assert got.not_run and "could not scan src/bad.py" in got.not_run[0]


def test_no_bandit_is_reported_as_not_run_never_clean(tmp_path, monkeypatch, capsys):
    _origin, repo = _origin_and_clone(tmp_path)
    _commit(repo, {"pkg/src/new.py": "y = 2\n"}, "python change")
    monkeypatch.setattr(wt_mod, "bandit_argv", lambda: None)
    rc = cli.main(["prereview", "--path", str(repo)])
    out = capsys.readouterr().out
    assert rc == 2
    assert "NOT RUN" in out and "bandit" in out


def test_a_clean_branch_passes(tmp_path, capsys, monkeypatch):
    _origin, repo = _origin_and_clone(tmp_path)
    _commit(repo, {"pkg/src/ok.py": "x = 2\n"}, "clean change")
    monkeypatch.setattr(wt_mod, "bandit_argv", lambda: _fake_bandit(tmp_path, []))
    rc = cli.main(["prereview", "--path", str(repo)])
    assert rc == 0
    assert "merges clean into origin/main" in capsys.readouterr().out


def test_every_worker_brief_tells_the_child_to_run_it_before_review():
    assert "gbfleet prereview" in PREREVIEW
    for tmpl in (INSTRUCTION, BOUND_INSTRUCTION, BOUND_ONLY_INSTRUCTION, BATCH_INSTRUCTION):
        assert PREREVIEW in tmpl


# GRPH-3208: the quick checks a repository declares under [[prereview.check]].

_REPO = Path(__file__).resolve().parents[2]


def _check_script(tmp_path: Path, name: str, body: str) -> str:
    """A check program as a `run` string: this interpreter on a script, POSIX-quoted."""
    import shlex

    script = tmp_path / f"{name}.py"
    script.write_text("import os, sys\n" + body)
    return " ".join(shlex.quote(Path(p).as_posix()) for p in (sys.executable, str(script)))


def _declare(repo: Path, *checks: str) -> None:
    text = "[tests]\ncommand = \"true\"\n\n" + "\n".join(
        "[[prereview.check]]\n" + c for c in checks)
    _commit(repo, {".gbagent.toml": text}, "declare checks")


def _lit(s: str) -> str:
    return "'" + s + "'"


def test_a_failing_declared_check_blocks_and_names_its_file(tmp_path, capsys, monkeypatch):
    _origin, repo = _origin_and_clone(tmp_path)
    run = _check_script(tmp_path, "lint", "print('pkg/src/ok.py:1:1: F821 undefined name x')\n"
                                          "print('Found 1 error.')\nsys.exit(1)\n")
    _declare(repo, f"name = \"lint\"\nrun = {_lit(run)}\npaths = [\"*.py\"]\n")
    _commit(repo, {"pkg/src/ok.py": "x = 2\n"}, "python change")
    monkeypatch.setattr(wt_mod, "bandit_argv", lambda: _fake_bandit(tmp_path, []))
    rc = cli.main(["prereview", "--path", str(repo)])
    out = capsys.readouterr().out
    assert rc == 1
    assert "lint: pkg/src/ok.py:1:1: F821 undefined name x" in out
    assert "declared check(s) CI would fail: lint" in out


def test_a_check_runs_only_when_a_changed_path_calls_for_it(tmp_path):
    _origin, repo = _origin_and_clone(tmp_path)
    log = tmp_path / "ran.log"
    run = _check_script(tmp_path, "web", f"open({str(log)!r}, 'a').write(os.getcwd())\n")
    _declare(repo, f"name = \"typecheck\"\nrun = {_lit(run)}\npaths = [\"web/*\"]\n",
             f"name = \"docs\"\nrun = {_lit(run)}\npaths = [\"docs/*\"]\ncwd = \"docs\"\n")
    _commit(repo, {"docs/mcp.md": "| row | new |\n"}, "docs only")
    got = wt_mod.prereview(repo, bandit=_fake_bandit(tmp_path, []))
    assert got.skipped == ["typecheck"]
    assert got.passed == ["docs"]
    assert not got.blocked and got.not_run == []
    assert Path(log.read_text()).resolve() == (repo / "docs").resolve()
    assert "declared checks passed: docs" in cli.prereview_report(got)


def test_files_placeholder_gets_the_matched_changed_files_relative_to_cwd(tmp_path):
    _origin, repo = _origin_and_clone(tmp_path)
    log = tmp_path / "argv.log"
    run = _check_script(tmp_path, "argv", f"open({str(log)!r}, 'w').write('|'.join(sys.argv[1:]))\n")
    _declare(repo, f"name = \"lint\"\nrun = {_lit(run + ' --x {files}')}\npaths = [\"*.py\"]\n"
                   "cwd = \"pkg\"\n")
    _commit(repo, {"pkg/src/new.py": "y = 1\n", "docs/mcp.md": "| row | z |\n"}, "two files")
    got = wt_mod.prereview(repo, bandit=_fake_bandit(tmp_path, []))
    assert got.passed == ["lint"]
    assert log.read_text() == "--x|" + str(Path("src/new.py"))


def test_a_missing_program_is_not_run_and_never_clean(tmp_path, capsys, monkeypatch):
    _origin, repo = _origin_and_clone(tmp_path)
    _declare(repo, "name = \"committed files\"\nrun = \"./.venv/bin/python -m pytest\"\n",
             "name = \"ghost\"\nrun = \"no-such-program-grph3208 check\"\n")
    _commit(repo, {"docs/mcp.md": "| row | new |\n"}, "change")
    monkeypatch.setattr(wt_mod, "bandit_argv", lambda: _fake_bandit(tmp_path, []))
    rc = cli.main(["prereview", "--path", str(repo)])
    out = capsys.readouterr().out
    assert rc == 2
    assert "NOT RUN — committed files: ./.venv/bin/python is not here" in out
    assert "NOT RUN — ghost: no-such-program-grph3208 is not here" in out
    assert "merges clean" not in out


def test_a_check_that_times_out_is_not_run(tmp_path):
    _origin, repo = _origin_and_clone(tmp_path)
    run = _check_script(tmp_path, "slow", "import time\ntime.sleep(30)\n")
    _declare(repo, f"name = \"slow\"\nrun = {_lit(run)}\ntimeout = 1\n")
    got = wt_mod.prereview(repo, bandit=_fake_bandit(tmp_path, []))
    assert not got.blocked
    assert got.not_run == ["slow: still running after 1s; killed, NOT checked"]


def test_a_malformed_check_is_named_not_run(tmp_path):
    _origin, repo = _origin_and_clone(tmp_path)
    _declare(repo, "name = \"bad\"\npaths = \"*.py\"\nrun = \"x\"\n")
    got = wt_mod.prereview(repo, bandit=_fake_bandit(tmp_path, []))
    assert len(got.not_run) == 1 and got.not_run[0].startswith("bad: malformed")


def test_a_repo_that_declares_none_reads_as_before(tmp_path, capsys, monkeypatch):
    _origin, repo = _origin_and_clone(tmp_path)
    _commit(repo, {".gbagent.toml": "[tests]\ncommand = \"true\"\n", "pkg/src/ok.py": "x = 3\n"},
            "a gbagent file with no prereview table")
    monkeypatch.setattr(wt_mod, "bandit_argv", lambda: _fake_bandit(tmp_path, []))
    rc = cli.main(["prereview", "--path", str(repo)])
    assert rc == 0
    assert capsys.readouterr().out == "prereview: merges clean into origin/main; no bandit findings\n"


def test_this_repository_declares_its_quick_checks_and_gbagent_ignores_them():
    from gbagent import config as gbagent_config

    checks, bad = wt_mod.declared_checks(_REPO)
    assert bad == []
    names = {c.name for c in checks}
    assert {"refusal ratchet", "committed-file checks"} <= names
    committed = next(c for c in checks if c.name == "committed-file checks")
    assert "tests/test_playbooks.py" in committed.argv and committed.cwd == "backend"
    # gbagent reads [tests] and [setup] only: the table must not reach a key it refuses on.
    import tomllib
    doc = tomllib.loads((_REPO / ".gbagent.toml").read_text(encoding="utf-8"))
    assert set(doc) == {"tests", "setup", wt_mod.PREREVIEW_TABLE}
    for entry in doc["setup"]["commands"]:
        gbagent_config.setup_entry(entry)


def test_the_brief_says_what_prereview_covers():
    assert "[[prereview.check]]" in PREREVIEW and "bandit" in PREREVIEW
    assert "not the full suites" in PREREVIEW
