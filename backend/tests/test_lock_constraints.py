"""Drain worktree setup installs the backend under uv.lock (GRPH-3624).

`[setup]` in .gbagent.toml builds every fleet worktree's venv. A bare install floated to
SQLAlchemy 2.1.10 while the lock and CI have 2.0.51, so builders tested on other versions.
"""
from __future__ import annotations

import os
import tomllib
from pathlib import Path
from typing import NamedTuple

_TOML = Path(__file__).resolve().parents[2] / ".gbagent.toml"
_LOCK = "backend/uv.lock"
_CONSTRAINTS = "backend/.venv/lock-constraints.txt"
_PY = "backend/.venv/bin/python"


class _Command(NamedTuple):
    run: str
    cwd: str  # relative to the repo root; "" runs at the root


def _commands_of(raw: list) -> list[_Command]:
    """Each `[setup]` entry and the directory it runs in.

    A string runs at the repo root. A `{run, cwd}` table runs in `cwd`
    (graphban-fleet reads that form, GRPH-2974). The directory is part of what
    the command does: `uv pip install -e .[dev]` with `cwd = "backend"` installs
    this backend, and the command string never contains `backend`.
    """
    commands: list[_Command] = []
    for entry in raw:
        if isinstance(entry, str):
            commands.append(_Command(entry, ""))
            continue
        cwd = entry.get("cwd") or ""
        commands.append(_Command(str(entry.get("run") or ""), cwd if isinstance(cwd, str) else ""))
    return commands


def _setup() -> list[_Command]:
    return _commands_of(tomllib.loads(_TOML.read_text())["setup"]["commands"])


def _rel(cwd: str, token: str) -> str:
    """`token` as a repo-relative path, the way `[setup]` resolves it from `cwd`."""
    if token.startswith("/"):
        return token
    base = Path(cwd) if cwd else Path()
    return os.path.normpath(base / token).replace("\\", "/")


def _under_backend(cwd: str) -> bool:
    norm = os.path.normpath(cwd) if cwd else ""
    return norm == "backend" or norm.startswith("backend/")


def _is_backend_install(cmd: _Command) -> bool:
    if "pip install" not in cmd.run:
        return False
    return _under_backend(cmd.cwd) or "backend" in cmd.run


def _flag(cmd: _Command, name: str) -> str | None:
    parts = cmd.run.split()
    if name not in parts:
        return None
    index = parts.index(name)
    if index + 1 >= len(parts):
        return None
    return parts[index + 1]


def _constraints_written(cmd: _Command) -> str | None:
    """Repo-relative constraints path when this command writes them from the backend lock."""
    parts = cmd.run.split()
    if "lock_constraints.py" not in cmd.run or "write" not in parts:
        return None
    index = parts.index("write")
    if index + 2 >= len(parts) or _rel(cmd.cwd, parts[index + 1]) != _LOCK:
        return None
    return _rel(cmd.cwd, parts[index + 2])


def _is_strict_check(cmd: _Command) -> bool:
    parts = cmd.run.split()
    if "lock_constraints.py" not in cmd.run or "check" not in parts or "--strict" not in parts:
        return False
    index = parts.index("check")
    if index + 1 >= len(parts) or _rel(cmd.cwd, parts[index + 1]) != _LOCK:
        return False
    return _rel(cmd.cwd, parts[0]) == _PY


def _written_constraints(cmds: list[_Command]) -> tuple[int, str] | None:
    for index, cmd in enumerate(cmds):
        written = _constraints_written(cmd)
        if written:
            return index, written
    return None


def _install_problem(cmd: _Command, written: str) -> str | None:
    target = _flag(cmd, "-c")
    where = cmd.cwd or "."
    if target is None:
        return f"install without a constraints file: {cmd.run} (cwd {where})"
    if _rel(cmd.cwd, target) != written:
        return f"install reads {target!r} from {where}, which the lock step did not write"
    return None


def _constraint_problem(cmds: list[_Command]) -> str | None:
    """Why a backend install is not held to a file written from the lock, or None."""
    installs = [i for i, cmd in enumerate(cmds) if _is_backend_install(cmd)]
    if not installs:
        return "[setup] has no backend install"
    found = _written_constraints(cmds)
    if found is None:
        return "[setup] never writes constraints from backend/uv.lock"
    wrote_at, written = found
    for index in installs:
        if wrote_at >= index:
            return "constraints are written after the install"
        problem = _install_problem(cmds[index], written)
        if problem:
            return problem
    return None


def _order_problem(cmds: list[_Command]) -> str | None:
    """Why the strict check does not follow the final backend install, or None.

    The first install staying in front of the check is not enough: a later install
    then runs unconstrained, and the check has already attested whatever was there.
    """
    installs = [i for i, cmd in enumerate(cmds) if _is_backend_install(cmd)]
    if not installs:
        return "[setup] has no backend install"
    checks = [i for i, cmd in enumerate(cmds) if _is_strict_check(cmd)]
    if not checks:
        return "no strict lock check after the backend install"
    if checks[0] <= installs[-1]:
        return "the strict check does not follow the final backend install"
    found = _written_constraints(cmds)
    if found is None:
        return "the strict check follows an install with no constraints written from the lock"
    problem = _install_problem(cmds[installs[-1]], found[1])
    if problem:
        return f"the strict check follows a final install that is not held to the lock: {problem}"
    return None


def test_backend_install_is_constrained_by_a_file_written_from_the_lock():
    assert _constraint_problem(_setup()) is None


def test_setup_runs_the_strict_lock_check_after_the_backend_install():
    assert _order_problem(_setup()) is None


def _with_bare_backend_install(raw: list) -> list[_Command]:
    """The bounce's entry, loaded the same way as `.gbagent.toml`."""
    check = next(i for i, entry in enumerate(raw)
                 if isinstance(entry, str) and "lock_constraints.py check" in entry)
    bare = {"run": "uv pip install --python .venv/bin/python -e .[dev]", "cwd": "backend"}
    return _commands_of([*raw[:check], bare, *raw[check:]])


def test_a_backend_directory_install_without_constraints_fails_both_guards():
    """`{run, cwd = "backend"}` is a supported setup entry. Its command need not say `backend`.

    Inserting `uv pip install --python .venv/bin/python -e .[dev]` there, immediately
    before the strict check, installs this tree with no constraints file. Both guards
    have to refuse it: the install is not held to the lock, and the check follows that
    install rather than one that is.
    """
    mutated = _with_bare_backend_install(tomllib.loads(_TOML.read_text())["setup"]["commands"])
    bare = next(cmd for cmd in mutated if cmd.run.endswith("-e .[dev]"))
    assert bare.cwd == "backend", "the loader dropped cwd, so the install is no longer in backend"
    constraint = _constraint_problem(mutated)
    order = _order_problem(mutated)
    assert constraint, "the cwd install was not seen as a backend install"
    assert order, "the strict check still counts as following a held install"
    assert "constraints" in constraint
    assert "final" in order


def test_the_strict_check_has_to_follow_the_last_backend_install():
    """A constrained install after the check is still too late: the check already passed."""
    later = _Command(
        "uv pip install --python .venv/bin/python -e .[dev] -c .venv/lock-constraints.txt",
        "backend",
    )
    assert _rel("backend", ".venv/lock-constraints.txt") == _CONSTRAINTS
    problem = _order_problem([*_setup(), later])
    assert problem and "final" in problem
    assert _constraint_problem([*_setup(), later]) is None
