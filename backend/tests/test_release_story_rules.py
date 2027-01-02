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


def test_one_page_is_not_a_number_when_the_release_has_more_than_one_ticket():
    texts = {**TEXTS, "GRPH-3": {"ticket": "Other", "evidence": "", "prd_section": ""}}
    records = rules.record_numbers({"GRPH-1": {}, "GRPH-2": {}, "GRPH-3": {}})
    assert 1.0 not in records
    for prose in ("Everything is now on one page", "in one place"):
        c = _card(what_changed=prose, sources=[_src("what_changed")])
        assert rules.check_card(c, texts, records) == []
    assert rules.numbers("one page") == set()
    assert rules.numbers("once") == set()
    assert 1.0 in rules.numbers("one ms")
    assert 1.0 in rules.numbers("one times faster")


def test_plain_card_with_a_number_in_the_title_passes():
    texts = {"GRPH-1": {"ticket": "Run 4 checks at the same time", "evidence": "",
                        "prd_section": ""}}
    plain = _card(group="Under the hood", title="Run 4 checks at the same time")
    assert rules.check_card(plain, texts) == []
    drafted = _card(group="New", title="Run 4 checks at the same time",
                    what_changed="Checks run together", sources=[_src("what_changed")])
    assert rules.check_card(drafted, texts) == []


def test_make_story_marks_a_card_when_texts_given():
    facts = {"GRPH-1": {"model": None, "send_backs": 0, "prd": None}}
    draft = {"cards": [{"ticket": "GRPH-1", "group": "New", "title": "A", "order": 1,
                        "what_changed": "Now 42", "sources": [_src("what_changed")]}]}
    assert rs.make_story("v", facts, draft)
    marked = rs.make_story("v", facts, draft, source_texts=TEXTS)
    assert any("42" in r for r in marked["cards"][0]["reasons"])


def test_save_story_marks_an_unsourced_number_and_read_story_keeps_the_page():
    facts = {"GRPH-1": {"model": None, "send_backs": 0, "prd": None}}
    draft = {"release": "v", "cards": [{"ticket": "GRPH-1", "group": "New", "title": "A",
                                        "order": 1, "what_changed": "Now 42",
                                        "sources": [_src("what_changed")]}]}
    saved = rs.save_story(draft, facts, TEXTS)
    assert any("42" in r for r in saved["cards"][0]["reasons"])
    with pytest.raises(rs.StoryInvalid, match="source texts"):
        rs.save_story(draft, facts, None)
    shown = rs.read_story(saved, facts)
    assert shown is not None and shown["cards"][0]["what_changed"] == "Now 42"
    ok = {"release": "v", "cards": [{"ticket": "GRPH-1", "group": "New", "title": "A",
                                     "order": 1, "what_changed": "Search is quicker",
                                     "sources": [_src("what_changed")]}]}
    assert rs.save_story(ok, facts, TEXTS)["cards"][0]["what_changed"] == "Search is quicker"


def test_ninety_five_ticket_release_with_numbered_titles_is_saved_and_read_back():
    facts = {f"GRPH-{i}": {"model": None, "send_backs": 0, "prd": None} for i in range(1, 96)}
    texts = {k: {"ticket": f"Run {i} checks at the same time\n", "evidence": "",
                 "prd_section": ""} for i, k in enumerate(facts, 1)}
    cards = [{"ticket": k, "group": "Under the hood", "title": f"Run {i} checks at the same time",
              "order": i, "what_changed": "", "how_it_helps": "", "sources": []}
             for i, k in enumerate(facts, 1)]
    saved = rs.save_story({"release": "v", "cards": cards}, facts, texts)
    assert len(saved["cards"]) == 95
    assert all(not c.get("reasons") for c in saved["cards"])
    got = rs.read_story(saved, facts)
    assert got is not None and len(got["cards"]) == 95
    assert [c["title"] for c in got["cards"]] == [c["title"] for c in cards]


# --- Security cards (GRPH-3759) ----------------------------------------------------------------
SEC = {"GRPH-1": {"ticket": "Fix key check\nAnyone could read another project's data by guessing "
                            "the project key in the address bar.\n## Acceptance\n- refused",
                  "evidence": "", "prd_section": "", "security": True},
       "GRPH-2": {"ticket": "Tidy\nNeeds permissions to list members", "evidence": "",
                  "prd_section": ""}}


def _sec(**kw):
    base = dict(title="Projects are private", what_changed="Project data is now checked.",
                how_it_helps="Only members see a project.", group="Fixed",
                sources=[_src("what_changed"), _src("how_it_helps")])
    return _card(**{**base, **kw})


def test_unconfirmed_security_card_blocks_approval():
    card = rules.flag_security([_sec()], SEC)[0]
    assert card["security"] is True
    assert rules.approval_blockers([card], SEC)
    rules.confirm_security(card)
    assert rules.approval_blockers([card], SEC) == []


def test_security_card_with_problem_text_is_marked():
    bad = _sec(how_it_helps="Anyone could read another project's data by guessing the key")
    assert any("problem description" in p for p in rules.check_card(bad, SEC))
    assert not any("problem description" in p for p in rules.check_card(_sec(), SEC))
    other = dict(SEC["GRPH-1"], security=False)
    assert not any("problem description" in p
                   for p in rules.check_card(bad, {"GRPH-1": other}))


def test_ai_cannot_remove_flag_owner_can_and_it_is_recorded():
    card = rules.flag_security([_sec()], SEC)[0]
    with pytest.raises(rs.StoryInvalid):
        rules.set_security(card, False, by="ai", role=None, is_ai=True)
    with pytest.raises(rs.StoryInvalid):
        rules.set_security(card, False, by="bo", role="member")
    assert card["security"] is True
    rules.confirm_security(card)
    rules.set_security(card, False, by="amy", role="owner")
    assert "security" not in card and card["security_removed_by"] == "amy"
    assert "security_confirmed" not in card


def test_unflagged_access_card_listed_and_blocks_until_confirmed():
    texts = {"GRPH-2": SEC["GRPH-2"]}
    card = _card(ticket="GRPH-2")
    assert rules.unflagged_mentions([card], texts) == ["GRPH-2"]
    assert rules.approval_blockers([card], texts)
    rules.confirm_security(card)
    assert rules.approval_blockers([card], texts) == []
    # with something flagged, the list is not shown
    assert rules.unflagged_mentions([card, _sec()], {**texts, **SEC}) == []


def test_security_fields_round_trip_in_the_story_file():
    facts = {"GRPH-1": {"model": None, "send_backs": 0, "prd": None}}
    raw = {"cards": [{"ticket": "GRPH-1", "group": "Fixed", "title": "T", "order": 0,
                      "security": True, "security_confirmed": "abc123",
                      "security_removed_by": "amy"}]}
    story = rs.make_story("1.0.0", facts, raw)
    c = story["cards"][0]
    assert c["security"] and c["security_confirmed"] and c["security_removed_by"] == "amy"
    assert rs.validate_story(story, facts) == story


def test_model_batch_cannot_confirm_or_record_security_removal():
    """The model may add `security: true`; confirmation and removal stay a person's act."""
    from app.services import release_story_draft as rsd

    facts = {"GRPH-1": {"model": None, "send_backs": 0, "prd": None}}
    batch = [{"ticket": "GRPH-1", "title": "Fix key check"}]
    raw = {"cards": [{"ticket": "GRPH-1", "group": "Fixed", "title": "Projects are private",
                      "what_changed": "Project data is now checked.",
                      "how_it_helps": "Only members see a project.",
                      "sources": [_src("what_changed"), _src("how_it_helps")],
                      "security": True, "security_confirmed": "abc123",
                      "security_removed_by": "amy"}]}
    cards = rsd._batch_cards(raw, batch, {"GRPH-1": 0}, facts, SEC)
    card = cards[0]
    assert card.get("security") is True
    assert "security_confirmed" not in card
    assert "security_removed_by" not in card
    assert rules.approval_blockers(cards, SEC)


class _Ticket:
    def __init__(self, key="GRPH-1", severity="", tags=None):
        self.key = key
        self.title = "Fix key check"
        self.description = "Anyone could read another project's data by guessing the key."
        self.evidence = []
        self.prd_section = ""
        self.severity = severity
        self.tags = tags or []


def test_ticket_marked_by_severity_tag_or_spec_finding():
    assert rules.ticket_marked_security(_Ticket(severity="security"))
    assert rules.ticket_marked_security(_Ticket(tags=["Security"]))
    assert rules.ticket_marked_security(_Ticket(tags=["SECURITY"]))
    assert rules.ticket_marked_security(_Ticket(), {"GRPH-1"})
    assert not rules.ticket_marked_security(_Ticket(tags=["prd"]))
    texts = rules.source_texts([_Ticket(tags=["security"])])
    assert texts["GRPH-1"]["security"] is True
    texts = rules.source_texts([_Ticket()], finding_item_keys={"GRPH-1"})
    assert texts["GRPH-1"]["security"] is True
    texts = rules.source_texts([_Ticket(severity="security")])
    assert texts["GRPH-1"]["security"] is True


def test_owner_removal_lasts_and_copied_text_still_runs():
    card = rules.flag_security([_sec()], SEC)[0]
    rules.set_security(card, False, by="user:1", role="owner")
    assert "security" not in card and card["security_removed_by"] == "user:1"
    assert rules.is_security(card, SEC) is False
    rules.flag_security([card], SEC)
    assert "security" not in card
    leaked = _sec(how_it_helps="Anyone could read another project's data by guessing the key")
    rules.flag_security([leaked], SEC)
    rules.set_security(leaked, False, by="user:1", role="owner")
    assert any("problem description" in p for p in rules.check_card(leaked, SEC))
    facts = {"GRPH-1": {"model": None, "send_backs": 0, "prd": None}}
    saved = rs.save_story({"release": "1.0.0", "cards": [{**card, "group": "Fixed",
                          "title": "Projects are private", "order": 0}]}, facts, SEC)
    kept = saved["cards"][0]
    assert "security" not in kept and kept["security_removed_by"] == "user:1"
    assert rules.is_security(kept, SEC) is False
    rules.set_security(kept, True, by="amy", role="owner")
    assert kept["security"] is True and "security_removed_by" not in kept
    assert rules.is_security(kept, SEC) is True


# --- A marked card stops approval (GRPH-3760) ---------------------------------------------------
def _marked():
    return _card(group="New", title="Faster 9 times", what_changed="Search is quicker",
                 sources=[_src("what_changed")])


def test_marked_card_cannot_be_approved_and_stale_reasons_do_not_decide():
    card = _marked()
    assert rules.approval_check([card], TEXTS)
    with pytest.raises(rs.StoryInvalid):
        rules.require_approvable([card], TEXTS)
    # a stale reason on a clean card does not block; the checks run again
    clean = _card(group="New", title="Faster", what_changed="Search is quicker",
                  sources=[_src("what_changed")])
    clean["reasons"] = ["old reason"]
    assert rules.approval_check([clean], TEXTS) == []
    # a marked card with its reason stripped still blocks
    assert rules.approval_check([_marked()], TEXTS)


@pytest.mark.parametrize("how", ["edit", "remove_claim", "move"])
def test_marked_card_is_cleared_three_ways(how):
    card = rules.edit_card(_marked(), {}, TEXTS)
    assert card["reasons"]
    if how == "edit":
        rules.edit_card(card, {"title": "Faster"}, TEXTS)
    elif how == "remove_claim":
        rules.edit_card(card, {"title": "Faster", "what_changed": "", "sources": []}, TEXTS)
    else:
        rules.edit_card(card, {"group": rs.UNDER_THE_HOOD}, TEXTS)
        assert card["what_changed"] == "" and card["how_it_helps"] == ""
        assert card["sources"] == [] and card["picture"] is None
        assert card.get("try_it") is None
        assert card["title"] == "Search now takes 100 ms instead of 600 ms"
        assert rules.is_plain(card)
    assert "reasons" not in card
    assert rules.approval_check([card], TEXTS) == []


def test_under_the_hood_invented_claim_still_blocks():
    """A card filed under the hood with leftover claims is not plain: the rules still run."""
    invented = _card(group=rs.UNDER_THE_HOOD, title="Search is 90 times faster",
                     what_changed="Invented claim with 42 percent gain",
                     how_it_helps="Unsourced", sources=[])
    problems = rules.check_card(invented, TEXTS)
    assert problems
    assert rules.approval_check([invented], TEXTS)
    with pytest.raises(rs.StoryInvalid):
        rules.require_approvable([invented], TEXTS)
    titled = _card(group=rs.UNDER_THE_HOOD, title="Search is 90 times faster")
    assert any("90" in p for p in rules.check_card(titled, TEXTS))


def test_model_cannot_skip_rules_by_filing_under_the_hood():
    from app.services import release_story_draft as rsd

    facts = {"GRPH-1": {"model": None, "send_backs": 0, "prd": None}}
    batch = [{"ticket": "GRPH-1", "title": "Search now takes 100 ms instead of 600 ms"}]
    raw = {"cards": [{"ticket": "GRPH-1", "group": rs.UNDER_THE_HOOD,
                      "title": "Search is 90 times faster",
                      "what_changed": "Invented claim with 42 percent gain",
                      "how_it_helps": "", "sources": []}]}
    cards = rsd._batch_cards(raw, batch, {"GRPH-1": 0}, facts, TEXTS)
    assert cards[0].get("reasons")
    assert rules.approval_check(cards, TEXTS)


def test_edit_reruns_checks_and_new_problem_appears():
    card = rules.edit_card(_card(group="New", title="Faster", what_changed="Quicker",
                                 sources=[_src("what_changed")]), {}, TEXTS)
    assert "reasons" not in card
    rules.edit_card(card, {"title": "Faster 77 times"}, TEXTS)
    assert card["reasons"]


@pytest.mark.parametrize("change", [{"title": "Other"}, {"what_changed": "Different"},
                                    {"how_it_helps": "More"},
                                    {"picture": {"template": "stat", "values": {}}}])
def test_change_clears_security_confirmation(change):
    card = rules.flag_security([_sec()], SEC)[0]
    rules.confirm_security(card)
    assert rules.approval_blockers([card], SEC) == []
    card.update(change)
    assert rules.approval_blockers([card], SEC)
    card2 = rules.flag_security([_sec()], SEC)[0]
    rules.confirm_security(card2)
    rules.edit_card(card2, change, SEC)
    assert "security_confirmed" not in card2


def test_drafting_again_clears_confirmation():
    card = rules.flag_security([_sec()], SEC)[0]
    rules.confirm_security(card)
    raw = dict(card)
    facts = {"GRPH-1": {"model": None, "send_backs": 0, "prd": None}}
    raw.update({"group": "Fixed", "order": 0})
    assert "security_confirmed" not in rs._card(raw, facts, from_model=True)


# --- One test per rule: a draft that breaks only that rule is marked with that reason ----------
def _reasons(card, texts=TEXTS):
    [out] = rules.mark_cards([card], texts)
    return out.get("reasons") or []


def test_a_card_that_breaks_no_rule_is_not_marked():
    ok = dict(what_changed="Search takes 100 ms, measured by CI on the runner",
              sources=[_src("what_changed")])
    assert _reasons(_card(**ok)) == []


@pytest.mark.parametrize("card_kw, needle, extra", [
    (dict(how_it_helps="Quicker"), "names no source", None),
    (dict(how_it_helps="Quicker", sources=[_src("how_it_helps", "GRPH-99")]),
     "not a ticket in this release", None),
    (dict(what_changed="Now 42 pages", sources=[_src("what_changed")]), "42", "picture"),
    (dict(picture={"template": "before_after_bars", "values": {"before": 600, "after": 77}},
          sources=[_src("what_changed")]), "picture's number 77", None),
    (dict(what_changed="Takes 100 ms", sources=[_src("what_changed")]), "measured", None),
    (dict(picture={"template": "before_after_bars", "values": {"before": 600}},
          sources=[_src("what_changed")], what_changed="Faster"), "after value", None),
])
def test_each_rule_marks_a_card_that_breaks_only_that_rule(card_kw, needle, extra):
    r = _reasons(_card(**card_kw))
    assert len(r) == 1 and needle in r[0]
    if extra:
        assert extra not in r[0]


def test_try_it_out_must_point_to_a_real_page_and_a_command_is_fine():
    base = dict(what_changed="Faster", sources=[_src("what_changed")])
    r = _reasons(_card(try_it="no-such-page-anywhere", **base))
    assert len(r) == 1 and "try it out" in r[0]
    assert _reasons(_card(try_it="command: gban status", **base)) == []


def test_security_rule_marks_only_the_security_reason():
    bad = _sec(how_it_helps="Anyone could read another project's data by guessing the key")
    r = _reasons(bad, SEC)
    assert len(r) == 1 and "problem description" in r[0]


def _draft_entries(n):
    return [{"ticket": f"T-{i}", "title": f"Title {i}"} for i in range(n)]


def _draft_good(tickets):
    return {"cards": [{"ticket": t, "group": "New", "title": f"AI {t}", "what_changed": "x",
                       "how_it_helps": "y", "large": False,
                       "sources": [{"claim": "how_it_helps", "kind": "ticket", "ref": t},
                                   {"claim": "what_changed", "kind": "ticket", "ref": t}]}
                      for t in tickets]}


class _DraftClock:
    def __init__(self):
        self.t = 0.0

    def __call__(self):
        return self.t


def _tickets_in(prompt):
    import re
    return re.findall(r"<<<TICKET (\S+) ", prompt)


def _draft_facts(entries):
    return {e["ticket"]: {"model": None, "send_backs": 0, "prd": None} for e in entries}


def _assert_nine_neighbours_drafted(cards):
    for i in range(1, 10):
        assert cards[f"T-{i}"]["title"] == f"AI T-{i}"
        assert not cards[f"T-{i}"].get("reasons")
        assert cards[f"T-{i}"]["group"] == "New"


def test_draft_cards_marks_unknown_try_it_page_and_keeps_the_other_nine():
    """A model card with a page the app does not list is marked; the batch is not retried."""
    from app.services import release_story_draft as rsd

    es, calls = _draft_entries(10), []

    def ask(prompt, timeout=None):
        calls.append(1)
        r = _draft_good(_tickets_in(prompt))
        r["cards"][0]["try_it"] = "no-such-page-anywhere"
        return r

    out = rsd.draft_cards(es, _draft_facts(es), ask, clock=_DraftClock())
    assert len(calls) == 1
    assert out["state"] == "ready"
    cards = {c["ticket"]: c for c in out["cards"]}
    assert cards["T-0"]["title"] == "AI T-0"
    assert cards["T-0"]["try_it"] == "no-such-page-anywhere"
    reasons = cards["T-0"].get("reasons") or []
    assert len(reasons) == 1 and "try it out" in reasons[0]
    _assert_nine_neighbours_drafted(cards)


_RULE_CASES = [
    (dict(how_it_helps="Quicker"), TEXTS),
    (dict(how_it_helps="Quicker", sources=[_src("how_it_helps", "GRPH-99")]), TEXTS),
    (dict(what_changed="Now 42 pages", sources=[_src("what_changed")]), TEXTS),
    (dict(picture={"template": "before_after_bars", "values": {"before": 600, "after": 77}},
          sources=[_src("what_changed")]), TEXTS),
    (dict(what_changed="Takes 100 ms", sources=[_src("what_changed")]), TEXTS),
    (dict(picture={"template": "before_after_bars", "values": {"before": 600}},
          sources=[_src("what_changed")], what_changed="Faster"), TEXTS),
    (dict(try_it="/nowhere", what_changed="Faster", sources=[_src("what_changed")]), TEXTS),
]


@pytest.mark.parametrize("card_kw, texts", _RULE_CASES)
def test_moving_a_card_marked_by_one_rule_under_the_hood_clears_it(card_kw, texts):
    """Each remainder rule's mark is cleared by moving the card under the hood."""
    card = _card(group="New", title="Faster", **card_kw)
    rules.mark_cards([card], texts)
    assert card.get("reasons")
    assert rules.approval_check([card], texts)
    rules.edit_card(card, {"group": rs.UNDER_THE_HOOD}, texts)
    assert card.get("try_it") is None
    assert "reasons" not in card
    assert rules.approval_check([card], texts) == []


def test_failed_draft_plain_card_carries_no_try_it():
    """A batch that fails twice becomes a plain card with no try-it place."""
    from app.services import release_story_draft as rsd

    es = _draft_entries(1)

    def ask(prompt, timeout=None):
        raise RuntimeError("boom")

    out = rsd.draft_cards(es, _draft_facts(es), ask, clock=_DraftClock())
    assert out["state"] == "partial"
    assert out["cards"][0]["group"] == "Under the hood"
    assert out["cards"][0].get("try_it") is None


def test_draft_cards_marks_how_it_helps_with_no_source_and_keeps_the_other_nine():
    """A model card whose how-it-helps names no source is marked; neighbours stay drafted."""
    from app.services import release_story_draft as rsd

    es, calls = _draft_entries(10), []

    def ask(prompt, timeout=None):
        calls.append(1)
        r = _draft_good(_tickets_in(prompt))
        r["cards"][0]["how_it_helps"] = "Quicker"
        r["cards"][0]["sources"] = [s for s in r["cards"][0]["sources"]
                                    if s["claim"] != "how_it_helps"]
        return r

    out = rsd.draft_cards(es, _draft_facts(es), ask, clock=_DraftClock())
    assert len(calls) == 1
    assert out["state"] == "ready"
    cards = {c["ticket"]: c for c in out["cards"]}
    assert cards["T-0"]["title"] == "AI T-0"
    assert cards["T-0"]["how_it_helps"] == "Quicker"
    reasons = cards["T-0"].get("reasons") or []
    assert len(reasons) == 1 and "names no source" in reasons[0]
    _assert_nine_neighbours_drafted(cards)
