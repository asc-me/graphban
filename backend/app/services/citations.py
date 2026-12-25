"""The citations in a body, and which of them do not resolve (GRPH-3011).

A write that carries a body answers with `unresolved_citations`: one `{token, reason}`
per citation that does not resolve. The tokens are read the way the reader reads them
(`web/src/lib/markdown.tsx` `documentCitationTokens`): prose, list items and headings
outside code spans and links, Mermaid node text outside `%%` comment lines, and the shape
labels of a sketch that parses. A fence of any other language and an HTML comment are not
read. Each token is resolved by the same lookup the reader's batch call uses
(`prds.resolve_diagram_citations`), so the reply and the page agree.

An unresolved citation never refuses the write.
"""
from __future__ import annotations

import re

from sqlalchemy.orm import Session

from app.services.diagram_edit import DiagramError, _fences, _parse_sketch

_PRD_ID = r"[A-Za-z][A-Za-z0-9]*(?:-[A-Za-z0-9]+)*"
_NEXT_TOKEN = r"\s+@(?:code|item|stack|prd|doc):"
_SIMPLE = r"@(?:code|item|stack|doc):[^\s\"'`\[\](){}|]+"
_LABEL_RE = re.compile(
    rf"{_SIMPLE}|@prd:{_PRD_ID}(?:#(?:(?!{_NEXT_TOKEN})[^\"'\[\]|\n])+)?")
_PROSE_RE = re.compile(
    rf"{_SIMPLE}|@prd:{_PRD_ID}"
    rf"(?:#(?:(?!{_NEXT_TOKEN}|[.,;:!?](?:\s|$))[^\"'`\[\](){{}}|\n])+)?")
# Code spans, links, bold and italic: the same split the reader's inline renderer makes.
_INLINE = re.compile(
    r"(`[^`]+`|\[[^\]\n]+\]\((?:[^()\s]|\([^()\s]*\))+\)|\*\*[^*]+\*\*|\*[^*]+\*)")
_COMMENT = re.compile(r"<!--.*?-->", re.DOTALL)
_TRAIL = re.compile(r"[.,;:!?]+$")


def _tokens_in(text: str, pattern: re.Pattern) -> list[str]:
    out: list[str] = []
    pos = 0
    while True:
        m = pattern.search(text, pos)
        if m is None:
            return out
        raw = _TRAIL.sub("", m.group(0).rstrip())
        pos = m.start() + max(len(raw), 1)
        if raw:
            out.append(raw)


def _prose_tokens(text: str) -> list[str]:
    out: list[str] = []
    last = 0
    for m in _INLINE.finditer(text):
        out += _tokens_in(text[last:m.start()], _PROSE_RE)
        tok = m.group(0)
        if tok.startswith("**"):
            out += _tokens_in(tok[2:-2], _PROSE_RE)
        elif tok.startswith("*"):
            out += _tokens_in(tok[1:-1], _PROSE_RE)
        # A code span or a link is never read for tokens.
        last = m.end()
    out += _tokens_in(text[last:], _PROSE_RE)
    return out


def _fence_tokens(lang: str, inner: str) -> list[str]:
    if lang == "mermaid":
        text = "\n".join(ln for ln in inner.split("\n") if not ln.strip().startswith("%%"))
        return _tokens_in(text, _LABEL_RE)
    if lang == "sketch":
        try:
            scene = _parse_sketch(inner)
        except DiagramError:
            return []
        return [t for shape in scene["shapes"] for t in _tokens_in(shape["label"], _LABEL_RE)]
    return []


def citation_tokens(body: str | None) -> list[str]:
    """Every citation in the body, once each, in first-seen order."""
    text = body or ""
    lines = text.split("\n")
    fences = _fences(text)
    found: list[str] = []
    cursor = 0
    for fence in [*fences, None]:
        stop = fence.start if fence is not None else len(lines)
        prose = _COMMENT.sub("", "\n".join(lines[cursor:stop]))
        for line in prose.split("\n"):
            found += _prose_tokens(line)
        if fence is None:
            break
        found += _fence_tokens(fence.lang, fence.inner)
        cursor = fence.end
    return list(dict.fromkeys(found))


def unresolved_citations(db: Session, project_id: str | None, body: str | None) -> list[dict]:
    """One `{token, reason}` per citation in the body that does not resolve."""
    tokens = citation_tokens(body)
    if not tokens:
        return []
    from app.services import prds as prd_svc

    rows = prd_svc.resolve_diagram_citations(db, project_id or "", tokens)["citations"]
    return [{"token": r["token"], "reason": r["reason"]}
            for r in rows if r["status"] != "resolved"]


def write_feedback(db: Session, project_id: str | None, body: str | None) -> dict:
    """The two fields every body-carrying write answers with. Neither refuses the write."""
    from app.services.diagrams import diagram_problems

    return {
        "diagram_problems": diagram_problems(body),
        "unresolved_citations": unresolved_citations(db, project_id, body),
    }
