"""GRPH-3011 — `diagram_problems`: which diagram blocks in a body will not draw."""
from __future__ import annotations

from app.services.diagrams import diagram_problems

SKETCH_OK = ('{"shapes": [{"id": "a", "kind": "rectangle", "x": 0, "y": 0, "w": 10, "h": 10,'
             ' "label": "A", "style": {}}], "arrows": []}')


def test_a_body_with_no_diagram_has_no_problems():
    assert diagram_problems("## Heading\n\nprose\n\n```python\nprint(1)\n```\n") == []
    assert diagram_problems("") == [] and diagram_problems(None) == []


def test_a_sketch_missing_shapes_is_named_by_its_position_among_diagrams():
    body = ("```python\nx\n```\n\n```mermaid\nflowchart LR\n  A-->B\n```\n\n"
            "```sketch\n{\"arrows\": []}\n```\n")
    assert diagram_problems(body) == [
        {"block": 2, "lang": "sketch", "reason": "did not render: missing shapes"}]


def test_a_sketch_that_draws_is_clean():
    assert diagram_problems(f"```sketch\n{SKETCH_OK}\n```\n") == []


def test_mermaid_unknown_type_empty_and_unclosed():
    body = ("```mermaid\nflowchat LR\n  A-->B\n```\n"
            "```mermaid\n%% only a comment\n```\n"
            "```mermaid\n---\ntitle: t\n---\nsequenceDiagram\n  A->>B: hi\n```\n"
            "```mermaid\ngraph TD\n  A-->B\n")
    assert diagram_problems(body) == [
        {"block": 1, "lang": "mermaid", "reason": 'unknown diagram type "flowchat" on the first line'},
        {"block": 2, "lang": "mermaid", "reason": "the diagram is empty"},
        {"block": 4, "lang": "mermaid", "reason": "the fence is not closed"},
    ]
