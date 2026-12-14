"""GRPH-2484: the per-test trail a Windows shard leaves when it is ended from outside.

A pytest process ended by a console Ctrl-Break exits 0xC000013A with no FAILED line and no
summary, and `-q` dots name no test. `conftest.trail_mark` records each test's start and end
so the CI step can print the ones that were running when it died.
"""

from __future__ import annotations

from pathlib import Path

import conftest


def test_the_trail_is_silent_unless_asked(monkeypatch, tmp_path: Path):
    monkeypatch.delenv(conftest.TRAIL_ENV, raising=False)
    monkeypatch.chdir(tmp_path)
    conftest.trail_mark("start", "tests/x.py::t")
    assert list(tmp_path.iterdir()) == []


def test_the_trail_names_the_test_still_running(monkeypatch, tmp_path: Path):
    """What the CI step reads: a `start` with no matching `end` is a test in flight."""
    monkeypatch.setenv(conftest.TRAIL_ENV, str(tmp_path / "trail"))
    monkeypatch.setenv("PYTEST_XDIST_WORKER", "gw3")
    conftest.trail_mark("start", "tests/a.py::done")
    conftest.trail_mark("end", "tests/a.py::done")
    conftest.trail_mark("start", "tests/b.py::running")

    lines = (tmp_path / "trail" / "gw3.txt").read_text(encoding="utf-8").splitlines()
    started = {l.split("\t", 1)[1] for l in lines if l.startswith("start\t")}
    ended = {l.split("\t", 1)[1] for l in lines if l.startswith("end\t")}
    assert started - ended == {"tests/b.py::running"}
