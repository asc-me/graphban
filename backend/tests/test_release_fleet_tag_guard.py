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
