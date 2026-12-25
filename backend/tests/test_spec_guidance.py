"""Guidance for the Specs library is written down in all three places an author reads (GRPH-P142,
Guidance).

The `graphban-prd` skill (what an agent loads), the Specs in-app help page (what a person
opens) and `docs/prds.md` each carry the worked sketch example, one example of every citation
token and both write-feedback field names. Before this, nothing told an agent that the sketch
format or the citation tokens existed, so a body that could not be drawn was found only when a
person opened the page.

The sketch example is also run through the server's sketch check, so the documented example
is one the server accepts rather than one that merely looks right.
"""
from __future__ import annotations

import pathlib
import re

import pytest

from app.services import diagram_edit

ROOT = pathlib.Path(__file__).resolve().parents[2]
SKILL = ROOT / ".claude" / "skills" / "graphban-prd" / "SKILL.md"
HELP = ROOT / "web" / "src" / "features" / "docs" / "content.ts"
DOC = ROOT / "docs" / "prds.md"
FILES = [SKILL, HELP, DOC]

SKETCH_EXAMPLE = (
    '{"shapes":[{"id":"api","kind":"rectangle","x":0,"y":0,"w":120,"h":48,"label":"API",'
    '"style":{}},{"id":"db","kind":"ellipse","x":200,"y":0,"w":120,"h":48,"label":"Database",'
    '"style":{}}],"arrows":[{"from":"api","to":"db","label":"reads"}]}'
)

#: One example of every citation token the renderer reads.
CITATION_EXAMPLES = [
    "@code:backend/app/services/prds.py",
    "@item:GRPH-12",
    "@prd:GRPH-P1",
    "@prd:GRPH-P1#Goals",
    "@stack:api",
    "@doc:DOC-7",
]

WRITE_FEEDBACK_FIELDS = ["diagram_problems", "unresolved_citations"]

LINK_EXAMPLE = "[text](https://example.com)"

REQUIRED = [SKETCH_EXAMPLE, *CITATION_EXAMPLES, *WRITE_FEEDBACK_FIELDS, LINK_EXAMPLE]


@pytest.mark.parametrize("path", FILES, ids=lambda p: p.name)
@pytest.mark.parametrize("needle", REQUIRED)
def test_each_guidance_file_carries_each_string(path: pathlib.Path, needle: str):
    assert needle in path.read_text(), f"{path.relative_to(ROOT)} does not contain {needle!r}"


def _skill_sketch_blocks() -> list[str]:
    return re.findall(r"^```sketch\n(.*?)\n```$", SKILL.read_text(), flags=re.S | re.M)


def test_skill_sketch_example_parses_with_the_server_sketch_check():
    blocks = _skill_sketch_blocks()
    assert blocks, "the graphban-prd skill has no ```sketch block"
    for block in blocks:
        scene = diagram_edit._parse_sketch(block)
        assert [s["id"] for s in scene["shapes"]] == ["api", "db"]
        assert scene["arrows"] == [{"from": "api", "to": "db", "label": "reads"}]
    assert SKETCH_EXAMPLE in blocks


def test_sketch_check_refuses_a_broken_example():
    """The parse above is a real check: the same example without shapes is refused."""
    broken = SKETCH_EXAMPLE.replace('"shapes"', '"nodes"')
    with pytest.raises(diagram_edit.DiagramError, match="missing shapes"):
        diagram_edit._parse_sketch(broken)
