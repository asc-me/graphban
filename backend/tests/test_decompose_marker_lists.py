"""The `<!-- buildable -->` marker is a declaration, not text to split on (GRPH-3747).

A section whose marker sits directly above its list read as one paragraph whose first
line was not a bullet, so `_top_bullets` returned nothing and `decompose` refused the
oversized section. The marker is stripped before splitting, while one quoted in inline
code or a fenced block stays text.
"""
from app.services import prds as prd_svc
from tests.decompose_call import decompose

MARKER = "<!-- buildable -->"
_LIST = (
    "- `adopt`: the plan says which project is used.\n"
    "- `doctor`: only failures are listed. `--verbose` shows all.\n"
    "- `seats` and `keys`: live entries are listed."
)


def test_marker_then_list_splits_like_the_bare_list():
    bare = prd_svc.paragraph_pieces(_LIST)
    tight = prd_svc.paragraph_pieces(f"{MARKER}\n{_LIST}")
    spaced = prd_svc.paragraph_pieces(f"{MARKER}\n\n{_LIST}")
    assert len(bare) == 3
    assert tight == bare
    assert spaced == bare
    assert prd_svc.section_pieces(f"{MARKER}\n{_LIST}") == prd_svc.section_pieces(_LIST)
    assert prd_svc.section_pieces(f"{MARKER}\n\n{_LIST}") == prd_svc.section_pieces(_LIST)


def test_no_piece_has_the_marker_as_its_text_or_heading():
    bodies = [
        f"{MARKER}\n{_LIST}",
        f"{MARKER}\n\n{_LIST}",
        f"{MARKER}\n\nFirst paragraph of prose.\n\nSecond paragraph of prose.",
        f"{MARKER}\n\n### One\nFirst body.\n\n### Two\nSecond body.",
    ]
    for body in bodies:
        preamble, pieces = prd_svc.section_pieces(body)
        assert MARKER not in preamble
        for heading, text in pieces:
            assert MARKER not in heading
            assert text.strip() and text.strip() != MARKER


def test_a_marker_in_backticks_or_a_fence_stays_text():
    inline = f"An example `{MARKER}` above the list.\n\n{_LIST}"
    assert any(f"`{MARKER}`" in body for _h, body in prd_svc.paragraph_pieces(inline))
    assert prd_svc._strip_section_markers(inline) == inline
    fenced = f"Example:\n\n```markdown\n{MARKER}\n```\n\n{_LIST}"
    assert any(MARKER in body for _h, body in prd_svc.paragraph_pieces(fenced))
    assert prd_svc._strip_section_markers(fenced) == fenced


def test_a_multiline_inline_code_span_stays_in_the_preamble():
    """One backtick span, no blank line: the closer is the line after the marker.

    The base keeps that text whole in the preamble. Cutting a new block at the HTML
    line drops the closer, the strip leaves a blank line, and `section_pieces` returns
    `` `sample `` and `` end` ``.
    """
    body = "`sample\n<!-- buildable -->\nend`"
    assert prd_svc._strip_section_markers(body) == body
    assert prd_svc.section_pieces(body) == (body, [])
    assert prd_svc._section_marker(body) is None


# The "Writing the draft" section of GRPH-P177, in the shape that was refused: the
# marker directly above its list of what the draft does.
_P177_WRITING_THE_DRAFT = f"""# Release story

## Writing the draft

{MARKER}
- The release script asks the Graphban server to draft the story after the version is stamped and before the release is packaged.
- The server uses the chat model already set up in AI settings, including a local harness.
- The model proposes the group, title, what changed, how it helps, the picture and where to try it, with a source for each claim.
- A release has at most six large cards, whether the AI or a person picks them.

## Acceptance

### Writing the draft
- The release script asks the server to draft the story. A test asserts it.
- The server uses the chat model set up in AI settings. A test asserts it.
- The model proposes the group, title, what changed, how it helps and the picture. A test asserts it.
"""


def test_p177_writing_the_draft_is_offered_with_pieces_not_refused(client, auth, monkeypatch):
    monkeypatch.setattr("app.services.code_graph.search_code", lambda *a, **k: [])
    prd = client.post("/api/prds", json={"title": "Release story",
                                         "body": _P177_WRITING_THE_DRAFT},
                      headers=auth).json()
    dry = decompose(client, auth, prd["id"])
    p = next(x for x in dry["proposals"] if x["section"] == "Writing the draft")
    assert p["split_refused"] == ""
    assert p["sub_items"]
    assert len(p["sub_items"]) >= 2
    for piece in p["sub_items"]:
        assert MARKER not in piece["heading"]
        assert MARKER not in piece.get("description", "")
