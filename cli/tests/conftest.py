"""Suite-wide isolation for harness files the CLI may write (GRPH-2323)."""
from __future__ import annotations

import pytest


@pytest.fixture(autouse=True)
def isolated_codex_home(tmp_path_factory, monkeypatch):
    """`gban setup` writes `$CODEX_HOME/config.toml` when Codex is installed and the file
    exists. Left real, any setup or doctor test run on a machine with Codex would rewrite the
    developer's `~/.codex/config.toml`. Tests that cover Codex write the file here first."""
    home = tmp_path_factory.mktemp("codexhome")
    monkeypatch.setenv("CODEX_HOME", str(home))
    return home / "config.toml"
