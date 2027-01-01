"""Acceptance and sabotage lines describe tests, not deployed work (GRPH-1394)."""
from app.services import reach as reach_svc

SABOTAGE = (
    "Sabotage: mark the key row inactive in the fixture and rotate the production key; "
    "the test must fail."
)
FRAMING = "Change the production credential and rotate the production key today."


def test_sabotage_line_inside_acceptance_does_not_fire():
    text = f"Ordinary framing.\n\n## Acceptance\n- Works.\n- {SABOTAGE}\n"
    assert reach_svc.signals(text) == []


def test_bare_sabotage_line_does_not_fire():
    assert reach_svc.signals(f"Intro.\n{SABOTAGE}\n") == []


def test_framing_credential_wording_still_fires():
    assert reach_svc.signals(f"{FRAMING}\n\n## Acceptance\n- Works.\n")


def test_framing_after_acceptance_section_still_fires():
    text = f"## Acceptance\n- Works.\n\n## Notes\n{FRAMING}\n"
    assert reach_svc.signals(text)


def test_credential_wording_in_acceptance_does_not_fire():
    assert reach_svc.signals(f"## Acceptance\n- {FRAMING}\n") == []


def test_non_acceptance_heading_with_credential_wording_still_fires():
    # A heading is framing: it sets the section, but it is still read (bounce on GRPH-1394).
    rules = {s["rule"] for s in reach_svc.signals("## Rotate the production key today\nBody.\n")}
    assert rules


def test_heading_after_acceptance_with_credential_wording_fires():
    text = f"## Acceptance\n- Works.\n\n## {FRAMING}\n"
    assert reach_svc.signals(text)


QUOTED = 'It was refused because an acceptance line read "Sabotage: revoke the key and ③ leaves ✓", which matched.'


def test_quoted_sabotage_line_in_framing_does_not_fire():
    assert reach_svc.signals(QUOTED) == []


def test_quoted_sabotage_does_not_hide_real_framing_on_same_line():
    text = 'Line read "Sabotage: revoke the key" so now rotate the production key today.'
    assert reach_svc.signals(text)


def test_unquoted_framing_still_fires_after_quoted_scrub():
    assert reach_svc.signals(f"{QUOTED}\n{FRAMING}\n")
