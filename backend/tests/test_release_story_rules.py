"""Sources and numbers rules for a release-story draft (GRPH-3758).

Sabotage: let an unsourced number through in `check_card`, drop the ratio check in
`_comparison_ok`, or skip the picture's numbers; the matching test fails.
"""
from __future__ import annotations

import pytest

from app.services import release_story as rs
from app.services import release_story_rules as rules

TEXTS = {"GRPH-1": {"ticket": "Search now takes 100 ms instead of 600 ms", "evidence": "",
                    "prd_section": ""},
         "GRPH-2": {"ticket": "Search takes 100 ms", "evidence": "passed 12", "prd_section": "Speed"}}


def _card(**kw):
    c = {"ticket": "GRPH-1", "title": "Faster", "what_changed": "", "how_it_helps": "",
         "sources": [], "picture": None}
    c.update(kw)
    return c


def _src(claim, ref="GRPH-1", kind="ticket"):
    return {"claim": claim, "kind": kind, "ref": ref}


def test_claim_without_source_fails_and_unknown_source_fails():
    assert rules.check_card(_card(how_it_helps="Quicker"), TEXTS)
    bad = _card(how_it_helps="Quicker", sources=[_src("how_it_helps", "GRPH-99")])
    assert "not a ticket in this release" in rules.check_card(bad, TEXTS)[0]
    ok = _card(how_it_helps="Quicker", sources=[_src("how_it_helps")])
    assert rules.check_card(ok, TEXTS) == []


def test_over_five_times_faster_needs_both_numbers():
    both = _card(how_it_helps="Over five times faster", sources=[_src("how_it_helps")])
    assert rules.check_card(both, TEXTS) == []
    one = _card(how_it_helps="Over five times faster",
                sources=[_src("how_it_helps", "GRPH-2")])
    assert any("five" in p or "5" in p for p in rules.check_card(one, TEXTS))


def test_number_in_no_source_is_caught_in_text_and_picture():
    text = _card(what_changed="Now 42 pages", sources=[_src("what_changed")])
    assert any("42" in p for p in rules.check_card(text, TEXTS))
    pic = _card(picture={"template": "before_after_bars", "values": {"before": 600, "after": 77}},
                sources=[_src("what_changed")])
    problems = rules.check_card(pic, TEXTS)
    assert any("77" in p for p in problems)
    good = _card(picture={"template": "before_after_bars", "values": {"before": 600, "after": 100}},
                 sources=[_src("what_changed")])
    assert rules.check_card(good, TEXTS) == []


def test_measurement_names_who_and_on_what_and_before_after_needs_both():
    m = _card(what_changed="Takes 100 ms", sources=[_src("what_changed")])
    assert any("measured" in p for p in rules.check_card(m, TEXTS))
    m["what_changed"] = "Takes 100 ms, measured by CI on the test runner"
    assert rules.check_card(m, TEXTS) == []
    half = _card(picture={"template": "before_after_bars", "values": {"before": 600}})
    assert any("after" in p for p in rules.check_card(half, TEXTS))


def test_records_and_words_and_keys_are_not_flagged():
    c = _card(what_changed="Twice as clear, 3 tickets, see GRPH-1234", sources=[_src("what_changed")])
    assert rules.check_card(c, TEXTS, {3.0, 2.0}) == []
    assert rules.numbers("GRPH-1234 in 2027.01.1") == set()
    assert rules.numbers("twice and 5") == {2.0, 5.0}


def test_make_story_applies_rules_when_texts_given():
    facts = {"GRPH-1": {"model": None, "send_backs": 0, "prd": None}}
    draft = {"cards": [{"ticket": "GRPH-1", "group": "New", "title": "A", "order": 1,
                        "what_changed": "Now 42", "sources": [_src("what_changed")]}]}
    assert rs.make_story("v", facts, draft)
    with pytest.raises(rs.StoryInvalid, match="42"):
        rs.make_story("v", facts, draft, source_texts=TEXTS)


def test_save_story_and_read_story_refuse_an_unsourced_number():
    facts = {"GRPH-1": {"model": None, "send_backs": 0, "prd": None}}
    draft = {"release": "v", "cards": [{"ticket": "GRPH-1", "group": "New", "title": "A",
                                        "order": 1, "what_changed": "Now 42",
                                        "sources": [_src("what_changed")]}]}
    with pytest.raises(rs.StoryInvalid, match="42"):
        rs.save_story(draft, facts, TEXTS)
    with pytest.raises(rs.StoryInvalid, match="source texts"):
        rs.save_story(draft, facts, None)
    assert rs.read_story(draft, facts, source_texts=TEXTS) is None
    ok = {"release": "v", "cards": [{"ticket": "GRPH-1", "group": "New", "title": "A",
                                     "order": 1, "what_changed": "Search is quicker",
                                     "sources": [_src("what_changed")]}]}
    assert rs.save_story(ok, facts, TEXTS)["cards"][0]["what_changed"] == "Search is quicker"
