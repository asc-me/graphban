"""A renumber restates the migration range AGENTS.md carries, and its copies (GRPH-3511).

Sabotage: drop the ``_restate_docs`` call in ``_commit`` and
``test_the_renumbered_head_states_the_new_range`` fails — the pushed head still says 0002.
Sabotage: make ``_only_restated`` return True and
``test_any_other_edit_is_not_a_renumber`` and
``test_a_stale_generated_copy_is_not_a_renumber`` fail.
Sabotage: return True before the ``_only_restated`` call when no doc path changed and
``test_an_extra_line_with_only_the_migration_listed_is_not_a_renumber`` fails.
"""
from __future__ import annotations

import subprocess
import sys
from pathlib import Path

import pytest

from gbfleet import migration_renumber as renumber

from tests.test_migration_renumber import _V, _commit, _git, _init, _mig

_PATHS = [f"{_V}/0002_second.py", "AGENTS.md", ".claude/agents", "backend/scripts/gban_playbooks.json"]
_COPY = ".claude/agents/README.md"
_PACK = "backend/scripts/gban_playbooks.json"
_GEN_SUB = """from pathlib import Path
repo = Path(__file__).resolve().parents[1]
out = repo / ".claude/agents/README.md"
out.parent.mkdir(parents=True, exist_ok=True)
out.write_text("copy\\n" + (repo / "AGENTS.md").read_text(encoding="utf-8"), encoding="utf-8")
"""
_GEN_PLAY = """from pathlib import Path
repo = Path(__file__).resolve().parents[1]
out = repo / "backend/scripts/gban_playbooks.json"
out.parent.mkdir(parents=True, exist_ok=True)
guide = (repo / "AGENTS.md").read_text(encoding="utf-8")
out.write_text(str(len(guide)) + guide, encoding="utf-8")
"""


def _agents(head: str, tail: str = "end") -> str:
    return f"# Guide\n\n  currently 0001\u2013{head}). Never edit an applied one.\n\n{tail}\n"


def _write(repo: Path, rel: str, text: str) -> None:
    path = repo / rel
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")


def _generate(repo: Path) -> None:
    for script in ("scripts/gen_subagents.py", "scripts/gen_playbooks.py"):
        if (repo / script).is_file():
            subprocess.run([sys.executable, "-I", "-B", script], cwd=repo, check=True)


def _build(tmp_path: Path, *, line: bool = True, scripts: bool = True, broken: bool = False):
    """main has 0002_first; the branch, cut from 0001, has its own 0002_second."""
    repo, versions = _init(tmp_path)
    (versions / "0001_root.py").write_text(_mig("0001", None), encoding="utf-8")
    _write(repo, "AGENTS.md", _agents("0001") if line else "# Guide\n")
    if scripts:
        _write(repo, "scripts/gen_subagents.py", _GEN_SUB)
        _write(repo, "scripts/gen_playbooks.py",
               "raise SystemExit('pack source moved')\n" if broken else _GEN_PLAY)
        if not broken:
            _generate(repo)
    _commit(repo, "root")
    _git(repo, "checkout", "-q", "-b", "gb/w-1")
    for branch, name in (("gb/w-1", "second"), ("main", "first")):
        _git(repo, "checkout", "-q", branch)
        (repo / _V / f"0002_{name}.py").write_text(_mig("0002", "0001"), encoding="utf-8")
        if line:
            _write(repo, "AGENTS.md", _agents("0002"))
        if not broken:
            _generate(repo)
        head = _commit(repo, name)
        _git(repo, "push", "-q", "origin", branch)
        if name == "second":
            reviewed = head
    return repo, reviewed


def _run(repo: Path, reviewed: str) -> renumber.Attempt:
    return renumber.renumber_for_merge(repo, "origin/main", reviewed, "gb/w-1")


def _remote(repo: Path) -> str:
    return _git(repo, "ls-remote", "origin", "refs/heads/gb/w-1").split()[0]


def _show(repo: Path, rev: str, path: str) -> str:
    return _git(repo, "show", f"{rev}:{path}")


def test_the_renumbered_head_states_the_new_range(tmp_path):
    repo, reviewed = _build(tmp_path)

    got = _run(repo, reviewed)

    assert got.action == "pushed", got.reason
    assert _remote(repo) == got.sha
    assert "0001\u20130003" in _show(repo, got.sha, "AGENTS.md")
    _git(repo, "checkout", "-q", "--detach", got.sha)
    _generate(repo)
    # Compare committed content after Git's line-ending conversion, as the push does.
    _git(repo, "add", "-A")
    _git(repo, "diff", "--cached", "--exit-code", "HEAD")
    # main states 0002 and the branch 0003: the pushed head must still merge.
    _git(repo, "merge-tree", "--write-tree", "origin/main", got.sha)
    assert renumber.renumber_only(repo, reviewed, got.sha, _PATHS, "origin/main")
    # The item's touchpoints may name only the migration. The same head is still a renumber.
    assert renumber.renumber_only(repo, reviewed, got.sha, _PATHS[:1], "origin/main")


def test_renumber_preserves_a_guide_edit_merged_from_main(tmp_path):
    """Sabotage: regenerate from reviewed alone and the inherited guide edit fails verification."""
    repo, reviewed = _build(tmp_path)
    _write(repo, "AGENTS.md", _agents("0002", "new instruction on main"))
    _generate(repo)
    _commit(repo, "update the guide on main")
    _git(repo, "push", "-q", "origin", "main")

    got = _run(repo, reviewed)

    assert got.action == "pushed", got.reason
    assert _show(repo, got.sha, "AGENTS.md") == _agents("0003", "new instruction on main").strip()
    assert renumber.renumber_only(repo, reviewed, got.sha, _PATHS, "origin/main")
    _git(repo, "checkout", "-q", "--detach", got.sha)
    _write(repo, "AGENTS.md", _agents("0003", "unreviewed instruction"))
    _generate(repo)
    edited = _commit(repo, "change the inherited instruction")
    assert not renumber.renumber_only(repo, reviewed, edited, _PATHS, "origin/main")


@pytest.mark.parametrize("path", ["AGENTS.md", _COPY, _PACK])
def test_any_other_edit_is_not_a_renumber(tmp_path, path):
    repo, reviewed = _build(tmp_path)
    sha = _run(repo, reviewed).sha
    _git(repo, "checkout", "-q", "--detach", sha)
    _write(repo, path, (repo / path).read_text(encoding="utf-8") + "slipped in\n")
    edited = _commit(repo, "edit")

    assert not renumber.renumber_only(repo, reviewed, edited, _PATHS, "origin/main")


@pytest.mark.parametrize("missing", [{"line": False}, {"scripts": False}])
def test_a_repo_without_the_line_or_the_scripts_is_only_renumbered(tmp_path, missing):
    repo, reviewed = _build(tmp_path, **missing)

    got = _run(repo, reviewed)

    assert got.action == "pushed", got.reason
    assert _git(repo, "diff", "--name-only", "--no-renames", reviewed, got.sha).split() == [
        f"{_V}/0002_second.py", f"{_V}/0003_second.py"]


def test_a_failing_script_holds_and_pushes_nothing(tmp_path):
    repo, reviewed = _build(tmp_path, broken=True)

    got = _run(repo, reviewed)

    assert got.action == "held"
    assert "gen_playbooks.py failed: pack source moved" in got.reason
    assert _remote(repo) == reviewed


def test_a_stale_generated_copy_is_not_a_renumber(tmp_path):
    """Restating AGENTS.md and leaving the generated copies at the reviewed bytes is not a renumber.

    Those copies are identical to reviewed, so they are absent from the old-to-new diff even
    when the touchpoints name them. Regenerating still rewrites both.

    Sabotage: in ``_only_restated``, compare only ``listed`` instead of every file the
    restatement writes. This returns True.
    """
    repo, reviewed = _build(tmp_path)
    got = _run(repo, reviewed)
    assert got.action == "pushed", got.reason
    _git(repo, "checkout", "-q", "--detach", got.sha)
    _git(repo, "checkout", reviewed, "--", _COPY, _PACK)
    stale = _commit(repo, "stale copies")

    assert not renumber.renumber_only(repo, reviewed, stale, _PATHS, "origin/main")
    _git(repo, "checkout", "-q", "--detach", stale)
    _generate(repo)
    dirty = _git(repo, "status", "--porcelain")
    assert _COPY in dirty and _PACK in dirty


def test_an_extra_line_with_only_the_migration_listed_is_not_a_renumber(tmp_path):
    """An extra AGENTS.md line is not a renumber when the touchpoints name only the migration.

    Sabotage: skip ``_only_restated`` when ``listed`` is empty. This returns True.
    """
    repo, reviewed = _build(tmp_path)
    got = _run(repo, reviewed)
    assert got.action == "pushed", got.reason
    _git(repo, "checkout", "-q", "--detach", got.sha)
    _write(repo, "AGENTS.md", (repo / "AGENTS.md").read_text(encoding="utf-8") + "slipped in\n")
    edited = _commit(repo, "edit")

    assert not renumber.renumber_only(repo, reviewed, edited, _PATHS[:1], "origin/main")
