"""The spec reviewer's one way to run a local test (GRPH-3797). See `review_test` for sabotage."""
from __future__ import annotations

import os
import socket
import sys
from pathlib import Path

import pytest

from gbfleet import review_test as rt
from gbfleet import watcher

LINUX = sys.platform.startswith("linux") and rt.limited_argv(["true"], Path("/"), Path("/tmp"))[0]
needs_sandbox = pytest.mark.skipif(
    not LINUX or bool(rt._probe(rt.limited_argv(["true"], Path("/"), Path("/tmp"))[0], None)),
    reason="no working bwrap on this host")
PY = sys.executable


def _run(code, tmp_path, **kw):
    return rt.run_limited([PY, "-c", code], tmp_path, **kw)


@pytest.mark.parametrize("platform,tool", [("linux", "bwrap"), ("darwin", "sandbox-exec")])
def test_a_host_that_cannot_apply_a_limit_does_not_run_and_is_not_verified(
        platform, tool, tmp_path, monkeypatch):
    monkeypatch.setattr(rt.shutil, "which", lambda name: None)
    res = rt.run_limited([PY, "-c", "open(%r,'w')" % str(tmp_path / "ran")], tmp_path,
                         platform=platform)
    assert not res.verified and res.limit == "sandbox" and tool in res.reason
    assert not (tmp_path / "ran").exists()
    assert res.statement().startswith("not verified")


def test_macos_profile_denies_network_outside_writes_and_key_files(tmp_path):
    prof = rt._mac_profile(tmp_path, tmp_path / "t")
    assert "(deny network*)" in prof and "(deny file-write*)" in prof
    assert str(tmp_path / "t") in prof and ".ssh" in prof and ".aws" in prof


def test_the_macos_command_is_built_when_sandbox_exec_exists(tmp_path, monkeypatch):
    monkeypatch.setattr(rt.shutil, "which", lambda name: "/usr/bin/sandbox-exec")
    argv, why = rt.limited_argv(["echo", "x"], tmp_path, tmp_path / "t", "darwin")
    assert argv[0] == "/usr/bin/sandbox-exec" and argv[-2:] == ["echo", "x"] and not why


@needs_sandbox
def test_a_passing_test_is_verified(tmp_path):
    res = _run("print('ok')", tmp_path)
    assert res.verified and "ok" in res.output


@needs_sandbox
def test_a_network_connection_is_stopped(tmp_path):
    code = ("import socket\ns=socket.socket()\ns.settimeout(3)\n"
            "s.connect(('93.184.216.34',80))")
    res = _run(code, tmp_path)
    assert not res.verified and res.limit == "network"


@needs_sandbox
def test_a_secret_in_the_environment_is_not_seen(tmp_path, monkeypatch):
    monkeypatch.setenv("GRAPHBAN_API_KEY", "gbk_SECRET")
    res = _run("import os,sys\nsys.exit(3 if 'GRAPHBAN_API_KEY' in os.environ else 0)", tmp_path)
    assert res.verified


@needs_sandbox
def test_a_key_file_in_a_home_directory_is_not_readable(tmp_path, monkeypatch):
    home = tmp_path / "home"
    (home / ".ssh").mkdir(parents=True)
    (home / ".ssh" / "id_key").write_text("PRIVATE")
    project = tmp_path / "project"
    project.mkdir()
    monkeypatch.setenv("HOME", str(home))
    code = (f"import os,sys\nsys.exit(3 if os.path.exists({str(home / '.ssh' / 'id_key')!r}) "
            "else 0)")
    assert _run(code, project).verified


@needs_sandbox
def test_a_write_outside_the_temporary_folder_is_stopped(tmp_path):
    res = _run(f"open({str(tmp_path / 'x')!r},'w')", tmp_path)
    assert not res.verified and res.limit == "write area"
    assert not (tmp_path / "x").exists()


@needs_sandbox
def test_a_write_inside_the_temporary_folder_is_allowed(tmp_path):
    assert _run("import os\nopen(os.path.join(os.environ['TMPDIR'],'x'),'w').write('1')",
                tmp_path).verified


@needs_sandbox
def test_a_test_past_its_limit_is_stopped_with_what_it_started(tmp_path):
    marker = tmp_path.parent / (tmp_path.name + "-child-pid")
    code = ("import subprocess,sys,time\n"
            "p=subprocess.Popen([sys.executable,'-c','import time;time.sleep(60)'])\n"
            "time.sleep(60)")
    res = _run(code, tmp_path, timeout=1.5)
    assert not res.verified and res.limit.startswith("time") and "1.5" in res.reason
    assert not marker.exists()


def test_the_time_limit_is_five_minutes():
    assert rt.TIME_LIMIT == 300


def test_a_hit_limit_is_recorded_as_not_verified_and_names_it():
    res = rt.Result(rt.NOT_VERIFIED, "network", "the test failed after meeting the network limit")
    assert res.statement() == ("not verified: the test failed after meeting the network limit "
                               "(limit: network)")
    assert not res.verified


def test_the_reviewer_prompt_names_the_command_and_not_the_project_controls():
    prompt = watcher.spec_review_prompt("s", "1", "/seat")
    assert "gbfleet review-test" in prompt and "nothing else" in prompt.lower()
    assert "not verified" in prompt
    assert "controls the project chose" not in prompt


def test_the_skill_agrees_with_the_prompt():
    text = (Path(__file__).resolve().parents[2] / ".claude/skills/graphban-spec-review/SKILL.md"
            ).read_text()
    assert "gbfleet review-test" in text and "controls the project chose" not in text
