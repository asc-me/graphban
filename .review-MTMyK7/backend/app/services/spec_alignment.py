"""Spec alignment (GRPH-1368 / GRPH-P64).

Only a PRD keeps the thorough gates (grill, baseline, close). A preamble, set constraints,
design prompt, design review, canvas and a design set are not accepted by anyone: each one
aligns to the PRD it links, and `assess` is the only check.

    {"linked_prd": "<rendered key or null>", "prd_passed": false, "gaps": ["<heading>"],
     "functionally_complete": false, "approved_to_build": false}

`assess` measures a body against every `## ` heading of the linked baseline. A gap is a
heading whose text does not appear in the spec body, case and whitespace folded. No linked
PRD, or a linked PRD with no baseline, is never approved to build: an absence is not a clean
result.

A design set is narrower. It answers the sections it gates, not the framing and the sections
it does not list. A gated name counts only when it is a baseline heading, the same string
decompose matches. A screen brief states the behavior of those headings, so the title does
not have to be pasted into the brief. A name that is not a heading stays a gap. With no
brief, each gated heading still has to appear in the set's own text, as the heading and not
as a piece of a longer one. The compiled prompt's quote of the PRD never counts.

This module imports no other service that reads documents, so `documents` and `design_sets`
can both call it.
"""
# area: rules
from __future__ import annotations

import re

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.hashing import content_hash
from app.models import DesignCorrection, DesignSet, Document, Prd, PrdVersion
from app.services import prds as prd_svc

_HEADING = re.compile(r"^##\s+(.*\S)\s*$", re.MULTILINE)


def _fold(text: str) -> str:
    return " ".join((text or "").lower().split())


# A dot, a slash, an ASCII hyphen, or a dash in U+2010–U+2015 joins a longer heading.
# A period ends the heading only at the end of the text or before whitespace (`2. API.`).
_HEADING_BEFORE = "(?<![\\w./\u2010-\u2015-])"
_HEADING_AFTER = "(?![\\w/\u2010-\u2015-]|\\.(?=\\w))"


def _heading_stated(heading: str, hay: str, headings: list[str] | None = None) -> bool:
    """The folded heading appears in `hay` as itself, not inside a longer heading.

    A dot, slash, or dash on either side is still the same heading. A colon is not.
    A sentence period is not either, unless the words after it are a longer baseline heading.
    """
    needle = _fold(heading)
    if not needle:
        return False
    longer = [_fold(other) for other in headings or []
              if _fold(other) != needle and _fold(other).startswith(needle)]
    pattern = re.compile(_HEADING_BEFORE + re.escape(needle) + _HEADING_AFTER)
    for match in pattern.finditer(hay):
        if _covered_by_longer(hay, match.start(), longer):
            continue
        return True
    return False


def _covered_by_longer(hay: str, at: int, longer: list[str]) -> bool:
    """True when a longer baseline heading occupies `hay` at `at` and ends on a boundary.

    `1.2. Overview` covers `1.2`. `1.2. Overviews` does not: the next letter is still
    part of the word.
    """
    for item in longer:
        if not hay.startswith(item, at):
            continue
        if re.match(_HEADING_AFTER, hay[at + len(item):]):
            return True
    return False


def requirements(body: str) -> list[str]:
    """The `## ` headings of a baseline body, in order, without repeats."""
    seen: list[str] = []
    for m in _HEADING.finditer(body or ""):
        if m.group(1) not in seen:
            seen.append(m.group(1))
    return seen


def _linked(db: Session, prd_id: str | None,
            project_id: str | None) -> tuple[Prd | None, PrdVersion | None]:
    """The linked PRD and its own baseline.

    A stored id is unique per project only (GRPH-2537), so the linking row's project is asked
    first. An id that project does not hold is a cross-project cite, and resolves only when
    one project holds it.
    """
    if not prd_id:
        return None, None
    prd = db.get(Prd, (project_id, prd_id)) if project_id else None
    if prd is None:
        prd = prd_svc.get_prd(db, prd_id)
    if prd is None:
        return None, None
    return prd, prd_svc.baseline_of(db, prd.id, project_id=prd.project_id)


def _cites_another_holder(db: Session, doc: Document) -> bool:
    """True when `doc` pinned a baseline its own project's PRD of that stored id never had.

    A preamble may cite another project's PRD, and the row keeps only the stored id and the
    baseline hash. When its own project holds that id too, the hash is what tells them apart.
    """
    if not doc.prd_id or not doc.prd_hash:
        return False
    holders = set(db.scalars(select(Prd.project_id).where(Prd.id == doc.prd_id)))
    if len(holders) < 2 or doc.project_id not in holders:
        return False
    own = db.scalars(select(PrdVersion.body).where(
        PrdVersion.project_id == doc.project_id, PrdVersion.prd_id == doc.prd_id,
        PrdVersion.is_baseline.is_(True)))
    return doc.prd_hash not in {content_hash(body) for body in own}


def assess(db: Session, prd_id: str | None, bodies: list[str], *,
           project_id: str | None = None) -> dict:
    """Align spec text to the PRD it links. `bodies` is every text that counts as the spec.
    `project_id` is the project of the row that holds the link."""
    prd, base = _linked(db, prd_id, project_id)
    gaps: list[str] = []
    if base is not None:
        hay = _fold("\n".join(b or "" for b in bodies))
        gaps = [h for h in requirements(base.body) if _fold(h) not in hay]
    complete = prd is not None and not gaps
    passed = base is not None
    return {"linked_prd": prd.key if prd is not None else None, "prd_passed": passed,
            "gaps": gaps, "functionally_complete": complete,
            "approved_to_build": complete and passed}


def _doc_text(doc: Document) -> str:
    # A chunk keeps its heading apart from its text; the heading is part of the spec body.
    return "\n\n".join(f"## {c.heading}\n{c.text}" if c.heading else c.text
                       for c in sorted(doc.chunks, key=lambda c: c.ordinal) if c.governing)


def for_design_set(db: Session, ds: DesignSet) -> dict:
    """Constraints body, screen briefs, and what each compiled prompt adds of its own: the
    standing preamble and the screen's open corrections.

    A compiled prompt also quotes the whole governing PRD under `## Governing PRD`. That quote
    is never matched: it carries every heading, so counting it would approve any set the moment
    it compiled (bounce of 865c6cb2). The rest of a prompt is exactly these inputs, so they are
    read at their source rather than cut back out of the chunked prompt.

    When the set names the sections it gates, those are its only requirements, and only when
    each name is a baseline heading. A non-empty screen brief states the behavior of those
    headings. A name decompose will not attach stays a gap, brief or not. With no brief, each
    real heading still has to appear in this text. A set that gates nothing is still measured
    against every baseline heading."""
    bodies = [ds.constraints_body or ""] + [s.brief or "" for s in ds.screens]
    compiled = {d.screen for d in db.scalars(select(Document).where(
        Document.set_id == ds.id, Document.kind == "design_prompt"))}
    if compiled:
        pre = db.scalars(select(Document).where(
            Document.project_id == ds.project_id, Document.kind == "preamble",
            Document.set_id == "", Document.governing.is_(True))).first()
        if pre is not None:
            bodies.append(_doc_text(pre))
        bodies += [c.text or "" for c in db.scalars(select(DesignCorrection).where(
            DesignCorrection.design_set_id == ds.id, DesignCorrection.status == "open",
            DesignCorrection.screen.in_(compiled)))]
    align = assess(db, ds.prd_id, bodies, project_id=ds.project_id)
    gated = [str(s) for s in (ds.sections or []) if str(s).strip()]
    if not gated:
        return align
    _prd, base = _linked(db, ds.prd_id, ds.project_id)
    # parse_sections is the list decompose passes to gating_set. requirements() is not:
    # it reads a fenced ## line as a heading, and a bare ## swallows the next title.
    headings = prd_svc.parse_sections(base.body) if base is not None else []
    known = set(headings)
    stated = any((s.brief or "").strip() for s in ds.screens)
    hay = _fold("\n".join(b or "" for b in bodies))
    gaps = [name for name in gated
            if name not in known or not (stated or _heading_stated(name, hay, headings))]
    complete = align["linked_prd"] is not None and not gaps
    return {**align, "gaps": gaps, "functionally_complete": complete,
            "approved_to_build": complete and align["prd_passed"]}


def for_document(db: Session, doc: Document) -> dict:
    """A document in a design set (prompt, review, constraints, canvas) is approved only when
    its set is; a standalone one (the preamble) is checked on its own text."""
    if doc.set_id:
        ds = db.get(DesignSet, doc.set_id)
        if ds is not None:
            return for_design_set(db, ds)
    # A cite nobody can place is linked to nobody, never to the PRD that shares its id.
    cited = None if _cites_another_holder(db, doc) else doc.prd_id
    return assess(db, cited, [_doc_text(doc)], project_id=doc.project_id)


def approved(db: Session, doc: Document) -> bool:
    return for_document(db, doc)["approved_to_build"]
