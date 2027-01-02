"""The harness roster is the list gbfleet starts and the list gban reports (GRPH-2760).

gban cannot import this package (PRD-22 D-e), so the check that the two copies are the
same list lives here: it reads the JSON gban ships. A fleet adapter missing from `ROSTER`,
or a JSON copy that is not that tuple, fails.
"""
from __future__ import annotations

import json
from pathlib import Path

from gbfleet.adapters import ADAPTERS
from gbfleet.cli import main
from gbfleet.harnesses import ROSTER, document, entries

ROOT = Path(__file__).resolve().parents[2]
SHIPPED = ROOT / "cli" / "src" / "gban" / "harness_roster.json"


def test_every_fleet_adapter_is_on_the_roster_and_nowhere_else():
    """Deleting an adapter from `ROSTER`, or adding one `ADAPTERS` does not start, fails."""
    assert [e.name for e in ROSTER] == list(ADAPTERS)
    for entry in ROSTER:
        assert entry.binary == ADAPTERS[entry.name].binary
        assert entry.display_name and entry.vendor and entry.install and entry.sign_in


def test_gban_ships_the_same_list():
    body = json.loads(SHIPPED.read_text(encoding="utf-8"))
    assert body["harnesses"] == entries()


def test_json_command_is_the_document(capsys):
    """What `gbfleet harnesses --json` prints is the roster, not merely whatever
    `document()` returns. A command that drops a harness while `document()` drops
    the same one would still match, and gban would report the shorter list."""
    assert main(["harnesses", "--json"]) == 0
    got = json.loads(capsys.readouterr().out)
    assert got["harnesses"] == entries()
    assert got == document()


def test_text_command_names_every_adapter(capsys):
    assert main(["harnesses"]) == 0
    text = capsys.readouterr().out
    for entry in ROSTER:
        assert entry.name in text and entry.binary in text and entry.install in text
