"""GRPH-3380: a failed browser step's `[harness page]` blocks reach the CI-failure note.

Sabotage: drop the `_harness_pages_from_log` call in `failed_test_summary` and
`test_note_carries_the_harness_page_block` fails.
"""
from __future__ import annotations

from pathlib import Path

from test_ci_red_names_tests import _forge

from gbfleet.until_merge import _harness_pages_from_log, failed_test_summary

STAMP = "2026-12-29T10:00:00.0000000Z "


def _log(*lines: str) -> str:
    return "".join(f"{STAMP}{ln}\n" for ln in lines)


LOG = _log(
    "##[group]Run pnpm e2e",
    "##[endgroup]",
    "  \u2718  1 [chromium] \u203a a.play.ts:3:1 \u203a draws (5.0s)",
    "[harness page] a.play.ts \u203a draws",
    "  console.error: boom",
    "  page error: Error: bad",
    "        at draw (app.js:1:1)",
    "  HTTP 500 Server Error: GET http://x/api",
    "  \u2713  2 [chromium] \u203a b.play.ts:3:1 \u203a other (1.0s)",
    *[f"  \u2713  {n} [chromium] \u203a c.play.ts \u203a t{n} (1.0s)" for n in range(3, 60)],
    "  1 failed",
    "##[error]Process completed with exit code 1.",
)


def test_note_carries_the_harness_page_block(monkeypatch):
    _forge(monkeypatch, LOG)
    note = failed_test_summary(Path("."), "gb/x")
    assert ("[harness page] a.play.ts \u203a draws\n  console.error: boom\n"
            "  page error: Error: bad\n        at draw (app.js:1:1)\n"
            "  HTTP 500 Server Error: GET http://x/api") in note
    assert "b.play.ts" not in _harness_pages_from_log(LOG)


def test_long_and_many_blocks_say_what_was_cut():
    lines: list[str] = []
    for n in range(7):
        lines += [f"[harness page] t{n}", *[f"  console.error: e{i}" for i in range(20)], ""]
    out = _harness_pages_from_log(_log(*lines))
    assert "... 8 line(s) cut ..." in out
    assert "console.error: e19" in out
    assert "2 more [harness page] block(s) cut" in out
    assert len(out.encode()) < 3200


def test_log_without_a_block_adds_nothing():
    assert _harness_pages_from_log(_log("FAILED tests/x.py::t - no")) == ""
