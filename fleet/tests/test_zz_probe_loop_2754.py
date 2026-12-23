"""Loop coverage kept from the GRPH-2754 salvage; the acceptance walk is
`test_until_merge.py::test_a_second_line_run_merges_and_does_not_block_the_dependent`.
"""
from __future__ import annotations

from tests.test_until_merge import (
    test_a_second_line_run_merges_and_does_not_block_the_dependent as _walk,
)


def test_line_second_run_merges_dep_and_does_not_block_user(
        git_repo, tmp_path, scripts, state, monkeypatch):
    _walk(git_repo, tmp_path, scripts, state, monkeypatch)
