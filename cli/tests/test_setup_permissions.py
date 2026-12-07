"""`gban setup` grants Claude Code `gban fleet` in .claude/settings.local.json (GRPH-2298)."""
from __future__ import annotations

import json
import subprocess
from pathlib import Path

import pytest

from gban import setup as setup_mod
from gban.doctor import FAIL, PASS, UNKNOWN

GRANT = "Bash(gban fleet:*)"
REL = ".claude/settings.local.json"


@pytest.fixture()
def repo(tmp_path):
    r = tmp_path / "repo"
    r.mkdir()
    subprocess.run(["git", "init", "-q", str(r)], check=True)
    return r


def _ignored(repo: Path) -> bool:
    return subprocess.run(["git", "-C", str(repo), "check-ignore", "-q", REL]).returncode == 0


def _settings(repo: Path) -> dict:
    return json.loads((repo / REL).read_text())


def test_grant_is_written_ignored_and_tells_the_person_to_restart(repo):
    lines = setup_mod.grant_fleet(repo)
    assert [l["status"] for l in lines] == [PASS]
    assert "restart" in lines[0]["detail"]
    assert _settings(repo) == {"permissions": {"allow": [GRANT]}}
    assert _ignored(repo)


def test_rerun_adds_no_duplicate_and_keeps_the_persons_entries(repo):
    (repo / ".claude").mkdir()
    (repo / REL).write_text(json.dumps(
        {"model": "x", "permissions": {"allow": ["Bash(ls:*)"], "ask": ["a"]}}))
    setup_mod.grant_fleet(repo)
    lines = setup_mod.grant_fleet(repo)
    assert lines[0]["status"] == PASS
    assert _settings(repo) == {"model": "x", "permissions": {
        "allow": ["Bash(ls:*)", GRANT], "ask": ["a"]}}


def test_permissions_without_allow_gets_the_list(repo):
    (repo / ".claude").mkdir()
    (repo / REL).write_text(json.dumps({"permissions": {"deny": []}}))
    setup_mod.grant_fleet(repo)
    assert _settings(repo)["permissions"] == {"deny": [], "allow": [GRANT]}


def test_a_tracked_settings_file_is_refused_with_no_write(repo):
    (repo / ".claude").mkdir()
    (repo / REL).write_text("{}")
    subprocess.run(["git", "-C", str(repo), "add", "-f", REL], check=True)
    lines = setup_mod.grant_fleet(repo)
    assert lines[0]["status"] == FAIL
    assert "git rm --cached" in lines[0]["detail"]
    assert (repo / REL).read_text() == "{}"


def test_unparseable_json_is_refused_with_no_write(repo):
    (repo / ".claude").mkdir()
    (repo / REL).write_text("{nope")
    assert setup_mod.grant_fleet(repo)[0]["status"] == FAIL
    assert (repo / REL).read_text() == "{nope"


@pytest.mark.parametrize("body", [{"permissions": []}, {"permissions": {"allow": "x"}}, []])
def test_shapes_setup_does_not_understand_are_refused(repo, body):
    (repo / ".claude").mkdir()
    (repo / REL).write_text(json.dumps(body))
    assert setup_mod.grant_fleet(repo)[0]["status"] == FAIL
    assert json.loads((repo / REL).read_text()) == body


def test_a_symlink_resolving_outside_the_repo_is_refused(repo, tmp_path):
    outside = tmp_path / "outside.json"
    outside.write_text("{}")
    (repo / ".claude").mkdir()
    (repo / REL).symlink_to(outside)
    assert setup_mod.grant_fleet(repo)[0]["status"] == FAIL
    assert outside.read_text() == "{}"


def test_a_matching_deny_is_unknown_and_left_in_place(repo):
    (repo / ".claude").mkdir()
    (repo / REL).write_text(json.dumps({"permissions": {"deny": ["Bash(gban fleet:*)"]}}))
    lines = setup_mod.grant_fleet(repo)
    assert lines[0]["status"] == UNKNOWN
    assert "Bash(gban fleet:*)" in lines[0]["detail"]
    assert _settings(repo)["permissions"]["deny"] == ["Bash(gban fleet:*)"]
