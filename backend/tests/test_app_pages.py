"""Every place to try in a story is checked against the app's pages (GRPH-3769).

Sabotage: make `_try_it` skip `check_try_it`, or `check_try_it` accept any page; the tests fail.
"""
from __future__ import annotations

import json
import re
from pathlib import Path

import pytest

from app.services import app_pages, release_story as rs

ROOT = Path(__file__).resolve().parents[2]

FACTS = {"GRPH-1": {"model": None, "send_backs": 0, "prd": None}}


def _draft(try_it):
    return {"format_version": 1, "cards": [
        {"ticket": "GRPH-1", "group": "New", "title": "A", "order": 1, "try_it": try_it}]}


def test_known_page_and_command_pass():
    assert app_pages.check_try_it("rules") is None
    assert app_pages.check_try_it("/page:rules".lstrip("/")) is None
    assert app_pages.check_try_it("command: gban fleet until") is None
    story = rs.make_story("v", FACTS, _draft("page:rules"))
    assert story["cards"][0]["try_it"] == "page:rules"


def test_unknown_page_fails_the_build():
    with pytest.raises(rs.StoryInvalid, match="not a page in the app"):
        rs.make_story("v", FACTS, _draft("page:nowhere"))
    with pytest.raises(rs.StoryInvalid):
        rs.make_story("v", FACTS, _draft("command:"))


def test_reading_keeps_card_drops_unknown_place():
    story = rs.read_story({"release": "v", "cards": _draft("nowhere")["cards"]}, FACTS)
    assert story["cards"][0]["try_it"] is None


def test_pages_file_has_unique_paths():
    paths = [p["path"] for p in app_pages.PAGES]
    assert len(paths) == len(set(paths))


def test_web_and_backend_lists_are_the_same():
    web = json.loads((ROOT / "web/src/features/settings/appPages.json").read_text())["pages"]
    assert web == list(app_pages.PAGES)


def test_no_web_file_imports_from_outside_web():
    bad = []
    for f in (ROOT / "web/src").rglob("*"):
        if f.suffix in (".ts", ".tsx") and "node_modules" not in f.parts:
            for m in re.finditer(r"""(?:from|import)\s*\(?\s*["']((?:\.\./)+[^"']*)["']""", f.read_text()):
                if (f.parent / m.group(1)).resolve().is_relative_to(ROOT / "web") is False:
                    bad.append(f"{f.relative_to(ROOT)}: {m.group(1)}")
    assert not bad, bad


def test_backend_app_does_not_load_files_from_outside_backend_for_this_check():
    for mod in (ROOT / "backend/app/services/app_pages.py", ROOT / "backend/app/services/release_story.py"):
        src = mod.read_text()
        assert "scripts" not in src and "spec_from_file_location" not in src and "parents[3]" not in src, mod
