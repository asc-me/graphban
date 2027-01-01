"""Drain worktree setup installs the backend under uv.lock (GRPH-3624).

`[setup]` in .gbagent.toml builds every fleet worktree's venv. A bare install floated to
SQLAlchemy 2.1.10 while the lock and CI have 2.0.51, so builders tested on other versions.
"""
from __future__ import annotations

import tomllib
from pathlib import Path

_TOML = Path(__file__).resolve().parents[2] / ".gbagent.toml"


def _setup() -> list[str]:
    cmds = tomllib.loads(_TOML.read_text())["setup"]["commands"]
    return [c if isinstance(c, str) else c["run"] for c in cmds]


def _index(cmds: list[str], needle: str) -> int:
    hits = [i for i, c in enumerate(cmds) if needle in c]
    assert hits, f"no [setup] command contains {needle!r}"
    return hits[0]


def test_backend_install_is_constrained_by_a_file_written_from_the_lock():
    cmds = _setup()
    installs = [i for i, c in enumerate(cmds) if "pip install" in c and "backend" in c]
    assert installs, "[setup] has no backend install"
    writes = [i for i, c in enumerate(cmds)
              if "lock_constraints.py write" in c and "backend/uv.lock" in c]
    assert writes, "[setup] never writes constraints from backend/uv.lock"
    for i in installs:
        parts = cmds[i].split()
        assert "-c" in parts, f"install without a constraints file: {cmds[i]}"
        target = parts[parts.index("-c") + 1]
        assert target in cmds[writes[0]].split(), "install reads a file the lock step did not write"
        assert writes[0] < i, "constraints are written after the install"


def test_setup_runs_the_strict_lock_check_after_the_backend_install():
    cmds = _setup()
    install = _index(cmds, "pip install --python backend/.venv/bin/python")
    check = _index(cmds, "lock_constraints.py check")
    assert check > install
    assert "backend/uv.lock" in cmds[check]
    assert "--strict" in cmds[check].split()
    assert cmds[check].startswith("backend/.venv/bin/python"), "check must run in the venv"
