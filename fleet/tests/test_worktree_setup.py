"""`[setup]` entries can name a working directory (GRPH-2974)."""
from __future__ import annotations

import stat
import sys
from pathlib import Path

import pytest

from gbagent import config

#: The stand-in pnpm is a `#!/bin/sh` script; Windows cannot exec one without a shell.
_posix = pytest.mark.skipif(sys.platform == "win32", reason="stand-in pnpm is a sh script")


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


@_posix
def test_pnpm_install_runs_from_web(tmp_path, monkeypatch):
    # Corepack reads the pnpm pin from the directory it starts in, so the install must start
    # in web/.
    log = _fake_pnpm(tmp_path, monkeypatch)
    root = _root(tmp_path, '{ run = "pnpm install --frozen-lockfile", cwd = "web" }')
    assert config.prepare(root) == ["pnpm install --frozen-lockfile"]
    assert Path(log.read_text().strip()) == (root / "web").resolve()


@_posix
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


@_posix
def test_failure_names_directory(tmp_path, monkeypatch):
    _fake_pnpm(tmp_path, monkeypatch, code=1)
    root = _root(tmp_path, '{ run = "pnpm install", cwd = "web" }')
    with pytest.raises(config.SetupFailed) as exc:
        config.prepare(root)
    assert str(root.resolve() / "web") in str(exc.value)


def test_table_entry_without_run_refuses(tmp_path):
    root = _root(tmp_path, '{ cwd = "web" }')
    with pytest.raises(config.SetupFailed, match="no `run`"):
        config.prepare(root)


def test_bad_entry_names_setup_not_tests(tmp_path):
    root = _root(tmp_path, "3")
    with pytest.raises(config.ConfigRefused) as exc:
        config.prepare(root)
    assert "[setup]" in str(exc.value) and "[tests]" not in str(exc.value)


def test_repository_config_installs_web_from_web():
    # The repository's own `.gbagent.toml` (GRPH-2991): the web install starts in web/, still
    # frozen, rather than `pnpm --dir web` from a root corepack cannot read a pin from.
    import tomllib

    repo = Path(__file__).resolve().parents[2]
    data = tomllib.loads((repo / config.CONFIG_NAME).read_text(encoding="utf-8"))
    entries = [config.setup_entry(e) for e in data["setup"]["commands"]]
    pnpm = [(argv, table) for argv, table in entries if argv[0] == "pnpm"]
    assert len(pnpm) == 1
    argv, table = pnpm[0]
    assert table is not None and table["cwd"] == "web"
    assert argv == ["pnpm", "install", "--frozen-lockfile"]
