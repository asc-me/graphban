"""What Specs shows (GRPH-P66).

`library` is the one list the Specs page reads (GRPH-1318): PRD rows, the preamble,
design-set documents, (GRPH-2997) reference documents and link contracts, (GRPH-3257)
ideas, and (GRPH-3271) system specs with their live and newer versions, with each PRD's
sync fact and no document bodies. `prd_facts`,
`preamble_view`, and `design_set_view` are the Spec reader (GRPH-1319), and `reference_view`
is its read of one reference document or idea (GRPH-2998). Every write goes
through the owning service (`prds`, `design_sets`, `documents`); nothing here writes.
`sync_storage.status` may create an empty config row on its first read. That is the only
side effect, and this module never runs a sync.

The body of a document has three honest states, never two: `stored` (the text, whose hash
matches the row — including an empty body), `pending` (the row exists, its body has not
landed), and `unreadable` (what is held does not hash to the row). A pending or unreadable
body is never returned as an empty string, because a blank reader reads as an empty spec.
"""
from __future__ import annotations

from sqlalchemy import or_, select
from sqlalchemy.orm import Session

from app import errors
from app.hashing import content_hash
from app.models import DesignAcceptance, DesignSet, Document
from app.services import citations as citations_svc
from app.services import design_sets as design_svc
from app.services import diagrams as diagrams_svc
from app.services import documents as documents_svc
from app.services import prds as prd_svc
from app.services import spec_pull


def _body(text: str | None, digest: str, blob_status: str = "none") -> dict:
    if not digest:
        return {"body_state": "absent", "body": None}  # nothing has been written yet
    if blob_status == "pending":
        return {"body_state": "pending", "body": None}
    if text is None or content_hash(text) != digest:
        return {"body_state": "unreadable", "body": None}
    return {"body_state": "stored", "body": text}


def _reassemble(doc: Document) -> str:
    """The preamble text as `documents.extract` cut it. The row keeps sections, not the raw
    upload, so this matches `content_hash` only when the author's text was already in this
    shape; otherwise the body is `unreadable` and the sections are still returned."""
    parts = []
    for c in sorted((c for c in doc.chunks if c.governing), key=lambda c: c.ordinal):
        parts.append(f"## {c.heading}\n{c.text}" if c.heading else c.text)
    return "\n\n".join(parts)


def prd_facts(db: Session, project_id: str, prd_id: str) -> dict:
    """Hashes for the reader's header, and the PRD's design set when one exists."""
    # Inside the project: a stored id two projects share names nobody by itself (GRPH-2537).
    prd = prd_svc.get_prd(db, prd_id, project_ids=[project_id])
    if prd is None or prd.project_id != project_id:
        raise errors.NotFound(f"prd not found in this project: {prd_id}")
    base = prd_svc.baseline_of(db, prd.id, project_id=project_id)
    ds = db.scalars(select(DesignSet).where(
        DesignSet.project_id == project_id, DesignSet.prd_id == prd.id)
        .order_by(DesignSet.created_at.desc())).first()
    return {
        "prd_id": prd.id, "status": prd.status, "version": prd.version,
        "content_hash": content_hash(prd.body or ""),
        # None is "no baseline", which the reader labels — never an empty hash.
        "baseline_hash": content_hash(base.body) if base is not None else None,
        "baseline_version": base.version if base is not None else None,
        "design_set": design_set_view(db, project_id, ds.id) if ds is not None else None,
        # The specs this PRD's approvals relied on and produced (GRPH-3261). A cited
        # idea was never linked, so it is not here: citing is not relying.
        "specs": documents_svc.specs_for_prd(db, prd.id, prd.project_id),
        # Live drafts this PRD holds now (GRPH-3273). `specs` is only what an approval
        # recorded, so a draft before approval is not in that list.
        "drafts": documents_svc.drafts_for_prd(db, prd),
    }


def _preamble_rows(db: Session, project_id: str) -> list[Document]:
    return list(db.scalars(select(Document).where(
        Document.project_id == project_id, Document.kind == "preamble",
        Document.set_id == "", Document.screen == "").order_by(Document.version)))


def preamble_view(db: Session, project_id: str) -> dict | None:
    """The governing preamble, its versions, and the sets that pin an older one. None when
    the project has no preamble row: the reader says not found."""
    rows = _preamble_rows(db, project_id)
    current = next((r for r in reversed(rows) if r.governing), None)
    if current is None:
        return None
    sets = db.scalars(select(DesignSet).where(DesignSet.project_id == project_id)).all()
    pinned_old = [
        {"id": s.id, "prd_id": s.prd_id, "status": s.status,
         "stale_reason": s.stale_reason if s.status == "stale" else "",
         "preamble_version": s.preamble_version}
        for s in sets
        if s.preamble_version and s.preamble_version != current.version
    ]
    return {
        "id": current.id, "version": current.version, "title": current.title,
        "cites_prd_id": current.prd_id, "prd_hash": current.prd_hash,
        "content_hash": current.content_hash, "created_by": current.created_by,
        "sections": [{"heading": c.heading, "text": c.text}
                     for c in sorted(current.chunks, key=lambda c: c.ordinal) if c.governing],
        **_body(_reassemble(current), current.content_hash, current.blob_status),
        "history": [{"version": r.version, "content_hash": r.content_hash,
                     "created_by": r.created_by, "governing": r.governing} for r in rows],
        "stale_sets": pinned_old,
    }


def _reference_text(doc: Document) -> str | None:
    """The reference document's text, when the row's chunks rebuild it; else None.

    The row keeps `documents.extract`'s sections, not the text as written, and extraction
    drops the spacing around a heading. So two shapes are tried, and a shape counts only
    when it hashes to the row: `documents.body_text` (a heading directly over its text), and
    a blank line after each heading with the pieces of one long section joined back.
    Anything else is not guessed at: the caller says `unreadable` and returns the sections.
    """
    chunks = sorted(doc.chunks, key=lambda c: c.ordinal)
    merged: list[tuple[str, str]] = []
    for c in chunks:
        if merged and c.heading and merged[-1][0] == c.heading:
            merged[-1] = (c.heading, f"{merged[-1][1]}\n\n{c.text}")
        else:
            merged.append((c.heading, c.text))
    spaced = "\n\n".join(f"## {h}\n\n{t}" if h else t for h, t in merged)
    for text in (documents_svc.body_text(doc), spaced):
        if content_hash(text) == doc.content_hash:
            return text
    return None


def _stack_reader_view(db: Session, project_id: str, doc_id: str) -> dict:
    """The generated Stack map, or one saved snapshot, in the reader's shape (GRPH-3276).

    A versionless `@spec:stack` citation opens id `stack`. That is not a stored row, so
    `db.get(Document, "stack")` would 404 and the link would land on nothing.
    """
    got = documents_svc.get_document(db, project_id, doc_id)
    rows = documents_svc._spec_rows(db, project_id, documents_svc.STACK_SLUG)
    generated = bool(got.get("generated"))
    body = got.get("body") or ""
    digest = got.get("content_hash") or content_hash(body)
    history = [{"id": documents_svc.STACK_SLUG, "version": 0, "content_hash": digest,
                "created_by": "", "current": generated, "status": "generated",
                "spec_version": "", "version_state": ""}]
    history.extend({"id": r.id, "version": r.version, "content_hash": r.content_hash,
                    "created_by": r.created_by, "current": (not generated and r.id == got["id"]),
                    "status": r.status,
                    "spec_version": documents_svc.spec_label(r),
                    "version_state": documents_svc.reader_version_state(r)} for r in rows)
    shown = None if generated else next((r for r in rows if r.id == got["id"]), None)
    return {
        "id": got["id"], "kind": documents_svc.SYSTEM_SPEC, "title": got.get("title") or "Stack map",
        "version": got.get("version") or 0,
        "status": "generated" if generated else got.get("status"),
        "spec_version": "" if generated else (got.get("spec_version") or ""),
        "version_state": "" if generated or shown is None else documents_svc.reader_version_state(shown),
        "prd_id": None, "slug": documents_svc.STACK_SLUG,
        "content_hash": digest, "created_by": got.get("created_by") or "",
        "sections": [{"heading": c.get("heading") or "", "text": c.get("text") or ""}
                     for c in (got.get("chunks") or [])],
        **_body(body, digest, "none"),
        "history": history,
        "cited_by": got.get("cited_by"),
        "cited_by_state": got.get("cited_by_state") or "built",
    }


def reference_view(db: Session, project_id: str, doc_id: str) -> dict:
    """One reference document as the reader shows it (GRPH-2998): the body state, the body
    when it hashes to its row, the sections the row holds, and every version of its title.

    `documents.get_document` is the agent read and returns any kind. This one is the person's
    read and serves `reference` only: a contract is read through its link, and the preamble
    and set constraints have their own views. Another project's id, or another kind, is
    NotFound. `history` is oldest first; `current` marks the newest version, which is the one
    search reads, and each row's `id` opens that version here.
    """
    if doc_id == documents_svc.STACK_SLUG or doc_id.startswith(documents_svc.STACK_SLUG + "@"):
        return _stack_reader_view(db, project_id, doc_id)
    doc = db.get(Document, doc_id)
    readable = (documents_svc.REFERENCE, documents_svc.SYSTEM_SPEC)
    if doc is None or doc.project_id != project_id or doc.kind not in readable:
        raise errors.NotFound(f"reference document not found in this project: {doc_id}")
    ident = Document.slug == doc.slug if doc.kind == documents_svc.SYSTEM_SPEC else (
        Document.screen == doc.screen)
    rows = list(db.scalars(select(Document).where(
        Document.project_id == project_id, Document.kind == doc.kind,
        Document.set_id == doc.set_id, ident,
    ).order_by(Document.version)))
    newest = rows[-1].id if rows else doc.id
    spec = doc.kind == documents_svc.SYSTEM_SPEC
    # An as-built acceptance (GRPH-3269): the reader shows who accepted and the commit the
    # spec was written against, the same fields `get_document` returns. Omitted when absent
    # — a version locked by a PRD's approval was grilled, not accepted as built. relayed_by
    # shows only when an agent passed the act on; a signed-in acceptance has no relay.
    accepted = ({"accepted_by": doc.accepted_by, "accepted_commit": doc.accepted_commit,
                 **({"relayed_by": doc.relayed_by} if doc.relayed_by else {})}
                if doc.accepted_by else {})
    return {
        "id": doc.id, "kind": doc.kind, "title": doc.title, "version": doc.version,
        # A system spec's lifecycle state and `major.minor` (GRPH-3261): the reader tells
        # an idea from a draft from a locked version, and shows the spec number, not the
        # row counter. Other kinds carry their row status and an empty spec number.
        "status": doc.status,
        "spec_version": documents_svc.spec_label(doc) if spec else "",
        **({"version_state": documents_svc.reader_version_state(doc),
            "slug": doc.slug} if spec else {}),
        "prd_id": doc.prd_id,
        "content_hash": doc.content_hash, "created_by": doc.created_by,
        **accepted,
        "sections": [{"heading": c.heading, "text": c.text}
                     for c in sorted(doc.chunks, key=lambda c: c.ordinal)],
        **_body(_reference_text(doc), doc.content_hash, doc.blob_status),
        "history": [{"id": r.id, "version": r.version, "content_hash": r.content_hash,
                     "created_by": r.created_by, "current": r.id == newest,
                     "status": r.status,
                     "spec_version": documents_svc.spec_label(r) if spec else "",
                     **({"version_state": documents_svc.reader_version_state(r),
                         "prd_id": r.prd_id} if spec else {})}
                    for r in rows],
        # GRPH-3008: the same `cited_by` list `get_document` returns; null while not built.
        **citations_svc.cited_by_document(db, doc),
    }


def _prompt_state(db: Session, ds: DesignSet, screen: str) -> str:
    latest = design_svc._latest_prompt(db, ds.id, screen)
    if latest is None:
        return "none"
    if latest.status == "stale":
        return "stale"
    return "accepted" if latest.accepted else "compiled"


def design_set_view(db: Session, project_id: str, set_id: str) -> dict:
    """One set as the reader shows it: constraints body, acceptance, and per screen whether
    a compile would be refused and the state of its latest prompt."""
    out = design_svc.get_design_set(db, project_id, set_id)
    ds = db.get(DesignSet, set_id)
    screens = []
    for s in ds.screens:
        why = []
        if ds.status == "frozen":
            why.append("the set is frozen: its PRD is closed")
        screens.append({"screen": s.screen, "tier": s.tier, "tier_confirmed": s.tier_confirmed,
                        "prompt": _prompt_state(db, ds, s.screen),
                        "compile_refused": why})
    accepted = db.scalars(select(DesignAcceptance).where(
        DesignAcceptance.design_set_id == ds.id, DesignAcceptance.kind == "constraints")
        .order_by(DesignAcceptance.id)).all()
    return {
        "id": out["id"], "prd_id": out["prd_id"], "status": out["status"],
        "stale_reason": out.get("stale_reason", ""),
        "constraints_hash": ds.constraints_hash, "constraints_accepted": ds.constraints_accepted,
        "preamble_version": ds.preamble_version,
        **_body(ds.constraints_body, ds.constraints_hash),
        "screens": screens,
        "history": [{"constraints_hash": a.prompt_hash, "person": a.person,
                     "relayed_by": a.relayed_by,
                     "current": a.prompt_hash == ds.constraints_hash} for a in accepted],
    }


def _conflict_fact(detail: dict) -> dict:
    """Hashes and the file's name, length, and path. Never either body."""
    return {
        "ledger_hash": detail["ledger_hash"],
        "file_hash": detail["file_hash"],
        "file_name": detail["file_name"],
        "byte_length": detail["byte_length"],
        "path": detail["path"],
    }


def library(db: Session, project_id: str) -> dict:
    """One list for the Specs page.

    PRD rows carry the live hash, the baseline hash (null when there is none), and the
    sync state from `sync_storage.status`. A conflict row also carries the ledger hash,
    the file hash, and the path. The preamble is null when the project has none — this
    list does not 404 for that. Design-set rows are set constraints and screen prompts.
    No body text is included. `conflict_ids` is only rows whose sync state is conflict:
    a failed export or a file the box could not read is not one of them.
    """
    # Imported here: sync_storage is a reader of prds, and this module is too.
    from app.services import sync_storage

    storage = sync_storage.frozen_status(db, project_id)
    sync_by = {r["prd_id"]: r for r in storage["rows"]}
    report = storage.get("report") or {}
    details = {
        d["prd_id"]: _conflict_fact(d)
        for d in (report.get("conflict_details") or [])
    }
    prd_rows = []
    prd_keys: dict[str, str] = {}
    for prd in prd_svc.list_prds(db, project_id=project_id):
        prd_keys[prd.id] = prd.key
        base = prd_svc.baseline_of(db, prd.id, project_id=prd.project_id)
        state = sync_by.get(prd.id, {}).get("sync_state", "unknown")
        prd_rows.append({
            "id": prd.key,
            "title": prd.title,
            "version": prd.version,
            "status": prd.status,
            "content_hash": content_hash(prd.body or ""),
            "baseline_hash": content_hash(base.body) if base is not None else None,
            "baseline_version": base.version if base is not None else None,
            "sync_state": state,
            # Only a real conflict carries file facts. A ledger-newer or unreadable row does not.
            "conflict": ({**details[prd.id], "prd_id": prd.key}
                         if state == "conflict" and prd.id in details else None),
        })
    pre = preamble_view(db, project_id)
    preamble = None if pre is None else {
        "id": pre["id"],
        "title": pre["title"] or "Preamble",
        "version": pre["version"],
        "content_hash": pre["content_hash"],
    }
    documents = []
    sets = db.scalars(
        select(DesignSet).where(DesignSet.project_id == project_id).order_by(DesignSet.created_at)
    ).all()
    for ds in sets:
        documents.append({
            "kind": "constraints",
            "set_id": ds.id,
            "prd_id": ds.prd_id,
            "screen": "",
            "title": "Set constraints",
            "status": "accepted" if ds.constraints_accepted else "not accepted",
            "hash": ds.constraints_hash,
            "set_status": ds.status,
        })
        for screen in ds.screens:
            documents.append({
                "kind": "screen",
                "set_id": ds.id,
                "prd_id": ds.prd_id,
                "screen": screen.screen,
                "title": screen.screen,
                "status": _prompt_state(db, ds, screen.screen),
                "hash": screen.prompt_hash or "",
                "set_status": ds.status,
            })
    return {
        "prds": prd_rows,
        "preamble": preamble,
        "documents": documents,
        "conflict_ids": [p["id"] for p in prd_rows if p["sync_state"] == "conflict"],
        "remote_prds": spec_pull.list_remote(db, project_id),
        "documents_other": _other_documents(db, project_id, prd_keys),
        "ideas": _ideas(db, project_id),
        "specs": _library_specs(db, project_id),
    }


def _other_documents(db: Session, project_id: str, prd_keys: dict[str, str]) -> list[dict]:
    """Reference documents and link contracts (GRPH-2997). No bodies.

    A reference row is the newest version of each title. Its `prd_id` (GRPH-2999) is the
    rendered key of the PRD it is filed against, as the PRD rows show it, or null when it is
    filed against no PRD of this project; the Specs page counts a PRD's references from it. A contract row is the governing
    contract on each live link this project is an end of; `owner` is true when this project
    holds the document (the link's `to` side). A link with no contract adds no row. A removed
    link adds no row, even though its document is kept.
    """
    from app.models import ProjectLink
    from app.services import project_links as links_svc

    latest: dict[str, Document] = {}
    for doc in db.scalars(select(Document).where(
        Document.project_id == project_id, Document.kind == "reference",
    ).order_by(Document.version)):
        latest[doc.title] = doc
    rows = [{
        "kind": "reference",
        "id": doc.id,
        "title": doc.title,
        "version": doc.version,
        "content_hash": doc.content_hash,
        "prd_id": prd_keys.get(doc.prd_id) if doc.prd_id else None,
    } for doc in sorted(latest.values(), key=lambda d: d.title)]
    links = db.scalars(select(ProjectLink).where(
        or_(ProjectLink.from_project_id == project_id,
            ProjectLink.to_project_id == project_id),
        ProjectLink.removed_at.is_(None),
    ).order_by(ProjectLink.id)).all()
    for link in links:
        doc = links_svc.load_contract(db, link, missing="soft")
        if doc is None:
            continue
        rows.append({
            "kind": "contract",
            "id": doc.id,
            "title": doc.title or "Contract",
            "version": doc.version,
            "content_hash": doc.content_hash,
            "link_id": link.id,
            "from_project_id": link.from_project_id,
            "to_project_id": link.to_project_id,
            "owner": doc.project_id == project_id,
        })
    return rows


def _ideas(db: Session, project_id: str) -> list[dict]:
    """Newest version of each system-spec idea (GRPH-3257). No bodies.

    An idea has no PRD. Empty is `[]`: the project has none, not that nobody looked.
    """
    latest: dict[str, Document] = {}
    for doc in db.scalars(select(Document).where(
        Document.project_id == project_id, Document.kind == documents_svc.SYSTEM_SPEC,
        Document.status == documents_svc.IDEA, Document.prd_id.is_(None),
    ).order_by(Document.version)):
        latest[doc.slug] = doc
    return [{
        "kind": "system_spec",
        "id": doc.id,
        "slug": doc.slug,
        "title": doc.title,
        "version": doc.version,
        "content_hash": doc.content_hash,
        "status": doc.status,
        "diagram_type": diagrams_svc.diagram_type(documents_svc.body_text(doc)),
    } for doc in sorted(latest.values(), key=lambda d: d.slug)]


def _library_specs(db: Session, project_id: str) -> list[dict]:
    """One row per system-spec slug that has a locked version or a draft (GRPH-3271).

    `live` is the row whose spec_state is live (GRPH-3268), or null when none is.
    `newer` holds the approved and draft rows above that live version, never a
    superseded one. A PRD has one current draft of a spec, its newest save: `newer`
    holds that one row per PRD, not one per save, and two PRDs drafting the same spec
    are two entries. A slug whose only rows are ideas is not listed here: `_ideas`
    already has it. A draft with no lock is listed, with `live` null, so it is
    not dropped from both lists.

    `diagram_type` is `diagrams.diagram_type` of the version shown: one type for the
    document, however many diagrams it holds.
    """
    slugs = sorted({
        slug for slug in db.scalars(select(Document.slug).where(
            Document.project_id == project_id,
            Document.kind == documents_svc.SYSTEM_SPEC,
        )) if slug
    })
    out = []
    for slug in slugs:
        rows = documents_svc._spec_rows(db, project_id, slug)
        lock, _is_live = documents_svc.live_or_newest(rows)
        newest_lock = documents_svc._newest_lock(rows)
        # A lock leaves the drafts it settled as DRAFT, older than the locked row.
        drafts = [r for r in rows if r.status == documents_svc.DRAFT
                  and (newest_lock is None or r.version > newest_lock.version)]
        if newest_lock is None and not drafts:
            continue
        # Every save of a draft is a row. Rows are oldest first, so the last one kept
        # for a PRD is its current draft.
        current_ids = set({r.prd_id: r.id for r in drafts}.values())
        live_row = next(
            (r for r in rows
             if r.status == documents_svc.LOCKED and documents_svc._state_of(r) == "live"),
            None,
        )
        live_key = (documents_svc._version_key(documents_svc.spec_label(live_row))
                    if live_row is not None else None)
        newer = []
        for r in rows:
            label = documents_svc.spec_label(r)
            if live_key is not None and documents_svc._version_key(label) <= live_key:
                continue
            if r.status == documents_svc.LOCKED:
                state = documents_svc._state_of(r)
                if state in ("live", "superseded"):
                    continue
                newer.append({"id": r.id, "spec_version": label, "status": "approved"})
            elif r.id in current_ids:
                newer.append({"id": r.id, "spec_version": label, "status": "draft"})
        shown = live_row or lock or drafts[-1]
        out.append({
            "kind": "system_spec",
            "slug": slug,
            "title": shown.title,
            "diagram_type": diagrams_svc.diagram_type(documents_svc.body_text(shown)),
            "live": None if live_row is None else {
                "id": live_row.id,
                "spec_version": documents_svc.spec_label(live_row),
                "content_hash": live_row.content_hash,
            },
            "newer": newer,
        })
    return out


def search(db: Session, project_id: str, q: str, kinds: str | None = None,
           status: str | None = None, top_k: int = 20) -> dict:
    """The Specs page search box (GRPH-3000): `documents.search_docs` over REST.

    `kinds` defaults to PRD baselines and draft PRDs. `preamble`, `reference` and `contract`
    are searched only when named, and every hit carries its `kind`, so a non-governing
    document is never read as the spec. A hit carries the document id and the heading the
    reader opens at, plus `title` and, for a PRD, `prd_key`.
    """
    named = documents_svc.parse_kinds(kinds) or documents_svc.DEFAULT_SEARCH_KINDS
    out = documents_svc.search_docs(db, project_id, q, top_k=top_k, kinds=named, status=status)
    # What the page needs to draw a hit beside the list: the PRD's rendered key (the id its
    # row and its reader route use) and the document's title. `search_docs` carries neither.
    from app.models import Prd

    prds: dict[str, Prd | None] = {}
    docs: dict[str, Document | None] = {}
    for hit in out["results"]:
        prd_id, doc_id = hit.get("prd_id"), hit.get("document_id")
        if prd_id:
            if prd_id not in prds:
                prds[prd_id] = db.get(Prd, prd_id)
            if prds[prd_id] is not None:
                hit["prd_key"], hit["title"] = prds[prd_id].key, prds[prd_id].title
        elif doc_id:
            if doc_id not in docs:
                docs[doc_id] = db.get(Document, doc_id)
            if docs[doc_id] is not None:
                hit["title"] = docs[doc_id].title
    return out
