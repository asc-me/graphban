"""GRPH-2916: a drain says which commit its gbfleet is, and when its trunk has newer source."""
from __future__ import annotations

import io
import os
import shutil
import subprocess
import sys
import zipfile
from pathlib import Path
from types import SimpleNamespace

import pytest

from gbfleet import doctor as doctor_mod
from gbfleet import source_commit as sc
from gbfleet import until
from gbfleet.source_commit import Source, TrunkWatch
from gbfleet.supervisor import Limits
from tests.test_until import KEY, _capture_emit, _clients, _factory, _repo_with_remote

FLEET = Path(__file__).resolve().parents[1]
ENV = {**os.environ, "GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@example.com",
       "GIT_COMMITTER_NAME": "t", "GIT_COMMITTER_EMAIL": "t@example.com"}


def _git(repo: Path, *args: str) -> str:
    return subprocess.run(["git", *args], cwd=repo, check=True, capture_output=True,
                          text=True, env=ENV).stdout.strip()


def _commit(repo: Path, path: str, text: str) -> str:
    target = repo / path
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(text, encoding="utf-8")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-qm", f"change {path}")
    return _git(repo, "rev-parse", "HEAD")


@pytest.fixture
def product(tmp_path: Path) -> SimpleNamespace:
    """A repository carrying gbfleet's source, cloned: `old` is what the drain runs."""
    origin = tmp_path / "origin"
    origin.mkdir()
    _git(origin, "init", "-q", "-b", "main")
    old = _commit(origin, "fleet/src/gbfleet/gate.py", "old = 1\n")
    clone = tmp_path / "clone"
    _git(tmp_path, "clone", "-q", str(origin), str(clone))
    return SimpleNamespace(origin=origin, clone=clone, old=old)


# ---- the trunk against the running code ----

def test_older_code_is_said_at_the_first_look_naming_both_commits(product):
    new = _commit(product.origin, "fleet/src/gbfleet/gate.py", "fixed = 1\n")
    tip = _commit(product.origin, "README.md", "unrelated\n")
    _git(product.clone, "fetch", "-q")

    said = TrunkWatch(product.clone, "origin/main", Source(product.old)).look()

    assert "OLDER" in said
    assert product.old[:12] in said and new[:12] in said and tip[:12] in said


def test_it_is_said_again_when_a_fetch_moves_the_trunk_and_not_between(product):
    watch = TrunkWatch(product.clone, "origin/main", Source(product.old))
    assert watch.look() == ""
    first = _commit(product.origin, "fleet/src/gbfleet/gate.py", "fixed = 1\n")
    assert watch.look() == "", "nothing was fetched yet"
    _git(product.clone, "fetch", "-q")
    assert first[:12] in watch.look()
    assert watch.look() == "", "the trunk has not moved since"
    second = _commit(product.origin, "fleet/src/gbagent/loop.py", "x = 1\n")
    _git(product.clone, "fetch", "-q")
    assert second[:12] in watch.look()


def test_a_trunk_that_changed_other_files_is_not_newer_gbfleet_source(product):
    _commit(product.origin, "backend/app.py", "x = 1\n")
    _git(product.clone, "fetch", "-q")
    assert TrunkWatch(product.clone, "origin/main", Source(product.old)).look() == ""


def test_code_ahead_of_the_trunk_is_not_older(product):
    ahead = _commit(product.clone, "fleet/src/gbfleet/gate.py", "mine = 1\n")
    assert TrunkWatch(product.clone, "origin/main", Source(ahead)).look() == ""


@pytest.mark.parametrize("source", [Source(), Source("0" * 40)])
def test_a_commit_that_cannot_be_compared_is_said_once_and_is_not_silence(product, source):
    watch = TrunkWatch(product.clone, "origin/main", source)
    assert "cannot tell" in watch.look()
    _commit(product.origin, "README.md", "moved\n")
    _git(product.clone, "fetch", "-q")
    assert watch.look() == ""


def test_a_repository_without_gbfleet_source_hears_nothing(tmp_path):
    repo = tmp_path / "other"
    repo.mkdir()
    _git(repo, "init", "-q", "-b", "main")
    _commit(repo, "app.py", "x = 1\n")
    assert TrunkWatch(repo, "main", Source()).look() == ""


# ---- what a package was built from ----

def test_a_checkout_answers_with_its_head_and_its_local_changes(product):
    package = product.clone / sc.PACKAGE
    assert sc.of_package(package) == Source(product.old, False)
    (package / "gate.py").write_text("edited = 1\n")
    assert sc.of_package(package) == Source(product.old, True)
    assert "uncommitted" in sc.of_package(package).text


def test_a_package_inside_another_repository_does_not_take_its_head(product):
    package = product.clone / ".venv" / "site-packages" / "gbfleet"
    package.mkdir(parents=True)
    assert sc.of_package(package) == Source()
    assert "unrecorded" in Source().text


@pytest.mark.parametrize("source", [Source("a" * 40), Source("a" * 40, True)])
def test_the_stamp_reads_back(tmp_path, source):
    (tmp_path / sc.STAMP).write_text(sc.stamp_text(source))
    assert sc.of_package(tmp_path) == source


def test_a_wheel_built_through_the_sdist_carries_the_commit(tmp_path):
    """The release path: `uv build` packs an sdist, then a wheel from it with no git there."""
    uv = shutil.which("uv")
    if uv is None:
        pytest.skip("uv is not on PATH")
    repo = tmp_path / "repo"
    shutil.copytree(FLEET, repo / "fleet", ignore=shutil.ignore_patterns(
        ".venv", "tests", "__pycache__", "dist", ".pytest_cache", sc.STAMP))
    _git(repo, "init", "-q", "-b", "main")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-qm", "source")
    head = _git(repo, "rev-parse", "HEAD")
    out = tmp_path / "dist"

    done = subprocess.run([uv, "build", "--python", sys.executable, "--out-dir", str(out),
                           "fleet"], cwd=repo, capture_output=True, text=True)
    if done.returncode and "hatchling" in done.stderr and "fetch" in done.stderr.lower():
        pytest.skip("hatchling could not be fetched")
    assert done.returncode == 0, done.stderr

    [wheel] = out.glob("*.whl")
    with zipfile.ZipFile(wheel) as packed:
        assert packed.namelist().count(f"gbfleet/{sc.STAMP}") == 1
        assert packed.read(f"gbfleet/{sc.STAMP}").decode() == f"{head}\n"
    assert _git(repo, "status", "--porcelain", "--", sc.SOURCE) == "", "the source tree was written to"


def test_the_stamp_is_not_a_difference_to_doctor(tmp_path):
    (tmp_path / "a.py").write_text("x = 1\n")
    before = doctor_mod._package_digest(tmp_path)
    (tmp_path / sc.STAMP).write_text("a" * 40)
    assert doctor_mod._package_digest(tmp_path) == before


def test_doctor_names_the_commit(tmp_path, monkeypatch):
    monkeypatch.setattr(sc, "running", lambda: Source("b" * 40))
    for name in [n for n in vars(doctor_mod) if n.startswith("check_")]:
        monkeypatch.setattr(doctor_mod, name, lambda *a, **k: None)
    out = io.StringIO()
    doctor_mod.run(repo=tmp_path, out=out)
    assert "b" * 12 in out.getvalue()


# ---- the drain says it ----

def test_say_stale_emits_only_when_there_is_something(monkeypatch):
    said: list[tuple] = []
    monkeypatch.setattr(until.observe, "emit", lambda event, **kw: said.append((event, kw)))
    lines = iter(["", "older"])
    watch = SimpleNamespace(look=lambda: next(lines))
    until._say_stale(watch)
    until._say_stale(watch)
    assert said == [("gbfleet_stale", {"detail": "older"})]


def test_a_drain_names_its_commit_at_start_and_says_it_when_the_trunk_moves(
    tmp_path, scripts, state, monkeypatch,
):
    """Through `until.run`: the start line, the start comparison, and one more look after a
    fetch moved the trunk while the loop ran."""
    repo = _repo_with_remote(tmp_path)
    old = _commit(repo, "fleet/src/gbfleet/gate.py", "old = 1\n")
    new = _commit(repo, "fleet/src/gbfleet/gate.py", "fixed = 1\n")
    _git(repo, "push", "-q", "origin", "main")
    monkeypatch.setattr(sc, "running", lambda: Source(old))
    events = _capture_emit(monkeypatch)
    moved: list[str] = []

    def tick(*_a, **_k):
        if not moved:
            moved.append(_commit(repo, "fleet/src/gbfleet/gate.py", "again = 1\n"))
            _git(repo, "push", "-q", "origin", "main")

    monkeypatch.setattr(until, "watch_tick", tick)
    planner, supervisor = _clients(tmp_path / "ws")
    until.run(repo, _factory(scripts, "works_then_exits"), planner, supervisor,
              api_key=KEY, server="http://gb.invalid", adapter="fake", state=state,
              workspace=tmp_path / "ws", poll=0, sleep=lambda _: None, empty_ticks=3,
              limits=Limits(max_workers=1, max_children=1), base_branch="main")

    [start] = [kw["detail"] for ev, kw in events if ev == "gbfleet_source"]
    assert old[:12] in start
    names = [ev for ev, _ in events]
    assert names[names.index("gbfleet_source") + 1] == "gbfleet_stale", "said at start"
    stale = [kw["detail"] for ev, kw in events if ev == "gbfleet_stale"]
    assert len(stale) == 2, stale
    assert old[:12] in stale[0] and new[:12] in stale[0]
    assert old[:12] in stale[1] and moved[0][:12] in stale[1]


def test_check_touchpoints_names_the_commit_it_measured_from(product, capsys):
    from gbfleet.cli import main

    _commit(product.clone, "mine.py", "x = 1\n")
    assert main(["check-touchpoints", "--path", str(product.clone),
                 "--declared", "mine.py"]) == 0
    assert f"measured from {product.old[:12]}" in capsys.readouterr().out
