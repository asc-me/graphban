"""GRPH-3054: the outside-review setup doc names the tier `request_review` is actually in.

A key without that tier does not list the tool, so a doc that names the wrong tier sends an
outside builder off to mint a key whose agent never learns `request_review` exists.
"""
from pathlib import Path

from app.services.tool_tiers import TOOL_TIERS

DOCS = Path(__file__).resolve().parents[2] / "docs"


def test_doc_exists_and_is_listed():
    assert (DOCS / "outside-review.md").is_file()
    assert "(outside-review.md)" in (DOCS / "README.md").read_text(encoding="utf-8")


def test_doc_names_the_request_review_tier():
    tier = TOOL_TIERS["request_review"]
    text = (DOCS / "outside-review.md").read_text(encoding="utf-8")
    assert f'"tool_tiers": ["{tier}"]' in text
    assert f"opt-in tool tier, **`{tier}`**" in text
