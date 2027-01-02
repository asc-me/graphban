"""GRPH-3054: the outside-review setup doc names the tier `request_review` is actually in.

A key without that tier does not list the tool, so a doc that names the wrong tier sends an
outside builder off to mint a key whose agent never learns `request_review` exists.
"""
import re
from pathlib import Path

from app.services.tool_tiers import TOOL_TIERS

ROOT = Path(__file__).resolve().parents[2]
DOCS = ROOT / "docs"
PANEL = ROOT / "web" / "src" / "features" / "settings" / "ApiKeysPanel.tsx"


def test_doc_exists_and_is_listed():
    assert (DOCS / "outside-review.md").is_file()
    assert "(outside-review.md)" in (DOCS / "README.md").read_text(encoding="utf-8")


def test_doc_names_the_request_review_tier():
    tier = TOOL_TIERS["request_review"]
    text = (DOCS / "outside-review.md").read_text(encoding="utf-8")
    assert f'"tool_tiers": ["{tier}"]' in text
    assert f"opt-in tool tier, **`{tier}`**" in text


def test_doc_names_the_button_the_ui_shows_for_that_tier():
    """The mint form labels a tier with its own word, not the tier id, and offers tiers on
    the agent key form only. A doc that says to press a `misc` button names nothing a
    builder can find (the bounce on GRPH-3054)."""
    tier = TOOL_TIERS["request_review"]
    panel = PANEL.read_text(encoding="utf-8")
    label = re.search(rf'\["{tier}", "([^"]+)",', panel)
    assert label, f"ApiKeysPanel.tsx no longer lists the {tier} tier"
    assert ">Extra tool tiers<" in panel and 'title: "Agent key"' in panel
    text = (DOCS / "outside-review.md").read_text(encoding="utf-8")
    assert f"turn on **{label.group(1)}**" in text
    assert "**Agent key** form" in text and "**Extra tool tiers**" in text
    assert f"**{tier}** tier button" not in text
