"""GRPH-2609: the diff's changed lines, named as the symbols that contain them.

A failed read is None. An empty list means the diff was read and no Python symbol
changed. Recording the whole file for a line outside every top-level symbol is the
unknown-must-not-read-as-absent half: a mapping that skipped that line would free
the file.
"""
from __future__ import annotations

import subprocess
from pathlib import Path
from unittest.mock import MagicMock

import pytest

from gbfleet import ts_symbols
from gbfleet.supervisor import Wave, _record_build_outcome, _record_changed_symbols
from gbfleet.touchpoints import diff_symbols
from gbfleet.worktree import Disposition, Reaped, Worktree


def _git(root: Path, *args: str) -> str:
    return subprocess.run(
        ["git", *args], cwd=root, check=True, capture_output=True, text=True,
    ).stdout.strip()


def _branch_with(repo: Path, rel: str, before: str, after: str) -> Worktree:
    path = repo / rel
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(before, encoding="utf-8")
    _git(repo, "add", rel)
    _git(repo, "commit", "-qm", f"add {rel}")
    base = _git(repo, "rev-parse", "HEAD")
    _git(repo, "checkout", "-q", "-b", "gb/item")
    path.write_text(after, encoding="utf-8")
    _git(repo, "add", rel)
    _git(repo, "commit", "-qm", f"edit {rel}")
    return Worktree(path=repo, branch="gb/item", repo=repo, base=base)


_FOO_BAR = "def foo():\n    return 1\n\ndef bar():\n    return 2\n"


def test_a_changed_function_is_named_and_its_neighbour_is_not(git_repo: Path):
    tree = _branch_with(git_repo, "pkg/a.py", _FOO_BAR, _FOO_BAR.replace("return 1", "return 9"))
    assert diff_symbols(tree) == ["pkg/a.py::foo"]


def test_a_method_change_belongs_to_its_class(git_repo: Path):
    before = "class Box:\n    def size(self):\n        return 1\n\ndef foo():\n    return 2\n"
    tree = _branch_with(git_repo, "pkg/a.py", before, before.replace("return 1", "return 3"))
    assert diff_symbols(tree) == ["pkg/a.py::Box"]


def test_a_change_outside_every_symbol_records_the_file(git_repo: Path):
    before = "X = 1\n\n" + _FOO_BAR
    tree = _branch_with(git_repo, "pkg/a.py", before, before.replace("X = 1", "X = 2"))
    assert diff_symbols(tree) == ["pkg/a.py"]


def test_a_private_function_change_names_the_function(git_repo: Path):
    before = "def _hidden():\n    return 1\n\n" + _FOO_BAR
    tree = _branch_with(
        git_repo, "pkg/a.py", before, before.replace("def _hidden():\n    return 1",
                                                      "def _hidden():\n    return 9"))
    assert diff_symbols(tree) == ["pkg/a.py::_hidden"]


def test_a_file_that_does_not_parse_records_the_file(git_repo: Path):
    tree = _branch_with(git_repo, "pkg/a.py", _FOO_BAR, "def foo(:\n    return 1\n")
    assert diff_symbols(tree) == ["pkg/a.py"]


def test_a_deleted_python_file_records_the_file(git_repo: Path):
    path = git_repo / "pkg" / "a.py"
    path.parent.mkdir(parents=True)
    path.write_text(_FOO_BAR, encoding="utf-8")
    _git(git_repo, "add", "pkg/a.py")
    _git(git_repo, "commit", "-qm", "add")
    base = _git(git_repo, "rev-parse", "HEAD")
    _git(git_repo, "checkout", "-q", "-b", "gb/item")
    _git(git_repo, "rm", "-q", "pkg/a.py")
    _git(git_repo, "commit", "-qm", "remove")
    tree = Worktree(path=git_repo, branch="gb/item", repo=git_repo, base=base)
    assert diff_symbols(tree) == ["pkg/a.py"]


def test_an_import_removed_beside_a_function_edit_records_the_file(git_repo: Path):
    """Git reports the removed first line at new-side line 0. It was dropped, and the file
    read as `foo` alone."""
    before = "import os\n" + _FOO_BAR
    after = _FOO_BAR.replace("return 1", "return 9")
    assert diff_symbols(_branch_with(git_repo, "pkg/a.py", before, after)) == ["pkg/a.py"]


_TSX = """import { b } from "./b"

export function Foo() {
  return <p>Don't {b}</p>
}

function Bar() {
  return 2
}

export const useBaz = () => {
  return 3
}
"""


@pytest.mark.parametrize(("old", "new", "want"), [
    ("Don't", "Do", ["web/a.tsx::Foo"]),
    ("return 2", "return 9", ["web/a.tsx::Bar"]),
    ("return 3", "return 9", ["web/a.tsx::useBaz"]),
    ('"./b"', '"./c"', ["web/a.tsx"]),
    ('import { b } from "./b"\n', "", ["web/a.tsx"]),
    ("  return 3\n}", "  return 3", ["web/a.tsx"]),  # no longer parses
])
def test_a_tsx_change_is_named_by_its_declaration(git_repo: Path, old, new, want):
    """GRPH-2923. An import line is outside every declaration, so it is the whole file."""
    tree = _branch_with(git_repo, "web/a.tsx", _TSX, _TSX.replace(old, new))
    assert diff_symbols(tree) == want


def test_gban_ships_the_same_scanner():
    """The code map places names with gban's copy; this measures changes with the fleet's."""
    ours = Path(ts_symbols.__file__).read_text(encoding="utf-8")
    gban = Path(__file__).resolve().parents[2] / "cli/src/gban/ts_symbols.py"
    assert gban.read_text(encoding="utf-8") == ours


def test_a_readme_only_diff_names_no_symbol(git_repo: Path):
    base = _git(git_repo, "rev-parse", "HEAD")
    _git(git_repo, "checkout", "-q", "-b", "gb/item")
    (git_repo / "README.md").write_text("y\n", encoding="utf-8")
    _git(git_repo, "add", "README.md")
    _git(git_repo, "commit", "-qm", "readme")
    tree = Worktree(path=git_repo, branch="gb/item", repo=git_repo, base=base)
    assert diff_symbols(tree) == []


def test_a_missing_base_or_branch_is_not_an_empty_diff(git_repo: Path):
    base = _git(git_repo, "rev-parse", "HEAD")
    assert diff_symbols(Worktree(path=git_repo, branch="main", repo=git_repo, base="")) is None
    assert diff_symbols(
        Worktree(path=git_repo, branch="no-such-branch", repo=git_repo, base=base)) is None


def test_the_reap_posts_changed_symbols_after_the_build_outcome(git_repo: Path):
    """The first observation stays the build outcome. An empty symbol list is not a post,
    and a diff that cannot be read is a wave failure rather than a freed file."""
    tree = _branch_with(git_repo, "pkg/a.py", _FOO_BAR, _FOO_BAR.replace("return 1", "return 9"))
    client = MagicMock()
    client.post_observation = MagicMock(return_value={"recorded": True})
    wave = Wave()
    _record_build_outcome(
        wave, client, tree, ["GRPH-2609"],
        Reaped(disposition=Disposition.CLEAN, branch=tree.branch))
    kinds = [c.kwargs["kind"] for c in client.post_observation.call_args_list]
    assert kinds[0] == "build_outcome"
    assert kinds[1] == "changed_symbols"
    posted = client.post_observation.call_args_list[1].kwargs
    assert posted["item_id"] == "GRPH-2609"
    assert posted["branch"] == "gb/item"
    assert posted["reason"] == "pkg/a.py::foo"
    assert wave.failures == []

    quiet = MagicMock()
    quiet.post_observation = MagicMock(return_value={"recorded": True})
    readme = Worktree(path=git_repo, branch="main", repo=git_repo, base=_git(git_repo, "rev-parse", "main"))
    # `main` is the cut of this repo's first commit only when the branch above was cut
    # from a later commit. Measure the symbol hook itself: a readme-only tree returns [].
    empty = Wave()
    _record_changed_symbols(empty, quiet, readme, "GRPH-2609", "main")
    # main's diff against itself is empty, so nothing is posted and nothing failed.
    assert quiet.post_observation.call_args_list == []
    assert empty.failures == []

    blind = Wave()
    missed = Worktree(path=git_repo, branch="no-such-branch", repo=git_repo,
                      base=_git(git_repo, "rev-parse", "HEAD"))
    _record_changed_symbols(blind, quiet, missed, "GRPH-2609", "no-such-branch")
    assert any("changed symbols not read" in f for f in blind.failures)
    assert quiet.post_observation.call_args_list == []
