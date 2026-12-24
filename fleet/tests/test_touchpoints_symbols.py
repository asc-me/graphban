"""GRPH-2813: a change inside a private function names that function, and two MCP tools
changed on two branches do not share a touch-area.

Sabotage: restore the public-only rule in `_symbol_ranges` and the first test fails.
"""
from __future__ import annotations

import re
import subprocess
from pathlib import Path

from gbfleet.touchpoints import collide, diff_symbols
from gbfleet.worktree import Worktree

MCP = "backend/app/mcp_server.py"


def _git(root: Path, *args: str) -> str:
    return subprocess.run(
        ["git", *args], cwd=root, check=True, capture_output=True, text=True,
    ).stdout.strip()


def _commit(repo: Path, rel: str, text: str) -> str:
    path = repo / rel
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    _git(repo, "add", rel)
    _git(repo, "commit", "-qm", f"write {rel}")
    return _git(repo, "rev-parse", "HEAD")


def _branch(repo: Path, base: str, name: str, rel: str, text: str) -> Worktree:
    _git(repo, "checkout", "-q", "-b", name, base)
    _commit(repo, rel, text)
    return Worktree(path=repo, branch=name, repo=repo, base=base)


def test_a_change_only_in_a_private_function_records_that_function(git_repo: Path):
    before = "LIMIT = 3\n\n\ndef _touching(a):\n    return a\n\n\ndef related(a):\n    return a\n"
    base = _commit(git_repo, "file.py", before)
    tree = _branch(git_repo, base, "gb/private", "file.py",
                   before.replace("def _touching(a):\n    return a", "def _touching(a):\n    return [a]"))
    assert diff_symbols(tree) == ["file.py::_touching"]


def test_a_change_only_in_a_private_class_records_that_class(git_repo: Path):
    before = "class _Box:\n    def size(self):\n        return 1\n\n\ndef foo():\n    return 2\n"
    base = _commit(git_repo, "file.py", before)
    tree = _branch(git_repo, base, "gb/private", "file.py", before.replace("return 1", "return 3"))
    assert diff_symbols(tree) == ["file.py::_Box"]


def test_a_private_function_and_a_line_outside_record_the_file(git_repo: Path):
    before = "LIMIT = 3\n\n\ndef _touching(a):\n    return a\n"
    base = _commit(git_repo, "file.py", before)
    tree = _branch(git_repo, base, "gb/both", "file.py",
                   before.replace("LIMIT = 3", "LIMIT = 4").replace("return a", "return [a]"))
    assert diff_symbols(tree) == ["file.py"]


def _edit_tool(source: str, tool: str) -> str:
    """`source` with one line added at the top of that tool's handler body."""
    out, n = re.subn(rf"^(def tool_{tool}\(.*\n)", r"\1    _edited = True\n", source, flags=re.M)
    assert n == 1, f"{tool} has no handler of its own"
    return out


def test_two_tools_changed_on_two_branches_do_not_share_an_area(git_repo: Path):
    """Read off the real `mcp_server.py`, so folding two tools back into one function fails."""
    source = (Path(__file__).resolve().parents[2] / MCP).read_text(encoding="utf-8")
    base = _commit(git_repo, MCP, source)
    grill = diff_symbols(_branch(git_repo, base, "gb/grill", MCP, _edit_tool(source, "answer_grill")))
    link = diff_symbols(
        _branch(git_repo, base, "gb/link", MCP, _edit_tool(source, "request_prd_link")))
    assert grill == [f"{MCP}::tool_answer_grill"]
    assert link == [f"{MCP}::tool_request_prd_link"]
    assert collide(grill, link) == []
    # The whole file still holds every symbol in it, as the server's `symbol-file` rule says.
    assert collide(grill, [MCP]) == grill
    assert collide([MCP], grill) == [MCP]
