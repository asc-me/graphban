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

import logging
import re

from sqlalchemy.orm import Session

from app.services.diagram_edit import DiagramError, _fences, _parse_sketch

_PRD_ID = r"[A-Za-z][A-Za-z0-9]*(?:-[A-Za-z0-9]+)*"
_NEXT_CITE = r"\s+@(?:code|item|stack|prd|doc):"
_SIMPLE = r"@(?:code|item|stack|doc):[^\s\"'`\[\](){}|]+"
_LABEL_RE = re.compile(
    rf"{_SIMPLE}|@prd:{_PRD_ID}(?:#(?:(?!{_NEXT_CITE})[^\"'\[\]|\n])+)?")
_PROSE_RE = re.compile(
    rf"{_SIMPLE}|@prd:{_PRD_ID}"
    rf"(?:#(?:(?!{_NEXT_CITE}|[.,;:!?](?:\s|$))[^\"'`\[\](){{}}|\n])+)?")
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


# ---------------------------------------------------------------------------------------
# Stored citations (GRPH-3007, P142 "Stored citations").
#
# One `citations` row per citation per saved body: the source (kind, id, content hash),
# the token as written, the parsed target, and the status and reason from the last check.
# The table is derived from stored bodies: a save replaces its own source's rows, and a
# rebuild re-reads every body one source at a time, so a save made during a rebuild keeps
# its rows. Writing rows never refuses or rolls back the save that carries them.
# ---------------------------------------------------------------------------------------

STATE_ID = "box"
BUILT = "built"
NOT_BUILT = "not_built"
SOURCE_KINDS = ("prd", "item", "preamble", "reference", "contract")

log = logging.getLogger(__name__)


def citation_rows(body: str | None) -> list[dict]:
    """One `{token, target_kind, target_ref, target_section}` per citation in the body.

    Pure: no lookup, so the migration can use it on rows it reads with core SQL. A token the
    resolver would not parse keeps empty target fields (its status says `not a citation`).
    """
    from app.services.prds import parse_diagram_citation

    out = []
    for token in citation_tokens(body):
        parsed = parse_diagram_citation(token)
        kind, ref, section = parsed if parsed is not None else ("", "", "")
        out.append({"token": token, "target_kind": kind, "target_ref": ref,
                    "target_section": section})
    return out


def cited_by_state(db: Session) -> str:
    """`built` once the table holds every stored body's citations, else `not_built`."""
    from app.models import CitationIndexState

    row = db.get(CitationIndexState, STATE_ID)
    return BUILT if row is not None and row.state == BUILT else NOT_BUILT


def set_state(db: Session, state: str, reason: str = "") -> None:
    """Record the table's state. The caller commits."""
    from app.models import CitationIndexState, utcnow

    row = db.get(CitationIndexState, STATE_ID)
    if row is None:
        row = CitationIndexState(id=STATE_ID)
        db.add(row)
    row.state, row.reason, row.updated_at = state, reason, utcnow()


def _replace(db: Session, *, project_id: str, source_kind: str, source_id: str, body: str | None,
             also_clear: tuple[str, ...] = ()) -> int:
    from sqlalchemy import delete

    from app.hashing import content_hash
    from app.models import Citation, utcnow
    from app.services import prds as prd_svc

    db.execute(delete(Citation).where(
        Citation.project_id == project_id, Citation.source_kind == source_kind,
        Citation.source_id.in_((source_id, *also_clear))))
    rows = citation_rows(body)
    if not rows:
        return 0
    checked = prd_svc.resolve_diagram_citations(db, project_id, [r["token"] for r in rows])
    now, digest = utcnow(), content_hash(body or "")
    for r, c in zip(rows, checked["citations"]):
        db.add(Citation(
            project_id=project_id, source_kind=source_kind, source_id=source_id,
            source_hash=digest, status=c["status"], reason=c.get("reason") or "",
            checked_at=now, **r))
    return len(rows)


def record(db: Session, *, project_id: str, source_kind: str, source_id: str,
           body: str | None, also_clear: tuple[str, ...] = ()) -> int | None:
    """Replace the stored citations of one source with those of `body`. Does not commit.

    `also_clear` names older rows of the same source (a document's earlier versions), whose
    citations no longer stand. Runs in a savepoint: a failure is logged and returns None,
    and the save carrying the body goes on. Writes whether or not the table is built.
    """
    if source_kind not in SOURCE_KINDS:
        raise ValueError(f"unknown citation source kind {source_kind!r}")
    try:
        with db.begin_nested():
            return _replace(db, project_id=project_id, source_kind=source_kind,
                            source_id=source_id, body=body, also_clear=also_clear)
    except Exception:  # noqa: BLE001 — a derived table never refuses the save
        log.exception("citation rows not written for %s %s", source_kind, source_id)
        return None


def record_document(db: Session, doc) -> int | None:
    """The citations of a preamble, reference or contract row, replacing its older versions'.
    Other document kinds carry no citable body and are skipped."""
    from sqlalchemy import select

    from app.models import Document
    from app.services.documents import body_text

    if doc.kind not in SOURCE_KINDS:
        return None
    # A pending row has no column defaults yet (`set_id`/`screen` read None until flushed).
    older = tuple(db.scalars(select(Document.id).where(
        Document.project_id == doc.project_id, Document.kind == doc.kind,
        Document.set_id == (doc.set_id or ""), Document.screen == (doc.screen or ""),
        Document.id != doc.id)))
    return record(db, project_id=doc.project_id, source_kind=doc.kind, source_id=doc.id,
                  body=body_text(doc), also_clear=older)


def _current_documents(db: Session):
    """The newest version of every preamble, reference and contract identity."""
    from sqlalchemy import select

    from app.models import Document

    latest: dict[tuple, object] = {}
    for d in db.scalars(select(Document).where(
            Document.kind.in_(("preamble", "reference", "contract"))).order_by(Document.version)):
        latest[(d.project_id, d.kind, d.set_id, d.screen)] = d
    return list(latest.values())


def rebuild(db: Session) -> dict:
    """Re-read every stored body and replace its rows, one source at a time.

    The table reads `not_built` until the last source is written, then `built`. A save made
    meanwhile writes its own rows, which this keeps (it replaces per source, never the table).
    Commits after each source. Returns the counts.
    """
    from sqlalchemy import select

    from app.models import Item, Prd

    set_state(db, NOT_BUILT, "rebuild in progress")
    db.commit()
    sources = rows = 0
    for prd in db.scalars(select(Prd)).all():
        rows += record(db, project_id=prd.project_id, source_kind="prd", source_id=prd.id,
                       body=prd.body) or 0
        sources += 1
        db.commit()
    for item in db.scalars(select(Item).where(Item.description != "")).all():
        rows += record(db, project_id=item.project_id, source_kind="item", source_id=item.id,
                       body=item.description) or 0
        sources += 1
        db.commit()
    for doc in _current_documents(db):
        rows += record_document(db, doc) or 0
        sources += 1
        db.commit()
    set_state(db, BUILT)
    db.commit()
    return {"sources": sources, "rows": rows, "cited_by_state": BUILT}
