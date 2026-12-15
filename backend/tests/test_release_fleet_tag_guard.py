"""GRPH-2518: a fleet-v* tag is refused while its backend changes are in no published CalVer."""
from __future__ import annotations

import datetime as dt
import pathlib
import subprocess
import sys

REPO = pathlib.Path(__file__).resolve().parents[2]
sys.path.insert(0, str(REPO / "scripts"))
import graphban_release as rel  # noqa: E402

TODAY = dt.date(2026, 12, 15)


def _g(repo, *a):
    subprocess.run(["git", "-C", str(repo), "-c", "user.name=t", "-c", "user.email=t@t", *a],
                   check=True, capture_output=True)


def _commit(repo, path, text):
    p = repo / path
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(text)
    _g(repo, "add", "-A")
    _g(repo, "commit", "-m", text)


def _repo(tmp_path):
    tmp_path.mkdir(parents=True, exist_ok=True)
    _g(tmp_path, "init", "-q")
    _commit(tmp_path, "backend/app/version.py", '__version__ = "2026.12.1"\n')
    _g(tmp_path, "tag", "fleet-v0.1.0")
    _g(tmp_path, "tag", "2026.12.1")
    return tmp_path


def test_refuses_and_names_calver(tmp_path):
    repo = _repo(tmp_path)
    _commit(repo, "backend/app/x.py", "x = 1\n")
    ok, msg = rel.check_fleet_tag(repo, "fleet-v0.1.1", today=TODAY)
    assert not ok
    assert "Publish CalVer 2026.12.2 first" in msg
    # 2026.12.2 is not stamped anywhere yet and `publish` refuses an unstamped ref, so the
    # fix named has to start at the stamp.
    assert "graphban_release.py stamp 2026.12.2" in msg
    assert "graphban_release.py publish 2026.12.2" in msg


def test_refusal_names_the_stamped_version_that_is_not_published_yet(tmp_path):
    """Between the stamp PR merging and `publish` — the state the 2026-12-13 fleet tag raced.

    The CalVer to publish first is the one already stamped. Naming the one after it sends the
    reader to `publish 2026.12.3`, which is itself refused: the ref is stamped 2026.12.2.
    """
    repo = _repo(tmp_path)
    _commit(repo, "backend/app/x.py", "x = 1\n")
    _commit(repo, "backend/app/version.py", '__version__ = "2026.12.2"\n')
    ok, msg = rel.check_fleet_tag(repo, "fleet-v0.1.1", today=TODAY)
    assert not ok
    assert "Publish CalVer 2026.12.2 first" in msg
    assert "graphban_release.py publish 2026.12.2" in msg
    assert "2026.12.3" not in msg
    assert "graphban_release.py stamp" not in msg


def test_refusal_reads_the_stamp_at_the_ref_not_the_working_tree(tmp_path):
    repo = _repo(tmp_path)
    _commit(repo, "backend/app/x.py", "x = 1\n")
    _g(repo, "tag", "before-stamp")
    _commit(repo, "backend/app/version.py", '__version__ = "2026.12.2"\n')
    # The working tree is stamped 2026.12.2; the ref asked about is still on 2026.12.1.
    ok, msg = rel.check_fleet_tag(repo, "fleet-v0.1.1", ref="before-stamp", today=TODAY)
    assert not ok
    assert "graphban_release.py stamp 2026.12.2" in msg
    assert "is stamped" not in msg


def test_refusal_says_fetch_when_origin_has_a_calver_this_clone_lacks(tmp_path):
    """`--contains` sees local tags only, so a CalVer on origin alone is unmeasured, not absent."""
    origin = tmp_path / "origin.git"
    repo = _repo(tmp_path / "work")
    _commit(repo, "backend/app/x.py", "x = 1\n")
    _commit(repo, "backend/app/version.py", '__version__ = "2026.12.2"\n')
    _g(repo, "tag", "2026.12.2")
    _g(repo, "clone", "-q", "--bare", str(repo), str(origin))
    _g(repo, "remote", "add", "origin", str(origin))
    _g(repo, "tag", "-d", "2026.12.2")
    ok, msg = rel.check_fleet_tag(repo, "fleet-v0.1.1", today=TODAY)
    assert not ok
    assert "2026.12.2 is on origin and not in this clone" in msg
    assert "git fetch --tags origin" in msg
    assert "2026.12.3" not in msg
    _g(repo, "fetch", "-q", "--tags", "origin")
    ok, msg = rel.check_fleet_tag(repo, "fleet-v0.1.1", today=TODAY)
    assert ok and "2026.12.2" in msg


def test_passes_once_a_calver_contains_the_change(tmp_path):
    repo = _repo(tmp_path)
    _commit(repo, "backend/app/x.py", "x = 1\n")
    _g(repo, "tag", "2026.12.2")
    ok, msg = rel.check_fleet_tag(repo, "fleet-v0.1.1", today=TODAY)
    assert ok and "2026.12.2" in msg


def test_passes_with_fleet_only_changes(tmp_path):
    repo = _repo(tmp_path)
    _commit(repo, "fleet/a.py", "a = 1\n")
    ok, _ = rel.check_fleet_tag(repo, "fleet-v0.1.1", today=TODAY)
    assert ok
