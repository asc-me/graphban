"""GRPH-3734 — decide the possible cause from recorded facts: one row of the table each."""
from __future__ import annotations

import pytest

from app.models import Item
from app.services import spec_causes as causes

from tests.test_harness_telemetry import _item, db, key, proj  # noqa: F401

ROWS = [
    # section mentions, rule asks, tickets mention, instructions mention -> cause
    (False, False, False, False, causes.PRD_GAP_LEFT_OUT),
    (True, False, False, False, causes.PRD_GAP_LOST_IN_SPLIT),
    (False, True, False, False, causes.PRD_GAP_LOST_IN_SPLIT),
    (True, False, True, False, causes.PROMPT_ISSUE),
    (False, True, True, False, causes.PROMPT_ISSUE),
    (True, False, True, True, causes.NONE),
]


@pytest.mark.parametrize("section,rule,tickets,instr,want", ROWS)
def test_each_row_of_the_table_gives_its_result(section, rule, tickets, instr, want):
    assert causes.decide(section, rule, tickets, instr) == want


def test_mentions_reads_a_spec_slug_or_a_label_word():
    assert causes.mentions("Update the Architecture-Spec.", ["architecture-spec"])
    assert causes.mentions("set the transit label", causes.LABEL_WORDS)
    assert not causes.mentions("nothing here", ["architecture-spec"])
    assert not causes.mentions(None, ["x"])


def _trail(section, instructions):
    return {"status": causes.TRACED, "missing": [], "tickets": [{"id": "T", "title": "t"}],
            "prd_section": {"recorded": True, "text": section},
            "instructions": {"recorded": True, "text": instructions}}


def _set_ticket(db, item_id, text):
    it = db.get(Item, item_id)
    it.prd_id, it.description = "GRPH-P1", text
    db.commit()


def test_cause_of_reads_the_tickets_and_the_instructions(client, key, proj, db):
    item = _item(client, key, "add web", touchpoints=["web/*"])
    _set_ticket(db, item, "no spec named")
    t = _trail("Update the arch spec", "Build it")
    t["tickets"] = [{"id": item, "title": "add web"}]
    got = causes.cause_of(db, t, ["arch"])
    assert got["cause"] == causes.PRD_GAP_LOST_IN_SPLIT and got["possible"] is True
    _set_ticket(db, item, "update the arch spec")
    assert causes.cause_of(db, t, ["arch"])["cause"] == causes.PROMPT_ISSUE
    t["instructions"]["text"] = "Build it and update the arch spec"
    assert causes.cause_of(db, t, ["arch"])["cause"] == causes.NONE


def test_a_trail_with_a_missing_step_is_unknown_not_a_cause(db):
    t = {"status": causes.TRACED, "missing": ["instructions: not recorded"], "tickets": []}
    got = causes.cause_of(db, t, ["arch"])
    assert got["cause"] == causes.UNKNOWN_CAUSE and got["missing"] == t["missing"]
    assert causes.cause_of(db, {"status": causes.AMBIGUOUS, "missing": []}, [])["cause"] \
        == causes.UNKNOWN_CAUSE
