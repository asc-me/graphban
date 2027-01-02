"""GRPH-2958: a `file::symbol` touchpoint from block decomposition, on a real checkout.

check-touchpoints (the child's gate) and the supervisor's review gate must agree: an edit
inside the declared symbol passes both; an unplanned file, or an edit to another symbol of
the same file, is named by both.
"""
from __future__ import annotations

import subprocess
import time
from pathlib import Path

import pytest

from gbfleet import supervisor as sup
from gbfleet import touchpoints as tp
from gbfleet import worktree as wt
from gbfleet.cli import main
from gbfleet.spawn import Child

from test_touchpoint_gate_feedback import _Ledger, _Live, _on_remote

MOD = '''def select(x):
    return x


def other(x):
    return -x
'''
DECLARED = ["mod.py::select"]


def _git(cwd: Path, *args: str) -> str:
    return subprocess.run(["git", *args], cwd=str(cwd), capture_output=True, text=True,
                          check=True).stdout


@pytest.fixture
def block(git_repo: Path, tmp_path: Path):
    """A trunk holding `mod.py`, a remote whose HEAD names it, and a cut worktree."""
    (git_repo / "mod.py").write_text(MOD, encoding="utf-8")
    _git(git_repo, "add", "-A")
    _git(git_repo, "commit", "-qm", "base")
    trunk = _git(git_repo, "rev-parse", "--abbrev-ref", "HEAD").strip()
    bare = tmp_path / "origin.git"
    subprocess.run(["git", "init", "-q", "--bare", str(bare)], check=True)
    _git(git_repo, "remote", "add", "origin", str(bare))
    _git(git_repo, "push", "-q", "origin", trunk)
    _git(git_repo, "fetch", "-q", "origin")
    _git(git_repo, "symbolic-ref", "refs/remotes/origin/HEAD", f"refs/remotes/origin/{trunk}")
    tree = wt.create(git_repo, tmp_path / "kid", wave="w", agent_id="A1")
    child = Child(adapter="fake", worktree=tree.path, branch=tree.branch, base=tree.base,
                  seat_path=tmp_path / "seat.json", process=_Live(),
                  started_at=time.monotonic(), log_dir=tmp_path / "logs",
                  seat_id="seat-1", held_items=["GRPH-1"])
    child.log_dir.mkdir(parents=True, exist_ok=True)
    return child, bare


def _commit(child: Child, *, select: bool = True, other: bool = False,
            extra: bool = False) -> None:
    text = MOD
    if select:
        text = text.replace("    return x\n", "    return x + 1\n")
    if other:
        text = text.replace("    return -x\n", "    return -x - 1\n")
    (child.worktree / "mod.py").write_text(text, encoding="utf-8")
    if extra:
        (child.worktree / "extra.py").write_text("y = 2\n", encoding="utf-8")
    _git(child.worktree, "add", "-A")
    _git(child.worktree, "commit", "-qm", "GRPH-1: the block")


def _check(child: Child, capsys) -> tuple[int, str]:
    rc = main(["check-touchpoints", "--path", str(child.worktree), "--item", "GRPH-1",
               "--declared", *DECLARED])
    return rc, capsys.readouterr().out


def _supervisor(child: Child) -> tuple[sup.Wave, _Ledger]:
    ledger = _Ledger(list(DECLARED), ["GRPH-1"])
    wave = sup.Wave()
    sup._publish_in_review(wave, [child], ledger)
    return wave, ledger


def _held(ledger: _Ledger) -> list[dict]:
    return [o for o in ledger.observations if o.get("kind") == "undeclared_held"]


def test_an_edit_inside_the_declared_symbol_passes_both_gates(block, capsys):
    """Sabotage: make either caller drop `::` declarations (the bounce's mutation) and the
    file is refused there."""
    child, bare = block
    _commit(child)

    rc, out = _check(child, capsys)
    assert rc == 0, out

    wave, ledger = _supervisor(child)
    assert wave.undeclared.get(child.branch) is None
    assert not _held(ledger)
    assert _on_remote(bare, child.branch)


def test_an_unplanned_file_is_named_by_both_gates(block, capsys):
    child, bare = block
    _commit(child, extra=True)

    rc, out = _check(child, capsys)
    assert rc == 1 and "extra.py" in out and "mod.py" not in out.split("Declare")[0]

    wave, ledger = _supervisor(child)
    assert wave.undeclared[child.branch] == ["extra.py"]
    assert not _on_remote(bare, child.branch)


def test_an_edit_to_another_symbol_of_the_file_is_named_by_both_gates(block, capsys):
    """The path alone cannot tell; `diff_symbols` can, and both gates read it."""
    child, bare = block
    _commit(child, other=True)

    rc, out = _check(child, capsys)
    assert rc == 1 and "mod.py::other" in out and "mod.py::select" not in out

    wave, ledger = _supervisor(child)
    assert wave.undeclared[child.branch] == ["mod.py::other"]
    held = _held(ledger)
    assert len(held) == 1 and "mod.py::other" in held[0]["reason"]
    assert not _on_remote(bare, child.branch)


def test_off_symbol_rules():
    syms = ["a.py::f"]
    # A change outside every symbol is the file; another symbol is named; a file declared
    # plainly as well is not judged by symbol; no entry means not read by symbol.
    assert tp.undeclared(["a.py"], syms, ["a.py"]) == ["a.py"]
    assert tp.undeclared(["a.py"], syms, ["a.py::f", "a.py::g"]) == ["a.py::g"]
    assert tp.undeclared(["a.py"], syms + ["a.py"], ["a.py::g"]) == []
    assert tp.undeclared(["a.py"], syms, []) == []
    assert tp.undeclared(["a.py"], syms, None) == []
    assert tp.covers("a.py::f", "a.py::f") and not tp.covers("a.py::f", "a.py::g")
    assert tp.covers("a.py", "a.py::g")
