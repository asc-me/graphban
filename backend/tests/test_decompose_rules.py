"""Each decompose rule fails on one proposal and passes on one that keeps it.

GRPH-2769. The checks live in ``decompose_rules``. A unit test feeds the check
the proposal; ``check_rules`` is the caller the corpus uses, so a miss there
fails even when the check itself is right.

Sabotage: stop ``check_rules`` from calling ``check_defined_name``. The
backticked-state test on ``check_rules`` fails and the direct check stays green.
"""
import json

import pytest

from tests.decompose_rules import (
    check_backend_layer,
    check_cli_layer,
    check_corpus_file,
    check_cycle_cut,
    check_defined_name,
    check_frontend_layer,
    check_own_acceptance,
    check_rules,
    check_thin,
    exceptions_path,
    load_listed,
    own_acceptance_bullets,
)

_PAGE = "The web page"
_FRONTEND = ["The page shows the roster. A frontend test pins it."]
_WEB = ["web/src/features/Page.tsx", "web/src/features/Page.test.tsx"]


def _proposal(section, **overrides):
    proposal = {
        "section": section,
        "acceptance": [],
        "touchpoints": ["backend/app/a.py", "backend/app/b.py"],
        "thin": "",
        "depends_on": [],
    }
    proposal.update(overrides)
    return proposal


def _result(*proposals, ui_items=None, link_cycles=None, thin=None):
    result = {
        "proposals": list(proposals),
        "ui_items": [] if ui_items is None else ui_items,
        "link_cycles": [] if link_cycles is None else link_cycles,
    }
    if thin is not None:
        result["thin"] = thin
    return result


def _rules_of(findings, rule, section=None):
    return [
        f for f in findings
        if f.rule == rule and (section is None or f.section == section)
    ]


def test_rule_1_a_frontend_section_without_web_and_with_cli_breaks():
    """All-frontend acceptance, a cli path, and no ui_items row. All three miss.

    Sabotage: drop one of the three appends in ``check_frontend_layer``. The
    matching phrase below fails.
    """
    proposal = _proposal(
        _PAGE, acceptance=_FRONTEND, touchpoints=["cli/src/gban/cli.py", "cli/src/gban/doctor.py"])
    findings = check_frontend_layer(proposal, _result(proposal))
    details = " ".join(f.detail for f in findings)
    assert _rules_of(findings, "1", _PAGE)
    assert "no touchpoint is under web/" in details
    assert "a touchpoint is under cli/" in details
    assert "not listed in ui_items" in details


def test_rule_1_the_same_section_with_web_and_a_ui_item_keeps():
    """The web paths sit on a sub-item. The section list still counts them."""
    proposal = _proposal(
        _PAGE, acceptance=_FRONTEND, touchpoints=[],
        sub_items=[{"heading": "Page", "touchpoints": list(_WEB)}])
    result = _result(proposal, ui_items=[{"section": _PAGE, "same_item": True}])
    assert check_frontend_layer(proposal, result) == []
    assert check_rules("", result) == []


def test_rule_1_missing_acceptance_is_not_a_clean_pass():
    """No ``acceptance`` key is unread, not 'this section names no frontend test'."""
    proposal = _proposal(_PAGE)
    del proposal["acceptance"]
    findings = check_frontend_layer(proposal, _result(proposal))
    assert findings[0].rule == "unread"
    assert "acceptance is absent" in findings[0].detail


def test_rule_2_an_api_a_stored_field_or_a_migration_without_backend_breaks():
    """Each trigger is its own proposal. Dropping one pattern leaves its assert red."""
    clauses = [
        "The state is returned by the machines API. A backend test pins it.",
        "The `status` field is stored on the item. A backend test pins it.",
        "A migration adds the column. A backend test pins it.",
    ]
    for acceptance in clauses:
        proposal = _proposal(
            "Store", acceptance=[acceptance], touchpoints=["web/src/features/Page.tsx", "web/src/x.tsx"])
        findings = check_backend_layer(proposal, _result(proposal))
        assert len(findings) == 1 and findings[0].rule == "2", findings
        assert "no touchpoint is under backend/" in findings[0].detail


def test_rule_2_the_same_section_with_a_backend_touchpoint_keeps():
    proposal = _proposal(
        "Store",
        acceptance=["The state is returned by the machines API. A backend test pins it."],
        touchpoints=["backend/app/services/machines.py", "backend/app/models/__init__.py"],
    )
    assert check_backend_layer(proposal, _result(proposal)) == []


def test_rule_2_a_section_that_names_none_of_them_needs_no_backend_path():
    """A page clause is not an API. Requiring backend/ for every section fails here."""
    proposal = _proposal(_PAGE, acceptance=_FRONTEND, touchpoints=list(_WEB))
    assert check_backend_layer(proposal, _result(proposal)) == []


def test_rule_3_a_cli_command_without_a_cli_path_breaks():
    proposal = _proposal(
        "Terminal list",
        acceptance=["`gban harness list` prints one line per harness. A test pins it."],
        touchpoints=["backend/app/services/machines.py", "backend/app/routers/machines.py"],
    )
    findings = check_cli_layer(proposal, _result(proposal))
    assert len(findings) == 1
    assert findings[0].rule == "3"
    assert "`gban harness list`" in findings[0].detail


def test_rule_3_the_same_section_with_a_cli_path_keeps():
    proposal = _proposal(
        "Terminal list",
        acceptance=["`gban harness list` prints one line per harness. A test pins it."],
        touchpoints=["cli/src/gban/harness.py", "cli/src/gban/cli.py"],
    )
    assert check_cli_layer(proposal, _result(proposal)) == []


def test_rule_3_a_frontend_page_that_quotes_a_command_does_not_demand_cli():
    """Rule 1 forbids the cli/ path. The command is what the page tells a person to run.

    Sabotage: delete the ``_all_frontend`` return in ``check_cli_layer``. This fails.
    """
    proposal = _proposal(
        _PAGE,
        acceptance=["An empty page names `gban setup` and `gban doctor`. A frontend test pins it."],
        touchpoints=list(_WEB),
    )
    assert check_cli_layer(proposal, _result(proposal, ui_items=[{"section": _PAGE}])) == []


_STATE = (
    "## Roster\n\n"
    "The report carries `installed` true or false and reports state `not_installed`.\n\n"
    "## Later\n\n"
    "It reads `not_installed` before it starts.\n"
)


def test_rule_4_a_backticked_state_without_the_dependency_breaks():
    proposal = _proposal("Later", acceptance=["It reads `not_installed`."])
    findings = check_defined_name(proposal, _STATE)
    assert len(findings) == 1
    assert findings[0].rule == "4" and findings[0].section == "Later"
    assert "not_installed" in findings[0].detail
    assert '"Roster"' in findings[0].detail


def test_rule_4_the_same_proposal_with_the_dependency_keeps():
    proposal = _proposal(
        "Later", acceptance=["It reads `not_installed`."],
        depends_on=[{"section": "Roster", "why": "state"}])
    assert check_defined_name(proposal, _STATE) == []


def test_rule_4_an_extra_link_does_not_fail():
    """A shared-file edge decompose adds is not a missing backtick (GRPH-2730)."""
    proposal = _proposal(
        "Later", acceptance=["It reads `not_installed`."],
        depends_on=[{"section": "Roster", "why": "state"},
                    {"section": "Shared files", "why": "same path"}])
    assert check_defined_name(proposal, _STATE) == []


def test_rule_4_a_reference_without_backticks_is_not_flagged():
    body = (
        "## Roster\n\nThe report carries `installed` true or false.\n\n"
        "## Later\n\nIt reads installed before it starts.\n"
    )
    proposal = _proposal("Later", acceptance=["It reads installed before it starts."])
    assert check_defined_name(proposal, body) == []


def test_rule_4_a_backticked_record_without_the_dependency_breaks():
    body = (
        "## Store\n\nAn `import run` is a record.\n\n"
        "## Drain\n\nThe drain files an `import run`.\n"
    )
    proposal = _proposal("Drain", acceptance=["The drain files an `import run`."])
    findings = check_defined_name(proposal, body)
    assert len(findings) == 1
    assert "import run" in findings[0].detail and '"Store"' in findings[0].detail
    proposal["depends_on"] = [{"section": "Store", "why": "record"}]
    assert check_defined_name(proposal, body) == []


def test_rule_4_an_expected_link_the_text_cannot_show_is_required():
    """No backticks. The corpus lists the link. Missing fails; present keeps."""
    body = "## Roster\n\nThe roster.\n\n## Later\n\nIt uses the roster.\n"
    link = [{"section": "Later", "depends_on": "Roster", "reason": "prose names the roster"}]
    proposal = _proposal("Later", acceptance=["It uses the roster."])
    findings = check_defined_name(proposal, body, expected_links=link)
    assert len(findings) == 1 and findings[0].rule == "4"
    assert "prose names the roster" in findings[0].detail
    proposal["depends_on"] = [{"section": "Roster", "why": "expected"}]
    assert check_defined_name(proposal, body, expected_links=link) == []


def test_rule_5_one_touchpoint_without_thin_breaks():
    proposal = _proposal(
        "Login", acceptance=["Login prints the account."],
        touchpoints=["cli/src/gban/cli.py"], thin="")
    findings = check_thin(proposal, _result(proposal))
    assert len(findings) == 1 and findings[0].rule == "5"
    assert "cli/src/gban/cli.py" in findings[0].detail
    assert "thin is not set" in findings[0].detail


def test_rule_5_the_same_section_flagged_thin_keeps():
    """The flag on the proposal, and the same flag only on the result list, both count."""
    proposal = _proposal(
        "Login", acceptance=["Login prints the account."],
        touchpoints=["cli/src/gban/cli.py"], thin="only one command file")
    assert check_thin(proposal, _result(proposal)) == []
    proposal["thin"] = ""
    listed = [{"section": "Login", "why": "only one command file"}]
    assert check_thin(proposal, _result(proposal, thin=listed)) == []


def test_rule_5_two_touchpoints_need_no_thin_flag():
    """One touchpoint is not itself a failure. Two paths with thin left empty keep."""
    proposal = _proposal(
        "Login", acceptance=["Login prints the account."],
        touchpoints=["cli/src/gban/cli.py", "cli/src/gban/login.py"], thin="")
    assert check_thin(proposal, _result(proposal)) == []


def test_rule_5_the_same_path_on_a_piece_is_still_one():
    """A sub-item that repeats the only path does not make a second touchpoint."""
    proposal = _proposal(
        "Login", acceptance=["Login prints the account."],
        touchpoints=["cli/src/gban/cli.py"], thin="",
        sub_items=[{"touchpoints": ["cli/src/gban/cli.py"]}])
    assert check_thin(proposal, _result(proposal))[0].rule == "5"


def test_rule_6_a_cut_that_names_nothing_breaks():
    """``kept`` missing a name, and a null kept whose reason never says none was kept."""
    silent = {"cycle": ["A", "B", "A"], "cut": {"section": "A", "depends_on": "B"},
              "kept": None, "reason": "the edge pointing forward was cut"}
    nameless = {"cycle": ["A", "B", "A"], "cut": {"section": "A", "depends_on": "B"},
                "kept": {"section": "B"}, "reason": "cut"}
    for row in (silent, nameless):
        findings = check_cycle_cut(_result(link_cycles=[row]))
        assert len(findings) == 1 and findings[0].rule == "6", findings
        assert "names no kept link" in findings[0].detail
        assert findings[0].section == "A"


def test_rule_6_a_cut_that_names_the_kept_link_or_says_none_was_kept():
    named = {"cycle": ["A", "B", "A"], "cut": {"section": "A", "depends_on": "B"},
             "kept": {"section": "B", "depends_on": "A", "why": "stayed", "matched": "A"},
             "reason": 'kept "B" depends on "A" instead'}
    none = {"cycle": ["B", "C", "B"], "cut": {"section": "B", "depends_on": "C"},
            "kept": None, "reason": "none was kept in its place"}
    assert check_cycle_cut(_result(link_cycles=[named, none])) == []
    assert check_cycle_cut(_result()) == []


def test_rule_6_a_missing_link_cycles_key_is_not_a_clean_pass():
    result = _result()
    del result["link_cycles"]
    findings = check_cycle_cut(result)
    assert findings[0].rule == "6"
    assert "link_cycles is absent" in findings[0].detail


_OWN_LIST = """\
## Problem

Work arrives from other systems.

## GitLab

The GitLab connector is a service account on the top-level group.

### Acceptance

- A granted project the service account cannot see is `unreachable`.
- [ ] The token expiry is visible. {needs: gh}
- Rotation requires the current fingerprint.

## Acceptance criteria

- GitLab tokens expire within one hour.
"""
_OWN_BULLETS = [
    "A granted project the service account cannot see is `unreachable`.",
    "The token expiry is visible.",
    "Rotation requires the current fingerprint.",
]
_ROUTED = "GitLab tokens expire within one hour."


def test_rule_7_a_section_whose_own_list_is_not_on_acceptance_breaks():
    """GRPH-2809. GitLab has three bullets of its own and was sized on the routed clause only.

    Sabotage: in ``decompose``, replace ``own_acceptance_split(body)`` with
    ``([], body)``. The proposal then looks like this one, and the corpus fails
    on rule 7 once it holds a PRD written this way (GRPH-P136).
    """
    proposal = _proposal("GitLab", acceptance=[_ROUTED])
    findings = check_own_acceptance(proposal, _OWN_LIST)
    assert len(findings) == 1 and findings[0].rule == "7", findings
    assert "3 bullet(s) and 3 of them are not on acceptance" in findings[0].detail
    assert "A granted project" in findings[0].detail
    # check_rules is the caller the corpus uses.
    assert _rules_of(check_rules(_OWN_LIST, _result(proposal)), "7", "GitLab")
    empty = _proposal("GitLab", acceptance=[])
    assert _rules_of(check_rules(_OWN_LIST, _result(empty)), "7", "GitLab")


def test_rule_7_the_same_section_carrying_its_own_list_keeps():
    proposal = _proposal("GitLab", acceptance=[_ROUTED, *_OWN_BULLETS])
    assert check_own_acceptance(proposal, _OWN_LIST) == []
    assert check_rules(_OWN_LIST, _result(proposal)) == []


def test_rule_7_one_bullet_left_out_is_named():
    proposal = _proposal("GitLab", acceptance=[_ROUTED, *_OWN_BULLETS[:2]])
    findings = check_own_acceptance(proposal, _OWN_LIST)
    assert len(findings) == 1
    assert "1 of them are not on acceptance" in findings[0].detail
    assert "Rotation requires the current fingerprint." in findings[0].detail


def test_rule_7_a_bullet_a_routed_clause_restates_is_not_counted_twice():
    """The routed clause is carried and says the bullet. Demanding the bullet too fails here."""
    routed = "GitLab: Rotation requires the current fingerprint."
    proposal = _proposal("GitLab", acceptance=[routed, *_OWN_BULLETS[:2]])
    assert check_own_acceptance(proposal, _OWN_LIST) == []
    reworded = "Rotation of the token requires the current fingerprint."
    proposal = _proposal("GitLab", acceptance=[reworded, *_OWN_BULLETS[:2]])
    assert check_own_acceptance(proposal, _OWN_LIST) == []


def test_rule_7_a_section_with_no_list_of_its_own_has_nothing_to_check():
    """Problem has no acceptance sub-heading. The PRD-level list is not its own list."""
    proposal = _proposal("Problem", acceptance=[])
    assert check_own_acceptance(proposal, _OWN_LIST) == []
    del proposal["acceptance"]
    assert check_own_acceptance(proposal, _OWN_LIST) == []


def test_rule_7_missing_acceptance_is_not_a_clean_pass():
    proposal = _proposal("GitLab")
    del proposal["acceptance"]
    findings = check_own_acceptance(proposal, _OWN_LIST)
    assert findings[0].rule == "unread"
    assert "acceptance is absent" in findings[0].detail


def test_rule_7_a_split_that_drops_a_bullet_breaks():
    """Carried on the section and on no piece, and not listed unplaced: the split lost it."""
    pieces = [
        {"heading": "Reach", "acceptance": [_OWN_BULLETS[0]], "touchpoints": []},
        {"heading": "Expiry", "clauses": [_OWN_BULLETS[1]], "touchpoints": []},
    ]
    proposal = _proposal(
        "GitLab", acceptance=[_ROUTED, *_OWN_BULLETS], sub_items=pieces, unplaced_clauses=[])
    findings = check_own_acceptance(proposal, _OWN_LIST)
    assert len(findings) == 1 and findings[0].rule == "7", findings
    assert "on no piece and not in unplaced_clauses" in findings[0].detail
    assert "Rotation requires the current fingerprint." in findings[0].detail

    proposal["unplaced_clauses"] = [_OWN_BULLETS[2]]
    assert check_own_acceptance(proposal, _OWN_LIST) == []
    proposal["unplaced_clauses"] = []
    pieces[1]["clauses"] = _OWN_BULLETS[1:]
    assert check_own_acceptance(proposal, _OWN_LIST) == []


def test_own_acceptance_bullets_reads_only_the_sub_heading_list():
    """A fenced example, a later sub-heading and the next section are not the list."""
    text = (
        "Lead text.\n\n- a bullet in the prose\n\n"
        "### Acceptance (D3)\n\n"
        "- **Sabotage:** break it and a test fails.\n"
        "  - a nested check\n"
        "1. a numbered clause\n\n"
        "```\n### Acceptance\n- not a clause\n```\n\n"
        "### Notes\n\n- not a clause either\n"
    )
    assert own_acceptance_bullets(text) == [
        "**Sabotage:** break it and a test fails.",
        "a nested check",
        "a numbered clause",
    ]
    assert own_acceptance_bullets("## Acceptance\n\n- a `##` heading is a section\n") == []
    assert own_acceptance_bullets("no list here") == []


def test_rule_7_takes_a_listed_exception_by_number_and_by_name():
    proposal = _proposal("GitLab", acceptance=[_ROUTED])
    for rule in ("7", "own_acceptance"):
        assert check_rules(_OWN_LIST, _result(proposal), exceptions=[
            {"section": "GitLab", "rule": rule, "reason": "listed until the list is read"},
        ]) == []


def test_check_rules_applies_the_backticked_state_check():
    """The caller, not only the check. Skipping the call leaves this red.

    Sabotage: do not call ``check_defined_name`` from ``check_rules``.
    """
    proposal = _proposal("Later", acceptance=["It reads `not_installed`."])
    findings = check_rules(_STATE, _result(proposal))
    assert _rules_of(findings, "4", "Later"), findings
    assert "not_installed" in findings[0].detail


def test_a_result_with_no_proposals_key_is_not_a_clean_pass():
    findings = check_rules("", {"link_cycles": []})
    assert len(findings) == 1 and findings[0].rule == "unread"
    assert "proposals is absent" in findings[0].detail


def test_a_listed_exception_is_skipped_until_it_stops_firing():
    """The skip is not a warning. Once the proposal keeps the rule, CI names the exception."""
    broken = _proposal(
        _PAGE, acceptance=_FRONTEND,
        touchpoints=["cli/src/gban/cli.py", "cli/src/gban/doctor.py"])
    exception = [{"section": _PAGE, "rule": "frontend_layer",
                  "reason": "the page is a static mock"}]
    skipped = check_rules("", _result(broken), exceptions=exception)
    assert _rules_of(skipped, "1") == []
    assert _rules_of(skipped, "stale_exception") == []
    # Rule 5 does not fire: two cli paths. The exception covered rule 1 only.
    assert skipped == []

    kept = _proposal(_PAGE, acceptance=_FRONTEND, touchpoints=list(_WEB))
    stale = check_rules(
        "", _result(kept, ui_items=[{"section": _PAGE}]), exceptions=exception)
    assert len(stale) == 1 and stale[0].rule == "stale_exception"
    assert stale[0].section == _PAGE
    assert "static mock" in stale[0].detail
    assert "remove it" in stale[0].detail
    assert "rule 1 (frontend_layer)" in str(stale[0])


def test_a_corpus_file_lists_exceptions_beside_it_and_in_a_comment(tmp_path):
    """A missing sidecar was looked for. A file that does not parse is not an empty list."""
    prd = tmp_path / "GRPH-P9.md"
    prd.write_text("## Page\n\nThe page.\n")
    exceptions_path(prd).write_text(json.dumps({
        "exceptions": [{"section": "Page", "rule": "1", "reason": "mock"}],
        "expected_links": [{
            "section": "Page", "depends_on": "Roster", "reason": "prose only",
        }],
    }))
    loaded = load_listed(prd)
    assert loaded["looked"] is True
    assert loaded["exceptions"] == [{"section": "Page", "rule": "1", "reason": "mock"}]
    assert loaded["expected_links"][0]["depends_on"] == "Roster"

    other = tmp_path / "GRPH-P8.md"
    other.write_text("## Page\n\n")
    assert load_listed(other) == {"exceptions": [], "expected_links": [], "looked": True}

    commented = tmp_path / "GRPH-P7.md"
    commented.write_text(
        "<!-- decompose-rules\n"
        '{"exceptions": [{"section": "Page", "rule": "frontend_layer", "reason": "mock"}]}\n'
        "-->\n## Page\n\nThe page.\n"
    )
    assert load_listed(commented)["exceptions"][0]["rule"] == "1"

    broken = _proposal(
        "Page", acceptance=_FRONTEND, touchpoints=["cli/src/a.py", "cli/src/b.py"],
        depends_on=[{"section": "Roster", "why": "expected"}])
    assert check_corpus_file(prd, _result(broken)) == []
    fixed = _proposal("Page", acceptance=_FRONTEND, touchpoints=list(_WEB))
    stale = check_corpus_file(
        prd, _result(fixed, ui_items=[{"section": "Page"}]))
    # The sidecar also expects a link to Roster, which this proposal does not have,
    # and the exception for rule 1 no longer fires.
    rules = {f.rule for f in stale}
    assert "stale_exception" in rules
    assert "4" in rules

    bad = tmp_path / "GRPH-P1.md"
    bad.write_text("## A\n\n")
    exceptions_path(bad).write_text("{")
    with pytest.raises(ValueError):
        load_listed(bad)


def test_an_exception_with_no_reason_is_refused():
    """A reason-less row could swallow a finding. It is not applied."""
    proposal = _proposal("Later", acceptance=["It reads `not_installed`."])
    with pytest.raises(ValueError, match="reason"):
        check_rules(_STATE, _result(proposal), exceptions=[
            {"section": "Later", "rule": "4"},
        ])
