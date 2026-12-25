"""`[setup]` entries can name a working directory (GRPH-2974)."""
from __future__ import annotations

import stat
import tomllib
from pathlib import Path

import pytest

from gbagent import config

REPO = Path(__file__).resolve().parents[2]


def _root(tmp_path, entries: str) -> Path:
    (tmp_path / "web").mkdir()
    (tmp_path / config.CONFIG_NAME).write_text(
        f'[tests]\ncommand = "git hi"\n[setup]\ncommands = [{entries}]\n'
    )
    return tmp_path


def _fake_pnpm(tmp_path, monkeypatch, code=0) -> Path:
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    log = tmp_path / "pnpm.log"
    exe = bin_dir / "pnpm"
    exe.write_text(f'#!/bin/sh\npwd > "{log}"\nexit {code}\n')
    exe.chmod(exe.stat().st_mode | stat.S_IEXEC)
    monkeypatch.setenv("PATH", f"{bin_dir}:/usr/bin:/bin")
    return log


def test_repo_installs_web_dependencies_from_web(tmp_path, monkeypatch):
    log = _fake_pnpm(tmp_path, monkeypatch)
    work = tmp_path / "wt"
    (work / "web").mkdir(parents=True)
    data = tomllib.loads((REPO / config.CONFIG_NAME).read_text())
    pnpm = [e for e in data["setup"]["commands"] if "pnpm" in str(e)]
    assert len(pnpm) == 1 and "--frozen-lockfile" in pnpm[0]["run"]
    (work / config.CONFIG_NAME).write_text(
        '[tests]\ncommand = "git hi"\n[setup]\ncommands = [{ run = "%s", cwd = "%s" }]\n'
        % (pnpm[0]["run"], pnpm[0]["cwd"])
    )
    config.prepare(work)
    assert Path(log.read_text().strip()).name == "web"


def test_plain_string_runs_in_root(tmp_path, monkeypatch):
    log = _fake_pnpm(tmp_path, monkeypatch)
    root = _root(tmp_path, '"pnpm install"')
    config.prepare(root)
    assert Path(log.read_text().strip()) == root.resolve()


@pytest.mark.parametrize("cwd", ["/tmp", "../x", "missing"])
def test_bad_directory_refuses_and_names_entry(tmp_path, cwd):
    root = _root(tmp_path, '{ run = "true", cwd = "%s" }' % cwd)
    with pytest.raises(config.SetupFailed) as exc:
        config.prepare(root)
    assert "'true'" in str(exc.value) and cwd in str(exc.value)


def test_failure_names_directory(tmp_path, monkeypatch):
    _fake_pnpm(tmp_path, monkeypatch, code=1)
    root = _root(tmp_path, '{ run = "pnpm install", cwd = "web" }')
    with pytest.raises(config.SetupFailed) as exc:
        config.prepare(root)
    assert str(root.resolve() / "web") in str(exc.value)
