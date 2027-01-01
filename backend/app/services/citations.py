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
# area: core
from __future__ import annotations

import logging
import re

from sqlalchemy.orm import Session

from app.services.diagram_edit import DiagramError, _fences, _parse_sketch

_PRD_ID = r"[A-Za-z][A-Za-z0-9]*(?:-[A-Za-z0-9]+)*"
_NEXT_CITE = r"\s+@(?:code|item|stack|prd|doc|spec):"
_SIMPLE = r"@(?:code|item|stack|doc|spec):[^\s\"'`\[\](){}|]+"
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


def _prose_tokens(text: str, pattern: re.Pattern = _PROSE_RE) -> list[str]:
    out: list[str] = []
    last = 0
    for m in _INLINE.finditer(text):
        out += _tokens_in(text[last:m.start()], pattern)
        tok = m.group(0)
        if tok.startswith("**"):
            out += _tokens_in(tok[2:-2], pattern)
        elif tok.startswith("*"):
            out += _tokens_in(tok[1:-1], pattern)
        # A code span or a link is never read for tokens.
        last = m.end()
    out += _tokens_in(text[last:], pattern)
    return out


def _fence_tokens(lang: str, inner: str, pattern: re.Pattern = _LABEL_RE) -> list[str]:
    if lang == "mermaid":
        text = "\n".join(ln for ln in inner.split("\n") if not ln.strip().startswith("%%"))
        return _tokens_in(text, pattern)
    if lang == "sketch":
        try:
            scene = _parse_sketch(inner)
        except DiagramError:
            return []
        return [t for shape in scene["shapes"] for t in _tokens_in(shape["label"], pattern)]
    return []


def citation_tokens(body: str | None, *, prose: re.Pattern = _PROSE_RE,
                    label: re.Pattern = _LABEL_RE) -> list[str]:
    """Every citation in the body, once each, in first-seen order."""
    text = body or ""
    lines = text.split("\n")
    fences = _fences(text)
    found: list[str] = []
    cursor = 0
    for fence in [*fences, None]:
        stop = fence.start if fence is not None else len(lines)
        prose_text = _COMMENT.sub("", "\n".join(lines[cursor:stop]))
        for line in prose_text.split("\n"):
            found += _prose_tokens(line, prose)
        if fence is None:
            break
        found += _fence_tokens(fence.lang, fence.inner, label)
        cursor = fence.end
    return list(dict.fromkeys(found))


# Whole `@spec:` token first, then keep it only when ALL of it is a slug with an
# optional `@major.minor`, optionally prefixed by a project tag and `/` (GRPH-3263,
# GRPH-3264, P156). A partial match used to pin a prefix the author did not write
# (`@spec:auth-flow@2`, `@spec:auth_flow`). The cross-project form names the spec's
# home project by its tag, the way `@prd:` and `@item:` name another project.
_SPEC_RAW = re.compile(r"@spec:[^\s\"'`\[\](){}|]+")
_SPEC_VALID = re.compile(
    r"^@spec:(?:[A-Za-z][A-Za-z0-9]{1,3}/)?[a-z0-9]+(?:-[a-z0-9]+)*(?:@[0-9]+\.[0-9]+)?$")


def is_spec_token(token: str) -> bool:
    """True when the WHOLE token is a well-formed `@spec:` citation. Check this before
    `parse_spec_token`: a half-written token is not a citation and resolves to nothing."""
    return bool(_SPEC_VALID.match(token or ""))


def parse_spec_token(token: str) -> tuple[str, str, str]:
    """`(project_tag, slug, version)` for a well-formed `@spec:` token. `project_tag` is
    empty for a local citation; `version` is empty when the token names none, meaning the
    live version. Only call this on a token `_SPEC_VALID` accepted."""
    rest = token[len("@spec:"):]
    project_tag = ""
    if "/" in rest:
        project_tag, _, rest = rest.partition("/")
    slug, _, version = rest.partition("@")
    return project_tag, slug, version


def spec_tokens(body: str | None) -> list[str]:
    """Every well-formed `@spec:` citation in the body, once each, in first-seen order,
    read the way `citation_tokens` reads the others — local (`@spec:auth-flow@1.0`) and
    cross-project (`@spec:WA/auth-flow@1.0`). The whole token is read before it is
    accepted: a malformed form is not returned, so approval records nothing for it. A
    token with no `@<version>` means the live version at the moment of approval."""
    return [t for t in citation_tokens(body, prose=_SPEC_RAW, label=_SPEC_RAW)
            if _SPEC_VALID.match(t)]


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
SOURCE_KINDS = ("prd", "item", "preamble", "reference", "contract", "system_spec")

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
    """The citations of a preamble, reference, contract or system-spec row, replacing its
    older versions'. Other document kinds carry no citable body and are skipped."""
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


_DOC_KINDS = ("preamble", "reference", "contract", "system_spec")


def _document_identities(db: Session) -> list[tuple]:
    """Every preamble, reference, contract and system-spec identity: (project, kind, set, screen)."""
    from sqlalchemy import select

    from app.models import Document

    return list(db.execute(select(
        Document.project_id, Document.kind, Document.set_id, Document.screen,
    ).where(Document.kind.in_(_DOC_KINDS)).distinct()).all())


def _newest_document(db: Session, identity: tuple):
    """The newest version of one identity, read now rather than when the rebuild began: a
    version saved during the rebuild is the one whose citations stand, and recording an
    older version would clear the newer one's rows (`also_clear`)."""
    from sqlalchemy import select

    from app.models import Document

    project_id, kind, set_id, screen = identity
    return db.scalars(select(Document).where(
        Document.project_id == project_id, Document.kind == kind,
        Document.set_id == set_id, Document.screen == screen,
    ).order_by(Document.version.desc()).limit(1)).first()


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
    # Ids first, each body read when its turn comes: a save made before then is the body
    # whose rows the rebuild writes, never the one stored when the rebuild began.
    for prd_id in db.scalars(select(Prd.id)).all():
        prd = db.get(Prd, prd_id)
        if prd is None:
            continue
        db.refresh(prd)
        rows += record(db, project_id=prd.project_id, source_kind="prd", source_id=prd.id,
                       body=prd.body) or 0
        sources += 1
        db.commit()
    for item_id in db.scalars(select(Item.id).where(Item.description != "")).all():
        item = db.get(Item, item_id)
        if item is None:
            continue
        db.refresh(item)
        rows += record(db, project_id=item.project_id, source_kind="item", source_id=item.id,
                       body=item.description) or 0
        sources += 1
        db.commit()
    for identity in _document_identities(db):
        doc = _newest_document(db, identity)
        if doc is None:
            continue
        rows += record_document(db, doc) or 0
        sources += 1
        db.commit()
    set_state(db, BUILT)
    db.commit()
    return {"sources": sources, "rows": rows, "cited_by_state": BUILT}


# ---------------------------------------------------------------------------------------
# Reads from the stored citations (GRPH-3008, P142 "Stored citations" part 2).
#
# `cited_by` on `get_prd`, `get_document` and `get_item_details`: one
# `{source_kind, source_id, title, token}` per stored citation that targets the thing read.
# Null with `cited_by_state: "not_built"` while the table is not built, never `[]`: an
# empty list means the table was read and nothing cites it. `broken_citations` on a PRD
# save: the citations of other sources into a heading that save removed or renamed.
# ---------------------------------------------------------------------------------------


def _candidates(db: Session, kind: str, entity_id: str, number: int | None) -> list | None:
    """Stored rows whose target could name this entity, or None while the table is not built.

    ONE statement, the table's state included (an outer join from the state row): the stored
    id, the number (a PRD's), any key ending in its number (current or former tag), or a
    legacy key. A loose filter; the caller checks each distinct ref exactly with the
    resolver's lookup. One statement because `get_item_details` runs under a statement bound.
    """
    from sqlalchemy import and_, func, or_, select

    from app.models import Citation, CitationIndexState, LegacyEntityKey

    ref = func.upper(Citation.target_ref)
    letter = "P" if kind == "prd" else ""
    match = [ref == entity_id.upper(), ref.in_(select(func.upper(LegacyEntityKey.old_key)).where(
        LegacyEntityKey.entity_type == kind, LegacyEntityKey.entity_id == entity_id))]
    if number:
        match.append(ref.like(f"%-{letter}{number}"))
        if kind == "prd":
            match.append(ref == str(number))
    res = db.execute(
        select(CitationIndexState.state, Citation).select_from(CitationIndexState)
        .outerjoin(Citation, and_(Citation.target_kind == kind, or_(*match)))
        .where(CitationIndexState.id == STATE_ID)
        .order_by(Citation.source_kind, Citation.source_id, Citation.id)).all()
    if not res or res[0][0] != BUILT:
        return None
    return [c for _state, c in res if c is not None]


def _source(db: Session, row, cache: dict) -> tuple[str, str] | None:
    """`(source_id as shown, title)` for a row's source, or None when it is gone."""
    from app.models import Document, Item, Prd

    k = (row.project_id, row.source_kind, row.source_id)
    if k not in cache:
        if row.source_kind == "prd":
            prd = db.get(Prd, (row.project_id, row.source_id))
            cache[k] = (prd.key, prd.title or "") if prd is not None else None
        elif row.source_kind == "item":
            item = db.get(Item, row.source_id)
            cache[k] = (item.key, item.title or "") if item is not None else None
        else:
            doc = db.get(Document, row.source_id)
            cache[k] = (doc.id, doc.title or doc.kind) if doc is not None else None
    return cache[k]


def _listing(db: Session, rows, *, skip: tuple[str, str] | None = None) -> list[dict]:
    out: list[dict] = []
    seen: set[tuple] = set()
    cache: dict = {}
    for row in rows:
        if skip is not None and (row.source_kind, row.source_id) == skip:
            continue
        src = _source(db, row, cache)
        if src is None:
            continue
        entry = (row.source_kind, src[0], row.token)
        if entry in seen:
            continue
        seen.add(entry)
        out.append({"source_kind": row.source_kind, "source_id": src[0], "title": src[1],
                    "token": row.token})
    return out


def _wrap(db: Session, compute) -> dict:
    if cited_by_state(db) != BUILT:
        return {"cited_by": None, "cited_by_state": NOT_BUILT}
    return {"cited_by": compute(), "cited_by_state": BUILT}


def _rows_citing_prd(db: Session, prd) -> list | None:
    """Stored rows whose token names this PRD, by the same lookup the resolver uses. None
    while the table is not built."""
    from app.services import keys
    from app.services import prds as prd_svc

    rows = _candidates(db, "prd", prd.id, prd.number)
    if rows is None:
        return None
    hits, memo = [], {}
    for row in rows:
        k = (row.project_id, row.target_ref)
        if k not in memo:
            target = prd_svc._key_project(db, row.target_ref, "prd") or row.project_id
            found = None
            if target == row.project_id or prd_svc._live_link(db, row.project_id, target):
                found = keys.prd_for_ref(db, row.target_ref, [target])
            memo[k] = found is not None and (found.project_id, found.id) == (
                prd.project_id, prd.id)
        if memo[k]:
            hits.append(row)
    return hits


def cited_by_prd(db: Session, prd) -> dict:
    """`cited_by` and `cited_by_state` for a PRD: whole-PRD and section citations alike."""
    rows = _rows_citing_prd(db, prd)
    if rows is None:
        return {"cited_by": None, "cited_by_state": NOT_BUILT}
    return {"cited_by": _listing(db, rows, skip=("prd", prd.id)), "cited_by_state": BUILT}


def cited_by_item(db: Session, item) -> dict:
    from app.services import items as items_svc
    from app.services import prds as prd_svc

    rows = _candidates(db, "item", item.id, item.number)
    if rows is None:
        return {"cited_by": None, "cited_by_state": NOT_BUILT}
    hits, memo = [], {}
    for row in rows:
        k = (row.project_id, row.target_ref)
        if k not in memo:
            found = items_svc.get_item(db, row.target_ref)
            memo[k] = found is not None and found.id == item.id and (
                found.project_id == row.project_id
                or prd_svc._live_link(db, row.project_id, found.project_id))
        if memo[k]:
            hits.append(row)
    return {"cited_by": _listing(db, hits, skip=("item", item.id)), "cited_by_state": BUILT}


def cited_by_document(db: Session, doc) -> dict:
    """A document is cited by `@doc:<id>` from its own project; any version of the same
    document counts, since a reader of one version is reading that document."""
    from sqlalchemy import select

    from app.models import Citation, Document

    def compute():
        ids = set(db.scalars(select(Document.id).where(
            Document.project_id == doc.project_id, Document.kind == doc.kind,
            Document.set_id == doc.set_id, Document.screen == doc.screen))) | {doc.id}
        rows = list(db.scalars(select(Citation).where(
            Citation.target_kind == "doc", Citation.project_id == doc.project_id,
            Citation.target_ref.in_(sorted(ids))).order_by(
            Citation.source_kind, Citation.source_id, Citation.id)))
        return _listing(db, rows, skip=(doc.kind, doc.id))

    return _wrap(db, compute)


def broken_by_prd_save(db: Session, prd, old_body: str | None, new_body: str | None):
    """The other sources' citations into a heading of this PRD that the save removed or
    renamed: resolved against the old body, not against the new. Null while the table is
    not built. Refreshes the stored status of every section citation into this PRD.
    Never refuses the save: a failure is logged and reads as not built."""
    from sqlalchemy import update

    from app.models import Citation, utcnow
    from app.services import prds as prd_svc

    if (old_body or "") == (new_body or ""):
        return []
    if cited_by_state(db) != BUILT:
        return None
    try:
        with db.begin_nested():
            def keyed(body):
                counts: dict[str, int] = {}
                for title in prd_svc.parse_sections(body or ""):
                    key = prd_svc._section_key(title)
                    counts[key] = counts.get(key, 0) + 1
                return counts

            before, after = keyed(old_body), keyed(new_body)
            broken, now = [], utcnow()
            for row in _rows_citing_prd(db, prd) or []:
                if not row.target_section:
                    continue
                want = prd_svc._section_key(row.target_section)
                n = after.get(want, 0)
                # A statement, not attribute writes: nothing here writes an item's status.
                db.execute(update(Citation).where(Citation.id == row.id).values(
                    status="resolved" if n == 1 else "unresolved",
                    reason="" if n == 1 else (
                        "ambiguous section" if n > 1 else "renamed section"),
                    checked_at=now))
                if before.get(want, 0) == 1 and n != 1:
                    broken.append(row)
            return [{k: v for k, v in e.items() if k != "title"}
                    for e in _listing(db, broken, skip=("prd", prd.id))]
    except Exception:  # noqa: BLE001 — a derived read never refuses the save
        log.exception("broken citations not computed for prd %s", prd.id)
        return None
