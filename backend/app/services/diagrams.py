"""Which diagrams in a body cannot be drawn (GRPH-3011, PRD-142 "Write feedback").

A write that carries a body (`update_prd`, `create_prd`, `put_document`, `put_contract`,
and `create_item`/`update_item` with a description) answers with `diagram_problems`: one
`{block, lang, reason}` per ```mermaid or ```sketch block that will not draw. `block` is
the block's position among the diagram blocks of the body, counting from 1; a fence of any
other language is not counted.

A sketch is checked by the scene rules the renderer uses (`diagram_edit._parse_sketch`).
A Mermaid block is checked for an empty body, an unclosed fence and an unknown diagram
type on its first line. The full Mermaid grammar is not parsed here, so a Mermaid block
with no entry can still fail in the browser.

A problem never refuses the write. An empty list means the body was checked and nothing
was found.
"""
from __future__ import annotations

from app.services.diagram_edit import DiagramError, _fences, _parse_sketch

DIAGRAM_LANGS = ("mermaid", "sketch")

# The first word of a Mermaid diagram (mermaid 11). Compared case-sensitively, as mermaid
# does, except flowchart/graph which mermaid accepts in any case.
MERMAID_TYPES = frozenset({
    "flowchart", "graph", "sequenceDiagram", "classDiagram", "classDiagram-v2",
    "stateDiagram", "stateDiagram-v2", "erDiagram", "journey", "gantt", "pie",
    "quadrantChart", "requirementDiagram", "gitGraph", "C4Context", "C4Container",
    "C4Component", "C4Dynamic", "C4Deployment", "mindmap", "timeline", "zenuml",
    "sankey-beta", "sankey", "xychart-beta", "xychart", "block-beta", "block",
    "packet-beta", "packet", "kanban", "architecture-beta", "architecture",
    "radar-beta", "treemap-beta", "treemap",
})


def _mermaid_problem(inner: str) -> str | None:
    lines = inner.split("\n")
    i = 0
    # Front matter (`---` … `---`) holds config, not the diagram.
    while i < len(lines) and not lines[i].strip():
        i += 1
    if i < len(lines) and lines[i].strip() == "---":
        i += 1
        while i < len(lines) and lines[i].strip() != "---":
            i += 1
        i += 1
    first = ""
    for line in lines[i:]:
        text = line.strip()
        if not text or text.startswith("%%"):
            continue
        first = text
        break
    if not first:
        return "the diagram is empty"
    word = first.split()[0].rstrip(":;")
    if word in MERMAID_TYPES or word.lower() in ("flowchart", "graph"):
        return None
    return f'unknown diagram type "{word}" on the first line'


def diagram_problems(body: str | None) -> list[dict]:
    """One `{block, lang, reason}` per diagram block that cannot be drawn, in body order."""
    out: list[dict] = []
    position = 0
    for fence in _fences(body or ""):
        if fence.lang not in DIAGRAM_LANGS:
            continue
        position += 1
        reason: str | None
        if not fence.closed:
            reason = "the fence is not closed"
        elif fence.lang == "sketch":
            try:
                _parse_sketch(fence.inner)
                reason = None
            except DiagramError as e:
                reason = str(e)
        else:
            reason = _mermaid_problem(fence.inner)
        if reason:
            out.append({"block": position, "lang": fence.lang, "reason": reason})
    return out
