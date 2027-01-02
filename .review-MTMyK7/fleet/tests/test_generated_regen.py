"""GRPH-2610: a generated file on a merged or rebased branch is regenerated.

The command is the project's. An empty one leaves the conflict for a hand-resolve, which
is what `test_resume_merges_main.py` already holds for AGENTS.md. A conflict in any other
file is not rewritten (GRPH-1389).

Sabotage: in `resume_bounced`, drop the generated-only branch so every conflict returns
`behind_conflicts`. `test_resume_regenerates_a_generated_file` goes red. In
`_classify_behind`, skip the generator check so a generated conflict is a send-back;
`test_a_generated_conflict_is_merged_by_the_generator` goes red.
"""
from __future__ import annotations

import shlex
import subprocess
import sys
from pathlib import Path

import pytest

from gbfleet import supervisor as sup
from gbfleet import worktree as wt
from gbfleet.supervisor import Wave, _merge_behind, _note_staleness, _send_back_conflicted
from gbfleet.worktree import Worktree

_CFG = ["-c", "user.email=a@b.c", "-c", "user.name=t"]
GEN = "docs/gen.md"


def _git(repo: Path, *args: str) -> str:
    done = subprocess.run(["git", *args], cwd=repo, capture_output=True, text=True)
    assert done.returncode == 0, done.stderr
    return done.stdout.strip()


def _commit(repo: Path, name: str, text: str, msg: str) -> None:
    path = repo / name
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text)
    _git(repo, "add", "-A")
    _git(repo, *_CFG, "commit", "-qm", msg)


def _repo(tmp_path: Path) -> Path:
    repo = tmp_path / "r"
    repo.mkdir()
    _git(repo, "init", "-q", "-b", "main")
    _git(repo, "config", "user.email", "test@example.invalid")
    _git(repo, "config", "user.name", "Test")
    _commit(repo, GEN, "base\n", "base")
    _commit(repo, "keep.py", "keep\n", "keep")
    _git(repo, "checkout", "-q", "-b", "gb/w-1")
    _commit(repo, GEN, "branch\n", "branch gen")
    _commit(repo, "work.py", "work\n", "work")
    _git(repo, "checkout", "-q", "main")
    _commit(repo, GEN, "main\n", "main gen")
    return repo


def _generator(tmp_path: Path, rel: str, text: str, *, fail: bool = False) -> str:
    script = tmp_path / "gen.py"
    if fail:
        script.write_text("import sys\nsys.stderr.write('generator exploded\\n')\nsys.exit(1)\n")
    else:
        script.write_text(
            "from pathlib import Path\n"
            f"Path({rel!r}).parent.mkdir(parents=True, exist_ok=True)\n"
            f"Path({rel!r}).write_text({text!r})\n"
        )
    return f"{shlex.quote(sys.executable)} {shlex.quote(str(script))}"


def _conflict(repo: Path, name: str) -> Path:
    """Edit `name` on the branch too, so the next merge conflicts on it as well as the generated file."""
    _git(repo, "checkout", "-q", "gb/w-1")
    _commit(repo, name, "branch-side\n", f"branch {name}")
    _git(repo, "checkout", "-q", "main")
    _commit(repo, name, "main-side\n", f"main {name}")
    return repo


def test_resume_regenerates_a_generated_file(tmp_path):
    repo = _repo(tmp_path)
    gen = _generator(tmp_path, GEN, "generated\n")
    tree = wt.resume_bounced(repo, tmp_path / "wt", "gb/w-1", base="main",
                             generator=gen, generated=(GEN,))
    text = (tree.path / GEN).read_text()
    assert text == "generated\n"
    assert "<<<<<<" not in text and "branch\n" not in text and "main\n" not in text
    assert (tree.path / "work.py").read_text() == "work\n"
    assert tree.behind_conflicts == []
    assert _git(tree.path, "status", "--porcelain") == ""


def test_resume_does_not_rewrite_a_real_conflict(tmp_path):
    repo = _conflict(_repo(tmp_path), "keep.py")
    gen = _generator(tmp_path, GEN, "generated\n")
    tree = wt.resume_bounced(repo, tmp_path / "wt", "gb/w-1", base="main",
                             generator=gen, generated=(GEN,))
    assert "keep.py" in (tree.behind_conflicts or [])
    assert (tree.path / GEN).read_text() == "branch\n"
    assert _git(tree.path, "status", "--porcelain") == ""


def test_a_failed_generator_aborts_the_resume(tmp_path):
    repo = _repo(tmp_path)
    old = _git(repo, "rev-parse", "gb/w-1")
    gen = _generator(tmp_path, GEN, "generated\n", fail=True)
    with pytest.raises(wt.ResumeFailed, match="regeneration failed: generator exploded"):
        wt.resume_bounced(repo, tmp_path / "wt", "gb/w-1", base="main",
                          generator=gen, generated=(GEN,))
    assert _git(repo, "rev-parse", "gb/w-1") == old
    work = tmp_path / "wt"
    assert "<<<<<<" not in (work / GEN).read_text()
    assert _git(work, "status", "--porcelain") == ""


def test_rebase_regenerates_a_generated_file(tmp_path):
    repo = _repo(tmp_path)
    gen = _generator(tmp_path, GEN, "generated\n")
    sha, why = wt.rebase_regenerating(repo, "gb/w-1", "main", generator=gen, generated=(GEN,))
    assert why == "" and sha
    assert _git(repo, "merge-base", "--is-ancestor", "main", "gb/w-1") == ""
    assert _git(repo, "show", f"{sha}:{GEN}") == "generated"
    assert _git(repo, "show", f"{sha}:work.py") == "work"
    assert "<<<<<<" not in _git(repo, "show", f"{sha}:{GEN}")


def _autoupdate_rerere(monkeypatch) -> None:
    """An operator's git config with `rerere.enabled` and `rerere.autoupdate` on."""
    monkeypatch.setenv("GIT_CONFIG_COUNT", "2")
    for n, key in enumerate(("rerere.enabled", "rerere.autoupdate")):
        monkeypatch.setenv(f"GIT_CONFIG_KEY_{n}", key)
        monkeypatch.setenv(f"GIT_CONFIG_VALUE_{n}", "true")


def _record_resolution(repo: Path, *start: str) -> None:
    """Resolve the generated file's conflict once by hand, so rerere remembers it, and put
    the repository back. `start` is the git command that conflicts."""
    _git(repo, "checkout", "-q", "--detach", "gb/w-1")
    assert subprocess.run(["git", *_CFG, *start], cwd=repo, capture_output=True).returncode != 0
    (repo / GEN).write_text("recorded\n")
    _git(repo, "add", GEN)
    _git(repo, *_CFG, "-c", "core.editor=true", start[0], "--continue")
    _git(repo, "checkout", "-q", "main")
    # The premise: git now stages that resolution, stops, and leaves nothing unmerged.
    _git(repo, "checkout", "-q", "--detach", "gb/w-1")
    assert subprocess.run(["git", *_CFG, *start], cwd=repo, capture_output=True).returncode != 0
    assert _git(repo, "diff", "--name-only", "--diff-filter=U") == ""
    _git(repo, start[0], "--abort")
    _git(repo, "checkout", "-q", "main")


def test_a_recorded_resolution_does_not_stop_the_rebase_from_regenerating(tmp_path, monkeypatch):
    """GRPH-3222. Sabotage: drop `NO_RERERE` from `rebase_regenerating`'s `run` and the rebase
    is abandoned with "rebase conflicts in files git did not name"."""
    _autoupdate_rerere(monkeypatch)
    repo = _repo(tmp_path)
    _record_resolution(repo, "rebase", "main")
    config = (repo / ".git" / "config").read_bytes()
    gen = _generator(tmp_path, GEN, "generated\n")

    sha, why = wt.rebase_regenerating(repo, "gb/w-1", "main", generator=gen, generated=(GEN,))

    assert why == "" and sha
    assert _git(repo, "show", f"{sha}:{GEN}") == "generated"
    assert _git(repo, "show", f"{sha}:work.py") == "work"
    assert (repo / ".git" / "config").read_bytes() == config


def test_a_recorded_resolution_does_not_fail_a_resume_that_cannot_ask_merge_tree(
        tmp_path, monkeypatch):
    """GRPH-3222, the resume's merge. Where `merge-tree` cannot be asked (git older than
    2.38) the merge itself finds the conflict, and the child must still be told the file.
    Sabotage: drop `NO_RERERE` from that merge and `resume_bounced` raises `ResumeFailed`."""
    _autoupdate_rerere(monkeypatch)
    repo = _repo(tmp_path)
    _record_resolution(repo, "merge", "main")
    monkeypatch.setattr(wt, "conflicted_paths", lambda *a, **kw: None)

    tree = wt.resume_bounced(repo, tmp_path / "wt", "gb/w-1", base="main")

    assert tree.behind_conflicts == [GEN]
    assert _git(tree.path, "status", "--porcelain") == ""


def test_a_failed_rebase_leaves_the_old_tip(tmp_path):
    repo = _repo(tmp_path)
    old = _git(repo, "rev-parse", "gb/w-1")
    gen = _generator(tmp_path, GEN, "generated\n", fail=True)
    sha, why = wt.rebase_regenerating(repo, "gb/w-1", "main", generator=gen, generated=(GEN,))
    assert sha == "" and why.startswith("regeneration failed")
    assert "generator exploded" in why
    assert _git(repo, "rev-parse", "gb/w-1") == old


def test_rebase_does_not_rewrite_a_real_conflict(tmp_path):
    repo = _conflict(_repo(tmp_path), "keep.py")
    old = _git(repo, "rev-parse", "gb/w-1")
    gen = _generator(tmp_path, GEN, "generated\n")
    sha, why = wt.rebase_regenerating(repo, "gb/w-1", "main", generator=gen, generated=(GEN,))
    assert sha == "" and "keep.py" in why
    assert _git(repo, "rev-parse", "gb/w-1") == old


def test_an_empty_generator_does_not_rebase(tmp_path):
    repo = _repo(tmp_path)
    old = _git(repo, "rev-parse", "gb/w-1")
    sha, why = wt.rebase_regenerating(repo, "gb/w-1", "main", generator="", generated=(GEN,))
    assert sha == "" and "no generator" in why
    assert _git(repo, "rev-parse", "gb/w-1") == old


class _Client:
    def __init__(self, toggles=None, *, fail=False):
        self.toggles = toggles or []
        self.fail = fail
        self.allowed = frozenset({"get_rule_toggles", "get_item_details"})
        self.posts: list[dict] = []

    def call(self, tool, **_kw):
        if self.fail:
            raise RuntimeError("down")
        if tool == "get_rule_toggles":
            return {"toggles": self.toggles}
        return {}

    def post_observation(self, **payload):
        self.posts.append(payload)
        return {"ok": True}


def _shared(generator, paths=("docs/gen.md",)):
    return [
        {"rule_id": sup.SHARED_FILES_RULE, "state": "active", "on": {"value": True},
         "params": {"value": {"generator": generator, "paths": ["docs/**"]}}},
        {"rule_id": sup.GENERATED_RULE, "state": "active", "on": {"value": True},
         "params": {"value": {"paths": list(paths)}}},
    ]


def test_regen_config_reads_the_generator_and_an_empty_generated_list():
    client = _Client(_shared("python gen.py", paths=()))
    assert sup._regen_config(client) == ("python gen.py", ())


def test_regen_config_falls_back_when_the_generated_rule_is_absent():
    client = _Client([{"rule_id": sup.SHARED_FILES_RULE, "on": {"value": True},
                       "params": {"value": {"generator": "python gen.py"}}}])
    gen, paths = sup._regen_config(client)
    assert gen == "python gen.py" and "AGENTS.md" in paths


def test_a_failed_read_rewrites_nothing():
    assert sup._regen_config(_Client(fail=True)) == ("", ())
    assert sup._regen_config(None) == ("", ())


def test_observing_or_off_does_not_arm_a_generator():
    observing = _Client([{
        "rule_id": sup.SHARED_FILES_RULE, "state": "observing", "on": {"value": True},
        "params": {"value": {"generator": "python gen.py"}},
    }])
    off = _Client([{
        "rule_id": sup.SHARED_FILES_RULE, "state": "active", "on": {"value": False},
        "params": {"value": {"generator": "python gen.py"}},
    }])
    assert sup._regen_config(observing) == ("", ())
    assert sup._regen_config(off) == ("", ())


def _remote(tmp_path: Path):
    origin = tmp_path / "origin.git"
    subprocess.run(["git", "init", "-q", "--bare", "-b", "main", str(origin)], check=True)
    repo = tmp_path / "clone"
    subprocess.run(["git", "clone", "-q", str(origin), str(repo)], check=True)
    _git(repo, "config", "user.email", "test@example.invalid")
    _git(repo, "config", "user.name", "Test")
    _commit(repo, GEN, "base\n", "base")
    _git(repo, "push", "-q", "origin", "main")
    _git(repo, "remote", "set-head", "origin", "main")
    base = _git(repo, "rev-parse", "HEAD")
    _git(repo, "checkout", "-q", "-b", "gb/w-1")
    _commit(repo, GEN, "branch\n", "GRPH-1: branch gen")
    _commit(repo, "work.py", "work\n", "GRPH-1: work")
    _git(repo, "push", "-q", "origin", "gb/w-1")
    other = tmp_path / "other"
    subprocess.run(["git", "clone", "-q", str(origin), str(other)], check=True)
    _commit(other, GEN, "main\n", "main gen")
    _git(other, "push", "-q", "origin", "main")
    return repo, base


def test_a_generated_conflict_is_merged_by_the_generator(tmp_path):
    """The caller. `_note_staleness` reads the generator and routes the conflict onto the
    merge; `_merge_behind` passes it through. Skipping either leaves `branch` in the file."""
    repo, base = _remote(tmp_path)
    gen = _generator(tmp_path, GEN, "generated\n")
    client = _Client(_shared(gen))
    wave = Wave()
    _note_staleness(wave, Worktree(path=repo, branch="gb/w-1", repo=repo, base=base), client)
    assert "gb/w-1" in wave.behind_merge
    assert "gb/w-1" not in wave.behind_conflict
    _merge_behind(wave, repo, "gb/w-1", "origin/main", ["GRPH-1"], client=client)
    assert (repo / GEN).read_text() == "generated\n"
    assert "<<<<<<" not in (repo / GEN).read_text()
    assert (repo / "work.py").read_text() == "work\n"
    assert "gb/w-1" in wave.behind_clean
    assert "gb/w-1" not in wave.behind_block


def test_a_failed_regeneration_is_the_send_back_reason(tmp_path):
    repo, base = _remote(tmp_path)
    old = _git(repo, "rev-parse", "gb/w-1")
    gen = _generator(tmp_path, GEN, "generated\n", fail=True)
    client = _Client(_shared(gen))
    wave = Wave()
    _note_staleness(wave, Worktree(path=repo, branch="gb/w-1", repo=repo, base=base), client)
    _merge_behind(wave, repo, "gb/w-1", "origin/main", ["GRPH-1"], client=client)
    assert "regeneration failed" in wave.behind_block["gb/w-1"]
    assert "generator exploded" in wave.behind_block["gb/w-1"]
    assert _git(repo, "rev-parse", "gb/w-1") == old
    assert (repo / GEN).read_text() == "branch\n"
    _send_back_conflicted(wave, client, ["GRPH-1"], "gb/w-1")
    assert "regeneration failed" in client.posts[0]["reason"]
    assert "keeping both sides" not in client.posts[0]["reason"]
