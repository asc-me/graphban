"""Suite-wide isolation for harness files the CLI may write (GRPH-2323)."""
from __future__ import annotations

import re

import pytest

from gban import output


@pytest.fixture(autouse=True)
def isolated_codex_home(tmp_path_factory, monkeypatch):
    """`gban setup` writes `$CODEX_HOME/config.toml` when Codex is installed and the file
    exists. Left real, any setup or doctor test run on a machine with Codex would rewrite the
    developer's `~/.codex/config.toml`. Tests that cover Codex write the file here first."""
    home = tmp_path_factory.mktemp("codexhome")
    monkeypatch.setenv("CODEX_HOME", str(home))
    return home / "config.toml"


#: A `gban …` command written into a sentence, or a row that calls itself the next step.
_BURIED = re.compile(r"`(?:cd [^`]*)?gban [^`]+`|^\s*next:|^\s*gban .*  # ", re.MULTILINE)


@pytest.fixture(autouse=True)
def no_next_step_is_buried_in_details(request, monkeypatch):
    """PRD-151: every fix and next step is on its own line, under Needs attention or Next. So
    no Details row any test makes a command print may carry a `gban …` command to run."""
    buried: list[str] = []
    real = output.render

    def render(out, **options):
        buried.extend(row for d in out.details for row in [f"{d.label}: {d.value}"]
                      if _BURIED.search(row))
        return real(out, **options)

    if request.module.__name__ != "test_output":  # that module feeds the layout made-up rows
        monkeypatch.setattr(output, "render", render)
    yield
    assert not buried, f"a next step inside Details: {buried}"
