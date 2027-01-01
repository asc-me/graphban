"""A section marker quoted in code is an example, not a declaration (GRPH-3663)."""
from __future__ import annotations

import pytest

from app.services.prds import classify_section
from tests.decompose_call import decompose

INLINE = "HTML comments such as `<!-- framing -->` are not shown."
FENCED = "An example:\n\n```markdown\n<!-- framing -->\n```"
# A fence whose every line is quoted, and a span whose closer shares the marker's line.
QUOTED_FENCE = "> ```markdown\n> <!-- framing -->\n> ```"
SPLIT_SPAN = "Example `a\n<!-- framing -->`"
# A fence that opens on a list item, behind the item's own marker.
LIST_FENCE = "- ```markdown\n  <!-- framing -->\n  ```"
NUMBERED_FENCE = "1. ```markdown\n   <!-- framing -->\n   ```"
QUOTED_LIST_FENCE = "> - ```markdown\n>   <!-- framing -->\n>   ```"
LIST_QUOTED_FENCE = "- > ```markdown\n  > <!-- framing -->\n  > ```"
# A span that runs across the lines of one quoted paragraph.
QUOTED_SPAN = "> a span `over\n> two <!-- framing --> lines`"
QUOTED = [INLINE, FENCED, QUOTED_FENCE, SPLIT_SPAN, LIST_FENCE, NUMBERED_FENCE,
          QUOTED_LIST_FENCE, LIST_QUOTED_FENCE, QUOTED_SPAN]
QUOTED_IDS = ["inline", "fenced", "quoted-fence", "split-span", "list-fence",
              "numbered-fence", "quoted-list-fence", "list-quoted-fence", "quoted-span"]


@pytest.mark.parametrize("mention", QUOTED, ids=QUOTED_IDS)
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


@pytest.mark.parametrize("mention", QUOTED, ids=QUOTED_IDS)
def test_a_quoted_framing_marker_does_not_count_without_a_real_one(mention):
    assert classify_section("The reading page", mention)[0] is True


@pytest.mark.parametrize("mention", QUOTED, ids=QUOTED_IDS)
def test_a_quoted_framing_marker_alone_still_proposes_the_section(client, auth, mention):
    """The quoted marker is the whole body. A real `<!-- buildable -->` above it would
    hide a false framing read, because the first marker wins."""
    prd = client.post("/api/prds", json={
        "title": "Reader",
        "body": f"# Reader\n\n## The reading page\n\n{mention}\n",
    }, headers=auth).json()

    dry = decompose(client, auth, prd["id"])
    assert [p["section"] for p in dry["proposals"]] == ["The reading page"]

    cov = client.get(f"/api/prds/{prd['id']}/coverage", headers=auth).json()
    assert cov["implementable_sections"] == 1
    assert cov["gaps"] == ["The reading page"]


@pytest.mark.parametrize(
    "mention", [mention.replace("framing", "buildable") for mention in QUOTED], ids=QUOTED_IDS)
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
    "> <!-- framing -->",
    "Example `a\n` <!-- framing -->",
    "Example `a\n<!-- buildable -->` <!-- framing -->",
    "- <!-- framing -->",
    "1. <!-- framing -->",
    "> - <!-- framing -->",
    "- point\n\n    <!-- framing -->",
    "- ```\n  code\n  ```\n<!-- framing -->",
    "- ```\n  code\n  ```\n- <!-- framing -->",
    "- a stray ` backtick\n- <!-- framing -->\n- and another ` one",
    "> a stray ` backtick\n> <!-- framing -->\n> and another ` one",
    "> a stray ` backtick\n\n<!-- framing --> and another ` one",
    "> ```\n> code\n\n<!-- framing -->\n\n```\ncode\n```",
    "-```\n<!-- framing -->\n```",
], ids=["next-line", "paragraphs", "escaped", "triple-span", "before-span", "nested-fence",
        "blockquote", "closer-then-marker", "marker-after-closer", "list-item",
        "numbered-item", "quoted-list-item", "indented-under-an-item", "after-a-list-fence",
        "item-after-a-list-fence", "stray-ticks-in-other-items", "quoted-next-line",
        "stray-tick-in-a-quote-above", "after-an-unclosed-quoted-fence",
        "no-space-is-no-list-item"])
def test_a_real_marker_near_code_still_counts(body):
    assert classify_section("Anything", body)[0] is False


@pytest.mark.parametrize("body", [
    "``a ` <!-- framing --> ``",
    "a span `over\ntwo <!-- framing --> lines`",
    "- item\n\n  ```\n  <!-- framing -->\n  ```",
    "~~~\n<!-- framing -->\n~~~",
    "````\n```\n<!-- framing -->\n````",
    "> ```markdown\n> <!-- framing -->\n> ```",
    "Example `a\n<!-- framing -->`",
    "> ~~~\n> <!-- framing -->\n> ~~~",
    ">   ```\n>   <!-- framing -->\n>   ```",
    "- ```markdown\n  <!-- framing -->\n  ```",
    "* ~~~\n  <!-- framing -->\n  ~~~",
    "+ ```\n  <!-- framing -->\n  ```",
    "1) ```\n   <!-- framing -->\n   ```",
    "10. ```\n    <!-- framing -->\n    ```",
    "- item\n  - ```\n    <!-- framing -->\n    ```",
    "- - ```\n    <!-- framing -->\n    ```",
    "> > ```\n> > <!-- framing -->\n> > ```",
    ">> - ```\n>>   <!-- framing -->\n>>   ```",
    "- ```\n<!-- framing -->\n```",
    "1. ```\n  <!-- framing -->\n  ```",
    "- ```\n\n  <!-- framing -->\n\n  ```",
    "```markdown\n> ```\n> <!-- framing -->\n> ```\n```",
    "```markdown\n- ```\n  <!-- framing -->\n  ```\n```",
    "- see `<!-- framing -->`",
    "- a span `over\n  two <!-- framing --> lines`",
    "- Example `a\n  <!-- framing -->`",
    "> Example `a\n> <!-- framing -->`",
    "> a span `over\ntwo <!-- framing --> lines`",
    "> - a span `over\n>   two <!-- framing --> lines`",
    "| a | `<!-- framing -->` |",
    "```\n- ```\n<!-- framing -->",
    "```\n> ```\n<!-- framing -->",
], ids=["double-tick", "two-lines", "indented-fence", "tilde", "longer-fence",
        "quoted-fence", "split-span", "quoted-tilde", "quoted-indented", "list-fence",
        "star-tilde-fence", "plus-fence", "paren-numbered-fence", "wide-numbered-fence",
        "nested-item-fence", "double-bullet-fence", "double-quoted-fence",
        "double-quoted-list-fence", "list-fence-not-indented",
        "numbered-fence-under-indented", "list-fence-with-blank-lines",
        "quoted-fence-shown-in-a-fence", "list-fence-shown-in-a-fence", "item-span",
        "item-two-lines", "item-split-span", "quoted-split-span", "quoted-lazy-line",
        "quoted-item-two-lines", "table-cell",
        "bullet-line-does-not-close-a-fence", "quoted-line-does-not-close-a-fence"])
def test_other_shapes_of_code_are_ignored(body):
    assert classify_section("Anything", body)[0] is True
