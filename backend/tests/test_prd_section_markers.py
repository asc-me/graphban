"""A section marker quoted in code is an example, not a declaration (GRPH-3663)."""
from __future__ import annotations

import pytest

from app.services.prds import classify_section
from tests.decompose_call import decompose

INLINE = "HTML comments such as `<!-- framing -->` are not shown."
FENCED = "An example:\n\n```markdown\n<!-- framing -->\n```"


@pytest.mark.parametrize("mention", [INLINE, FENCED], ids=["inline", "fenced"])
def test_a_quoted_framing_marker_leaves_the_section_buildable(client, auth, mention):
    prd = client.post("/api/prds", json={
        "title": "Reader",
        "body": f"# Reader\n\n## The reading page\n\n<!-- buildable -->\n\n{mention}\n",
    }, headers=auth).json()

    dry = decompose(client, auth, prd["id"])
    assert [p["section"] for p in dry["proposals"]] == ["The reading page"]

    cov = client.get(f"/api/prds/{prd['id']}/coverage", headers=auth).json()
    assert cov["implementable_sections"] == 1
    assert cov["gaps"] == ["The reading page"]


@pytest.mark.parametrize("mention", [INLINE, FENCED], ids=["inline", "fenced"])
def test_a_quoted_framing_marker_does_not_count_without_a_real_one(mention):
    assert classify_section("The reading page", mention)[0] is True


@pytest.mark.parametrize("mention", [
    "Never write `<!-- buildable -->` here.",
    "```\n<!-- buildable -->\n```",
], ids=["inline", "fenced"])
@pytest.mark.parametrize("framing_first", [True, False], ids=["marker-first", "quote-first"])
def test_a_real_framing_marker_survives_a_quoted_buildable_one(mention, framing_first):
    parts = ["<!-- framing -->", mention]
    body = "\n\n".join(parts if framing_first else parts[::-1])
    assert classify_section("Anything", body) == (False, "marked <!-- framing -->")


@pytest.mark.parametrize("first, second, buildable", [
    ("buildable", "framing", True),
    ("framing", "buildable", False),
])
def test_the_first_real_marker_wins(first, second, buildable):
    body = f"<!-- {first} -->\n\nprose\n\n<!-- {second} -->"
    assert classify_section("Anything", body)[0] is buildable


@pytest.mark.parametrize("body", [
    "a stray ` backtick\n<!-- framing -->\nand another ` one",
    "a stray ` backtick\n\n<!-- framing -->\n\nand another ` one",
    "an escaped \\` then <!-- framing --> then `",
    "```not a fence``` but a span\n<!-- framing -->",
    "<!-- framing --> `code`",
    "````\n```\n````\n<!-- framing -->",
], ids=["next-line", "paragraphs", "escaped", "triple-span", "before-span", "nested-fence"])
def test_a_real_marker_near_code_still_counts(body):
    assert classify_section("Anything", body)[0] is False


@pytest.mark.parametrize("body", [
    "``a ` <!-- framing --> ``",
    "a span `over\ntwo <!-- framing --> lines`",
    "- item\n\n  ```\n  <!-- framing -->\n  ```",
    "~~~\n<!-- framing -->\n~~~",
    "````\n```\n<!-- framing -->\n````",
], ids=["double-tick", "two-lines", "indented-fence", "tilde", "longer-fence"])
def test_other_shapes_of_code_are_ignored(body):
    assert classify_section("Anything", body)[0] is True
