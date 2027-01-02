"""Every place to try in a story is checked against the app's pages (GRPH-3769).

Sabotage: make `_try_it` skip `check_try_it`, or `check_try_it` accept any page; the tests fail.
"""
from __future__ import annotations

import importlib.util
import json
from pathlib import Path

import pytest

from app.services import release_story as rs

ROOT = Path(__file__).resolve().parents[2]
spec = importlib.util.spec_from_file_location("app_pages", ROOT / "scripts" / "app_pages.py")
app_pages = importlib.util.module_from_spec(spec)
spec.loader.exec_module(app_pages)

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
    paths = [p["path"] for p in json.loads(app_pages.PAGES_FILE.read_text())["pages"]]
    assert len(paths) == len(set(paths))
