"""GRPH-2641: every found-bug mode files a workaround a user could also hit.

The mode still decides a code defect in the item's files. The added sentence is
the other case — tooling, config, credentials, drains, docs — and it has to be
on the brief the child actually receives, in each mode on its own.
"""
from __future__ import annotations

import json
from pathlib import Path

import pytest

from app.services import delegation as D
from app.services import items as items_svc
from app.services import rule_toggles as T

ROOT = Path(__file__).resolve().parents[2]

SENTENCE = (
    "A problem you work around while building (tooling, config, credentials, drains, docs) "
    "that a user could also hit is filed as a bug, even after a hand fix, naming what failed, "
    "why nothing surfaced it, and what check would have; a problem in Graphban itself goes "
    "upstream with `report_graphban_issue`, one this project's users could hit is filed in "
    "this project."
)

#: The code-defect half of each mode, unchanged by the sentence above it.
MODE_CODE_DEFECT = {
    "fix_in_build": "a bug in the files of this item is fixed on this item; a bug outside them "
                    "is a ticket.",
    "file_ticket": "a bug found during the work is a new ticket, including a bug in this "
                   "item's files.",
}

SKILLS = (
    "cli/src/gban/skills/graphban-work/SKILL.md",
    "cli/src/gban/skills/graphban-delegation/SKILL.md",
    ".agents/skills/graphban-work/SKILL.md",
    ".claude/skills/graphban-work/SKILL.md",
    ".agents/skills/graphban-delegation/SKILL.md",
    ".claude/skills/graphban-delegation/SKILL.md",
)

PACK_SKILLS = (
    ".claude/skills/graphban-work/SKILL.md",
    ".claude/skills/graphban-delegation/SKILL.md",
)


@pytest.fixture()
def db(client):
    from app.db import SessionLocal
    s = SessionLocal()
    try:
        yield s
    finally:
        s.close()


def _mode(monkeypatch, mode):
    monkeypatch.setattr(T, "found_bug_mode", lambda db, pid: mode)


def test_every_product_mode_carries_its_own_sentence():
    """A mode the toggle can return and a mode the brief can render are the same set.
    A mode added on one side only would ship a brief that KeyErrors, or a sentence
    no toggle can select."""
    assert set(D._FOUND_BUG_BRIEF) == set(T.FOUND_BUG_MODES) == set(MODE_CODE_DEFECT)


@pytest.mark.parametrize("mode", sorted(T.FOUND_BUG_MODES))
def test_brief_under_each_mode_files_what_a_user_could_hit(db, monkeypatch, mode):
    _mode(monkeypatch, mode)
    item = items_svc.create_item(
        db, title=f"held-{mode}", touchpoints=["backend/app/x.py"], project_id="core")
    text = D.brief(db, item)["text"]
    lines = [line for line in text.splitlines() if line.startswith("Found bug:")]
    assert lines == [
        f"Found bug: {mode} — {MODE_CODE_DEFECT[mode]} {SENTENCE}"
    ]
    assert "report_graphban_issue" in lines[0]


def test_skills_and_pack_say_the_same_sentence():
    for rel in SKILLS:
        body = (ROOT / rel).read_text(encoding="utf-8")
        assert body.count(SENTENCE) == 1, rel
    pack = json.loads((ROOT / "backend/scripts/gban_playbooks.json").read_text(encoding="utf-8"))
    by_path = {entry["path"]: entry["body"] for entry in pack["files"]}
    for rel in PACK_SKILLS:
        assert by_path[rel].count(SENTENCE) == 1, rel
