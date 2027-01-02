"""Document record (GRPH-1275 / GRPH-P64).

Ledger rows for the non-PRD governing documents. A PRD stays a PRD: the index reads
`baseline_of` for it and this module never writes a parallel row for the spec.

| kind            | indexed by default                | written by                |
| preamble        | never (stored, not embedded)      | a person (`put_document`) |
| set_constraints | never (stored, not embedded)      | design-set operations     |
| design_prompt   | only once approved to build       | design-set operations     |
| design_review   | only once approved to build       | design-set operations     |
| canvas          | never (blob only)                 | design-set operations     |
| reference       | only with `include_reference`     | a person or an agent key  |
| contract        | never (stored, not embedded)      | `put_contract`            |
| system_spec     | live by default; ideas and drafts | a person or an agent key  |
|                 | only with include_drafts          |                           |

A `reference` row (GRPH-1495) is a review, analysis or audit. It is never governing: default
search excludes it and says so, and an opted-in hit carries `kind: "reference"`. A new body for
the same title is a new version; older versions stay readable through `get_document`.

A `system_spec` with no PRD is an idea (GRPH-3257, P156). Anyone who can write to the project,
person or agent, can create and change one. It governs nothing. Identity is the slug.
Linking an idea to a PRD makes a draft (GRPH-3258): text, number and history stay, and it
belongs to that one PRD. Unlinking or withdrawing the PRD turns it back into an idea.
Approving the PRD locks the draft at the next major version. A draft is stored under the
PRD's id, whatever reference the write used. A closed PRD, or an approved one with no open
rebaseline, takes no draft. A draft the PRD owns and cannot lock holds its approval.

A system that is already built has no PRD to approve it: a person accepts an idea as built
(`accept_spec`, GRPH-3269, P156) and it locks at the next major version, live at once. The
accepting person and the commit the spec was written against are recorded on the locked row.
An agent may write the idea and cannot accept it: the call with no person named is refused,
a named person who is an agent or a credential is refused, and the name must resolve to a
real user with write on the project — an invented person is refused too. When an agent
relays a real member's acceptance, `relayed_by` records the credential that passed it on.
Accepting requires a Rules section (`_refuse_no_rules`, GRPH-3270) and at least one diagram
that can be a spec (`_refuse_no_diagram`, GRPH-3334): an idea missing either is refused
naming it. The same act corrects a live spec that turned out to be wrong: a changed
idea save above the lock starts a correction idea (GRPH-3270, P156) — a new row, never an
edit of the lock — whether that lock came from a PRD approval or from accepting an idea as
built. While a PRD holds a draft of the same spec, an idea save naming the live version as
its base still starts a correction and leaves the PRD's draft alone (GRPH-3334). Accepting the correction supersedes the wrong version, which stays in the history
unchanged while a PRD draft based on it is left stale. An idea whose text matches the live
lock is refused: a new major version always means something changed. An idea numbered on an
older line than the live lock is refused naming both versions (GRPH-3338): it was edited
from an older version, so accepting it would replace what is live with a text nobody
rebased. The next major is the one above the newest locked version, on both the accept and
the approval path, so two locked versions of one spec never carry the same number.

Whether a save changed the text is one comparison, `spec_text_hash` (GRPH-3259): trailing
spaces on a line and the line-ending style are ignored, and nothing else is. An idea or a
new spec starts at 0.1; each save that changes the text is the next minor, and saving the
same text stores no version. A save can name the `base` version it was edited from; a base
that is not the version there now is refused naming the newer one (GRPH-3261).

The rest of the lifecycle (GRPH-3261, P156): a PRD that changes an approved spec opens a
draft from the locked version (1.0 becomes 1.1, 1.2, then 2.0 on approval), and two PRDs
can draft from the same approved base at once — minors are allocated across the whole spec
and never reused. A draft whose base is older than the newest approved version holds its
PRD's approval, naming both versions. A draft identical to its base locks no new version:
the approval records the PRD as relying on the base (`prd_specs`, read by `specs_for_prd`).
Approval also pins every `@spec:` citation in the PRD's body to an exact version — a
versionless citation pins the live version at that moment (GRPH-3263). A rebaseline
rewrites those citation pins from the new body and keeps the lock rows, so a removed
citation drops and `_settled_through` still sees how far each approval settled.
`specs_for_prd` reports every version the latest approval relied on, plus the version
the PRD produced, with the live version and how many majors behind it the pinned one
is; those move when a later version locks, while the pinned versions move only through
a rebaseline. Each row also carries `version_state`: `approved`, `live` or `superseded`
for the recorded `version` itself, empty when that version cannot be read.
A cited idea is never linked, so citing neither locks it nor records reliance.

A PRD can rely on a spec in another project reached by a live link (GRPH-3264), cited
`@spec:<project>/<slug>@<version>` where `<project>` is the home project's tag. Approval
pins that version like a local one and records the home project (`prd_specs.spec_project`),
so `specs_for_prd` reads its live version and behind flag from there. With no live link the
citation is unresolved `no link to that project` and pins nothing. A spec in another project
is never drafted or owned here: a `<project>/<slug>` slug is refused, and a change is a PRD
in the project that owns it.

Above an approved version each PRD has its own line of drafts, and a withdrawn PRD leaves
its drafts as ideas. A write for one PRD never changes another PRD's rows or anything at or
before a locked version: linking takes only the idea rows above the newest lock, unlinking
names its PRD, and approval locks the PRD's own newest draft whatever else sits above it.
A draft an approval already settled (it was locked, or it matched its base) is history.

The Stack map is a generated spec with the reserved slug `stack` (GRPH-3280, P156). Nobody
edits it: `put_document` refuses that slug. `get_document` with slug `stack` returns the
current Markdown export, including the gap lines an unmapped or stale map states at the top.
A person or a project-write key saves the current map as the next snapshot (GRPH-3278).

Absence is never reported as clean: an empty default search says drafts were excluded.
"""
# area: core
from __future__ import annotations

import hashlib
import logging
import re
import uuid
from itertools import zip_longest

from sqlalchemy import delete, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app import errors
from app.hashing import content_hash
from app.models import Document, DocumentChunk, Item, Prd, PrdSpec, Project
from app.services import citations as citations_svc
from app.services import handles
from app.services import prds as prd_svc
from app.services import spec_alignment
from app.spec_store import Unreadable

logger = logging.getLogger("graphban.documents")

KINDS = ("preamble", "set_constraints", "design_prompt", "design_review", "canvas", "reference",
         "contract", "system_spec")
# Only these may be written through `put_document`; the rest belong to the design-set
# operations, so a general ingest can never mint a governing prompt or review.
PUT_KINDS = ("preamble", "reference", "system_spec")
# Nothing is accepted by a person any more (GRPH-1368). A non-PRD document is searchable only
# when `spec_alignment` says its set (or it) is approved to build.
ACCEPT_GATED: tuple[str, ...] = ()
DESIGN_DOCS = ("design_prompt", "design_review")
# Stored with chunks for `get_document`, but outside the searchable corpus and never embedded.
NEVER_INDEXED = ("canvas", "preamble", "set_constraints", "contract")
# A link contract (GRPH-2580). One lineage per link: `set_id` is the link id, `screen` is "".
CONTRACT = "contract"
# Chunked and searchable, but only on request and never as the spec.
REFERENCE = "reference"
# A system spec (P156). With no PRD it is an idea: never governing, never handed to a builder.
SYSTEM_SPEC = "system_spec"
IDEA = "idea"
DRAFT = "draft"
LOCKED = "approved"
# The generated Stack map. Reserved: never stored as an idea, never written by put_document.
STACK_SLUG = "stack"
# `auth-flow`: lowercase letters, digits, hyphens; no leading, trailing or doubled hyphen.
_SLUG = re.compile(r"^[a-z0-9]+(?:-[a-z0-9]+)*$")
# `<project>/auth-flow`: the cross-project citation form (GRPH-3264). A spec in another
# project is relied on, never drafted here, so a write naming this shape is refused.
_CROSS_PROJECT_SLUG = re.compile(r"^[A-Za-z][A-Za-z0-9]{1,3}/")
# Rows whose chunks stay readable after `governing` is cleared, like a reference.
_KEPT_TEXT = (REFERENCE, SYSTEM_SPEC)
BLOB_STATUSES = ("none", "pending", "stored")
# Bumped when chunking changes. Stored on every chunk; re-extraction is explicit.
EXTRACTOR_VERSION = "1"
# GRPH-3390: a system spec stores each section exactly as written, so `body_text` rebuilds
# the saved text. Reference documents keep extractor 1: search still splits and strips them.
EXACT_EXTRACTOR_VERSION = "2"
_HEADING = re.compile(r"^##\s+(.*\S)\s*$")
# A vector match below this cosine is a weak neighbour, not a hit: a chunk whose text holds
# every query term ranks ahead of it (GRPH-3001).
SIMILARITY_FLOOR = 0.3


def new_id() -> str:
    return f"DOC-{uuid.uuid4().hex[:10]}"


def indexed(db: Session, doc: Document, *, include_design: bool = False) -> bool:
    """Whether search may return this row's chunks."""
    if doc.kind in NEVER_INDEXED or not doc.governing:
        return False
    return include_design and spec_alignment.approved(db, doc)


def _split_pieces(text: str, limit: int) -> list[tuple[str, str]]:
    """(joiner, piece) pairs: pieces no longer than `limit`, cut on paragraphs (a lone
    paragraph over the limit is cut hard — the embedder would clamp it to its head anyway).
    `joiner` is the text actually cut between a piece and the one before it ("" for the first
    piece and after a hard cut), so `"".join(joiner + piece)` is `text`."""
    if len(text) <= limit:
        return [("", text)]
    parts = re.split(r"(\n\s*\n)", text)  # paragraph, separator, paragraph, ...
    out: list[tuple[str, str]] = []
    cur = ""
    cur_join = ""
    nxt_join = ""  # what separated the next piece from the one before it
    for k in range(0, len(parts), 2):
        para = parts[k]
        sep = parts[k - 1] if k else ""  # what sat before this paragraph
        while len(para) > limit:
            if cur:
                out.append((cur_join, cur))
                cur, nxt_join = "", sep
                sep = ""
            out.append((nxt_join, para[:limit]))
            nxt_join = ""
            sep = ""
            para = para[limit:]
        if cur and len(cur) + len(sep) + len(para) > limit:
            out.append((cur_join, cur))
            cur, nxt_join = "", sep
            sep = ""
        if cur:
            cur = f"{cur}{sep}{para}"
        else:
            cur, cur_join = para, nxt_join
    if cur:
        out.append((cur_join, cur))
    # Keep whitespace-only pieces: a hard cut can land on a run of spaces, and
    # dropping them would lose those characters from the rebuilt body.
    return out


def _split_long(text: str, limit: int) -> list[str]:
    return [p for _, p in _split_pieces(text, limit)]


def _extract_joined(body: str) -> list[tuple[str, str, str | None]]:
    """(heading, text, joiner) per piece; `joiner` is None for the first piece of a section and
    the text cut between it and the previous piece for a continuation."""
    from app.config import settings

    sections: list[tuple[str, str]] = []
    head, buf = "", []
    for line in (body or "").splitlines():
        m = _HEADING.match(line)
        if m:
            if "".join(buf).strip():
                sections.append((head, "\n".join(buf).strip()))
            head, buf = m.group(1), []
        else:
            buf.append(line)
    if "".join(buf).strip():
        sections.append((head, "\n".join(buf).strip()))
    limit = max(1, int(settings.embed_max_chars))
    return [(h, piece, None if i == 0 else joiner)
            for h, t in sections for i, (joiner, piece) in enumerate(_split_pieces(t, limit))]


def extract(body: str) -> list[tuple[str, str]]:
    """(heading, text) per `## ` section; text before the first heading has heading ''.

    A section longer than the embed input yields several pieces that all cite its heading."""
    return [(h, t) for h, t, _ in _extract_joined(body)]


# A continuation piece of a long section is marked in `extractor_version` (no schema change):
# `<version>+j<hex>`, where `<hex>` is the text cut before it ("" after a hard cut). `body_text`
# joins it to the piece before it, with that text, without repeating the heading.
_CONT_MARK = "+j"


def _cont_joiner(extractor_version: str) -> str | None:
    rest = extractor_version.removeprefix(EXTRACTOR_VERSION)
    if not rest.startswith(_CONT_MARK):
        return None
    try:
        return bytes.fromhex(rest[len(_CONT_MARK):]).decode()
    except ValueError:
        return None


def _vector(text: str) -> list[float] | None:
    """A chunk's vector, or None. The stub embedder is not a meaning (`embed_ok` false), and a
    down provider must not fail the write: the chunk is stored and matched lexically."""
    from app.config import settings
    from app.embeddings import safe_embed

    if settings.embed_provider == "stub":
        return None
    return safe_embed(text)


def _embeddable(db: Session, chunk: DocumentChunk, doc: Document | None) -> bool:
    """Only governing text carries a vector: a PRD baseline, or a prompt / review whose
    design set is approved to build."""
    if doc is None:
        return chunk.kind == "prd"
    return doc.kind in DESIGN_DOCS and spec_alignment.approved(db, doc)


def extract_exact(body: str) -> list[tuple[str, str]]:
    """(heading, text) per `## ` section with nothing dropped.

    `heading` is the same stripped name `extract` stores (`## Rules  ` and `##  Rules` are
    both `Rules`). `text` is every character after `##` on the heading line, plus the rest
    of the section, so joining `##{text}` (or `text` when heading is empty) gives `body`.
    """
    out: list[tuple[str, str]] = []
    head, buf = "", []
    for line in (body or "").splitlines(keepends=True):
        bare = line.rstrip("\r\n")
        m = _HEADING.match(bare)
        if m:
            if head or buf:
                out.append((head, "".join(buf)))
            head, buf = m.group(1), [line[2:]]
        else:
            buf.append(line)
    if head or buf:
        out.append((head, "".join(buf)))
    return out


def _exact_row(doc: Document) -> bool:
    chunks = list(doc.chunks)
    return (doc.kind == SYSTEM_SPEC and bool(chunks)
            and all(c.extractor_version == EXACT_EXTRACTOR_VERSION for c in chunks))


def _chunk(doc: Document, body: str) -> None:
    """Store the row's extracted text. No vector here: a write is not an acceptance, and
    `embed_document` runs when a prompt or review becomes governing."""
    if doc.kind == SYSTEM_SPEC:
        for i, (heading, text) in enumerate(extract_exact(body) or [("", body or "")]):
            doc.chunks.append(DocumentChunk(
                project_id=doc.project_id, kind=doc.kind, ordinal=i, heading=heading, text=text,
                version=str(doc.version or ""), content_hash=content_hash(text),
                extractor_version=EXACT_EXTRACTOR_VERSION, governing=True, embedding=None))
        return
    for i, (heading, text, joiner) in enumerate(_extract_joined(body) or [("", body or "", None)]):
        mark = "" if joiner is None else _CONT_MARK + joiner.encode().hex()
        doc.chunks.append(DocumentChunk(
            project_id=doc.project_id, kind=doc.kind, ordinal=i, heading=heading, text=text,
            version=str(doc.version or ""), content_hash=content_hash(text),
            extractor_version=EXTRACTOR_VERSION + mark, governing=True, embedding=None))


def embed_document(db: Session, doc: Document) -> int:
    """Embed a design_prompt / design_review's chunks once its set is approved to build.
    Anything else is left without a vector. Returns the number of chunks embedded; the caller
    commits."""
    if doc.kind not in DESIGN_DOCS or not spec_alignment.approved(db, doc):
        return 0
    for c in doc.chunks:
        c.embedding = _vector(c.text)
    return len(doc.chunks)


def _prd_chunks(prd: Prd):
    """This PRD's chunks. A stored id is unique per project only (GRPH-2537), so the project
    is part of the match: another project's `PRD-2` keeps its own chunks."""
    return select(DocumentChunk).where(
        DocumentChunk.kind == "prd", DocumentChunk.project_id == prd.project_id,
        DocumentChunk.prd_id == prd.id)


def index_prd_baseline(db: Session, prd: Prd) -> int:
    """(Re)index the PRD's governing baseline as chunks. Runs when a baseline is frozen — not
    on a draft save. Idempotent for an unchanged baseline; an older baseline's chunks stay as
    `superseded`. Returns the number of chunks written.

    Takes the row, not an id: looking up a stored id two projects share finds nobody, and the
    baseline was then never indexed (GRPH-2804)."""
    base = prd_svc.baseline_of(db, prd.id, project_id=prd.project_id)
    if base is None:
        return 0
    digest = content_hash(base.body)
    live = list(db.scalars(_prd_chunks(prd).where(DocumentChunk.governing.is_(True))))
    if live and live[0].content_hash == digest:
        return 0
    for c in live:
        c.governing = False
    pieces = extract(base.body) or [("", base.body or "")]
    for i, (heading, text) in enumerate(pieces):
        db.add(DocumentChunk(
            project_id=prd.project_id, kind="prd", prd_id=prd.id, ordinal=i, heading=heading,
            text=text, version=base.version, content_hash=digest,
            extractor_version=EXTRACTOR_VERSION, governing=True, embedding=_vector(text)))
    db.commit()
    return len(pieces)


def drop_prd_chunks(db: Session, prd: Prd) -> None:
    """The baseline was removed (approval invalidated): its chunks no longer govern anything."""
    for c in db.scalars(_prd_chunks(prd)):
        db.delete(c)
    db.commit()


def index_missing_baselines(db: Session) -> int:
    """Index every PRD whose baseline the index has not seen."""
    return sum(index_prd_baseline(db, prd) for prd in db.scalars(select(Prd)).all())


def backfill_embeddings(db: Session) -> int:
    """Re-embed governing chunks from their stored text (after an EMBED_DIM or provider
    change), after indexing any baseline the index has not seen. A chunk outside the embedded
    corpus (preamble, set constraints, unaccepted prompt) is cleared, not embedded."""
    index_missing_baselines(db)
    n = 0
    for c, doc in db.execute(select(DocumentChunk, Document).outerjoin(
            Document, DocumentChunk.document_id == Document.id)).all():
        if _embeddable(db, c, doc):
            c.embedding = _vector(c.text)
            n += 1
        else:
            c.embedding = None
    db.commit()
    return n


def _may_cite(db: Session, project_id: str, prd_project_id: str) -> bool:
    """A preamble cites a PRD in its own project, or in another project of the same org
    (GRPH-1307): the visual system has one owner. No org means no cross-project layer — two
    orgless projects are not one tenant, so neither may cite the other."""
    if prd_project_id == project_id:
        return True
    mine, theirs = db.get(Project, project_id), db.get(Project, prd_project_id)
    return bool(mine and theirs and mine.org_id and mine.org_id == theirs.org_id)


def put_reference(
    db: Session, *, project_id: str, body: str, title: str, prd_id: str | None = None,
    item_id: str | None = None, created_by: str = "",
) -> dict:
    """Write a non-governing reference document. Same title in the project = next version."""
    from app.models import Item
    from app.services import keys

    title = (title or "").strip()
    if not title:
        raise errors.Validation("title is empty", hint="a reference document is versioned by title")
    if not (body or "").strip():
        raise errors.Validation("body is empty", hint="a reference document needs text")
    rid = None
    if prd_id:
        prd = prd_svc.get_prd(db, prd_id, project_ids=[project_id])
        if prd is None or prd.project_id != project_id:
            raise errors.Validation(f"prd not found in this project: {prd_id}")
        rid = prd.id
    iid = None
    if item_id:
        iid = keys.resolve_item(db, item_id) or item_id
        item = db.get(Item, iid)
        if item is None or item.project_id != project_id:
            raise errors.Validation(f"item not found in this project: {item_id}")
    digest = content_hash(body)
    rows = list(db.scalars(select(Document).where(
        Document.project_id == project_id, Document.kind == REFERENCE,
        Document.set_id == "", Document.screen == title).order_by(Document.version)))
    if rows and rows[-1].content_hash == digest and rows[-1].prd_id == rid \
            and rows[-1].item_id == iid:
        return to_dict(rows[-1])  # same text, same links: not a new version
    # `governing` stays False on the row and on every chunk: a reference document is never the
    # spec, at any version. The newest version is the one search reads; older ones are kept and
    # read by id. The `screen` column carries the title so the (project, kind, set, screen,
    # version) unique identity is per title.
    doc = Document(
        id=new_id(), project_id=project_id, kind=REFERENCE, title=title, screen=title,
        prd_id=rid, item_id=iid, version=(rows[-1].version + 1) if rows else 1,
        status="active", content_hash=digest, governing=False, created_by=created_by)
    _chunk(doc, body)
    for c in doc.chunks:
        c.governing = False
    db.add(doc)
    citations_svc.record_document(db, doc)  # GRPH-3007; never refuses the write
    db.commit()
    return to_dict(doc)


def _next_free_slug(db: Session, project_id: str, slug: str) -> str:
    """`slug` if no system spec holds it, else `slug-2`, `slug-3`, … (GRPH-3272)."""
    if not _spec_rows(db, project_id, slug):
        return slug
    n = 2
    while _spec_rows(db, project_id, f"{slug}-{n}"):
        n += 1
    return f"{slug}-{n}"


def _insert_new_idea(
    db: Session, *, project_id: str, body: str, title: str, slug: str,
    created_by: str, digest: str, identity: str,
) -> dict:
    """Store the first row of a slug that has none. The caller has already checked.

    Raises IntegrityError when another create stored the slug since that check: the row
    is flushed here, before the citations are recorded. The session does not autoflush,
    so without it the first statement to send the row is inside `citations.record`, which
    logs and swallows every failure — the caller would then see a PendingRollbackError
    from the commit and never retry.
    """
    doc = Document(
        id=new_id(), project_id=project_id, kind=SYSTEM_SPEC, title=title, slug=slug,
        screen=slug, prd_id=None, version=1,
        spec_major=0, spec_minor=_next_minor([], 0),
        spec_base="", status=IDEA, content_hash=digest, spec_text_hash=identity,
        governing=False, created_by=created_by)
    _chunk(doc, body)
    for c in doc.chunks:
        c.governing = False
    db.add(doc)
    db.flush()  # a slug taken since the caller's check is refused here, not in citations
    citations_svc.record_document(db, doc)
    db.commit()
    return to_dict(doc)


def put_idea(
    db: Session, *, project_id: str, body: str, title: str, slug: str,
    prd_id: str | None = None, created_by: str = "", base: str = "",
    create: bool = False,
) -> dict:
    """Create or edit a system-spec idea: no PRD, never governing (GRPH-3257).

    Same slug in the project is the next version when the text changed; the same text is
    not a new version. A new title on the same text is stored on the current unlocked
    version. Linking to a PRD is a later write.

    `create=True` (GRPH-3272) always stores a new idea: a taken slug becomes `slug-2`,
    `slug-3`, … so two people creating at once cannot write over each other. Empty `base`
    without `create` still continues the version that is there.

    A changed save above a locked version starts a correction idea (GRPH-3270, P156): a
    new row continuing the lock's major (1.0 -> 1.1), never an edit of the lock, which a
    person can then accept as built at the next major (2.0). This holds whether the lock
    came from a PRD approval or from accepting an idea as built — a live spec that turned
    out to be wrong is corrected the same way (P156 Risks). The locked row itself never
    changes — not even its title — so a same-text save returns it as it is. While a PRD
    holds a draft of the spec, a save naming the live version as its `base` starts the
    correction from the lock and leaves the PRD's draft alone (GRPH-3334); a save with
    no base, or one naming the draft, is refused as linked to the PRD.

    `base` names the `major.minor` the save was edited from (GRPH-3261). When it is not
    the version that is there now, the save is refused naming the newer one: two people
    editing the same idea never overwrite each other.
    """
    if prd_id:
        raise errors.Validation(
            "an idea is not linked to a PRD",
            hint="omit prd_id; linking an idea to a PRD is a later write")
    if not created_by:
        raise errors.Validation("an idea needs a writer")
    slug = _spec_slug(slug)
    title = (title or "").strip()
    if not title:
        raise errors.Validation("title is empty", hint="an idea is listed by title")
    if not (body or "").strip():
        raise errors.Validation("body is empty", hint="an idea needs text")
    digest = content_hash(body)
    identity = spec_text_hash(body)
    if create:
        if (base or "").strip():
            raise errors.Validation(
                "create does not continue a version",
                hint="omit base, or omit create to edit the idea that is there")
        wanted = slug
        for _ in range(64):
            slug = _next_free_slug(db, project_id, wanted)
            if _spec_rows(db, project_id, slug):
                continue
            try:
                return _insert_new_idea(
                    db, project_id=project_id, body=body, title=title, slug=slug,
                    created_by=created_by, digest=digest, identity=identity)
            except IntegrityError:
                db.rollback()
        raise errors.Validation(
            "could not allocate a free idea slug",
            hint="retry; another create took the slug")
    rows = _spec_rows(db, project_id, slug)
    # The idea a save continues is the spec's newest idea above its newest locked
    # version (GRPH-3261) — also when a PRD's draft of the same spec was saved after it.
    ideas = _idea_rows(rows)
    current = ideas[-1] if ideas else (rows[-1] if rows else None)
    lock = _newest_lock(rows)
    if current is not None and current.prd_id and current.status != LOCKED:
        if base and lock is not None and base == spec_label(lock):
            # A correction from the live version (GRPH-3334, P156): naming the lock as
            # the base starts an idea from it and leaves the PRD's draft alone, so the
            # outcome does not depend on who saved first. No base, or one naming the
            # draft, is still refused so nobody forks a draft by accident.
            current = lock
        else:
            raise errors.Validation(
                f"{slug} is linked to a PRD",
                hint=f"{spec_label(current)} is a draft of {current.prd_id}, not an idea; "
                     "save it as that PRD's draft, or unlink it first "
                     "(put_document with unlink=true, slug and prd_id)")
    elif current is not None and base and lock is not None and base == spec_label(lock) \
            and _stale_line(current, lock):
        # The way out of the stale-idea refusal (GRPH-3338): naming the live version as
        # the base starts the correction from the lock, not from the older line the idea
        # sits on — otherwise every later save continues that line and none can accept.
        current = lock
    _check_base(slug, spec_label(current) if current is not None else "", base)
    if current is not None and _same_spec_text(current, identity):
        # Text is the only thing compared (P156). A rename is not a new version: an
        # unlocked row keeps its id and number and takes the new title. A locked version
        # never changes, not even its title (GRPH-3270): a same-text save returns it as is.
        if current.status != LOCKED and title and current.title != title:
            current.title = title
            db.commit()
        return to_dict(current)
    # The number continues the idea's own series (GRPH-3261): an idea left by a withdrawn
    # 2.1 is edited as 2.2, never back at 0.x. Minors are never reused across the spec.
    # Above a lock this is a correction idea (GRPH-3270): a new row, the lock untouched.
    major = current.spec_major if current else 0
    doc = Document(
        id=new_id(), project_id=project_id, kind=SYSTEM_SPEC, title=title, slug=slug,
        screen=slug, prd_id=None, version=(rows[-1].version + 1) if rows else 1,
        spec_major=major, spec_minor=_next_minor(rows, major),
        spec_base="", status=IDEA, content_hash=digest, spec_text_hash=identity,
        governing=False, created_by=created_by)
    _chunk(doc, body)
    for c in doc.chunks:
        c.governing = False
    db.add(doc)
    citations_svc.record_document(db, doc)
    db.commit()
    return to_dict(doc)


def spec_text_hash(text: str) -> str:
    """The identity hash of a spec's text (GRPH-3259, P156): trailing spaces on a line
    and the line-ending style are ignored; everything else is compared as written.

    One rule for saves, approvals and Stack snapshots. An editor that rewrites CRLF or
    trims a line has not changed the spec; re-ordered nodes have, even when the picture
    looks the same. There is no semantic comparison — the text is the only thing compared.
    """
    lines = (text or "").replace("\r\n", "\n").replace("\r", "\n").split("\n")
    return content_hash("\n".join(line.rstrip() for line in lines))


def _same_spec_text(current: Document, identity: str) -> bool:
    if current.spec_text_hash:
        return current.spec_text_hash == identity
    # A row written before the rule holds no identity hash. Its raw digest equals the
    # normalized one only when the stored text was already in that shape, so this can
    # miss a sameness (one extra minor) but never invent one.
    return current.content_hash == identity


def spec_label(doc: Document) -> str:
    return f"{doc.spec_major}.{doc.spec_minor}"


def _check_base(slug: str, current: str, base: str) -> None:
    """A save names the version it was edited from (GRPH-3261). A base that is not the
    version there now is refused naming the newer one, so a second editor's save never
    overwrites the first. Empty base: the caller named none, and the save continues the
    version that is there."""
    if base and base != current:
        raise errors.Validation(
            f"{slug} is at {current or 'no version'}, not {base}",
            hint="a save names the version it was based on; read the newer version and save again")


def _refuse_idea_only(slug: str, body: str) -> None:
    """Linking or starting a system spec draft refuses an idea-only diagram (GRPH-3262,
    P156). A mind map, a freeform sketch, a block with no tag or a tag nobody knows (both
    Freeform), or a tag that does not fit the drawing keeps the whole document an idea.
    The refusal names the block and its type. A later save of the PRD's own linked draft
    is stored and holds the grill instead; an idea with no PRD is never gated."""
    from app.services.diagrams import idea_only_blocks

    bad = idea_only_blocks(body)
    if bad:
        b = bad[0]
        raise errors.Validation(
            f"{slug} cannot be linked or accepted as a spec: block {b['block']} "
            f"({b['drawing']}): {b['reason']}",
            hint="move the idea-only diagram to an idea of its own, or tag the block with a "
                 "type that fits the drawing and can be a spec")


def _refuse_no_rules(slug: str, body: str) -> None:
    """Accepting a spec requires a Rules section (GRPH-3270, P156): the rules that must
    hold. Everything else is free-form and an idea needs none, so the gate runs at
    acceptance, not at the save. The refusal names the missing section."""
    if not any(heading.strip().casefold() == "rules" for heading, _ in extract(body)):
        raise errors.Validation(
            f"{slug} has no Rules section",
            hint="a spec needs a Rules section stating the rules that must hold; "
                 "add a `## Rules` section to the idea before accepting it")


def _refuse_no_diagram(slug: str, body: str) -> None:
    """Accepting a spec requires at least one diagram that can be a spec (GRPH-3334,
    P156 "What a spec contains"). `diagrams.has_spec_diagram` is the one check, shared
    with the grill hold (GRPH-3267). The refusal names the missing diagram; an idea
    needs none, so the gate runs at acceptance, not at the save."""
    from app.services.diagrams import has_spec_diagram

    if not has_spec_diagram(body):
        raise errors.Validation(
            f"{slug} has no diagram that can be a spec",
            hint="a spec needs at least one diagram tagged with a spec type "
                 "(user-flow, auth-flow, logic-flow, architecture, data-model) whose "
                 "tag fits the drawing; add one to the idea before accepting it")


def _version_key(label: str) -> tuple[int, int]:
    """`major.minor` as a comparable pair. Empty is (0, 0): a draft with no approved
    base is older than any approved version."""
    if not label:
        return (0, 0)
    major, _, minor = label.partition(".")
    return (int(major), int(minor or 0))


def _next_minor(rows: list[Document], major: int) -> int:
    """The next minor under `major`, allocated across the whole spec and never reused:
    withdrawn drafts and other PRDs' drafts keep their numbers (GRPH-3261)."""
    return 1 + max((r.spec_minor for r in rows if r.spec_major == major), default=0)


def _spec_slug(slug: str | None) -> str:
    """The slug of a system spec, checked. Every write that stores one calls this.

    A slug becomes a file path (`specs/<slug>/<version>.md`), so nothing but the
    `auth-flow` shape is ever stored. A `<project>/<slug>` slug names a spec in another
    project (GRPH-3264): it is relied on through a citation, never drafted or owned here.
    """
    slug = (slug or "").strip()
    _refuse_stack_slug(slug)
    if _CROSS_PROJECT_SLUG.match(slug):
        raise errors.Validation(
            f"{slug} is a spec in another project",
            hint="a spec in a linked project is read-only here; a change is a PRD in the "
                 "project that owns it. Rely on it with @spec:<project>/<slug>@<version>")
    if not slug or not _SLUG.match(slug):
        raise errors.Validation(
            f"slug is not a spec slug: {slug!r}",
            hint="lowercase letters, digits and hyphens, e.g. auth-flow")
    return slug


def _spec_rows(db: Session, project_id: str, slug: str) -> list[Document]:
    return list(db.scalars(select(Document).where(
        Document.project_id == project_id, Document.kind == SYSTEM_SPEC,
        Document.slug == slug).order_by(Document.version)))


def _newest_lock(rows: list[Document]) -> Document | None:
    """The newest locked version among a slug's rows, or None when none is locked."""
    return next((r for r in reversed(rows) if r.status == LOCKED), None)


def _state_of(doc: Document) -> str:
    """`live`, `superseded` or `approved` for a locked version; empty for any other row."""
    if doc.kind != SYSTEM_SPEC or doc.status != LOCKED:
        return ""
    return doc.spec_state or "approved"


def _supersede_below(rows: list[Document], new: Document) -> None:
    """`new` went live: every older locked version of the slug that is not already
    superseded is superseded now (GRPH-3268). The live version only moves forward."""
    for r in rows:
        if (r is not new and r.status == LOCKED and r.spec_state != "superseded"
                and _version_key(spec_label(r)) < _version_key(spec_label(new))):
            r.spec_state, r.spec_flag = "superseded", ""


def _go_live(rows: list[Document], doc: Document) -> bool:
    """Make one approved version live. When a newer version is already live this one is
    superseded instead and the live one stays. Returns whether `doc` became live."""
    if doc.spec_state:
        return False
    newer_live = any(r.spec_state == "live"
                     and _version_key(spec_label(r)) > _version_key(spec_label(doc))
                     for r in rows if r.status == LOCKED)
    if newer_live:
        doc.spec_state = "superseded"
        return False
    doc.spec_state = "live"
    _supersede_below(rows, doc)
    return True


def _flag_keys(doc: Document) -> list[str]:
    """The reopened items a live version is flagged for, oldest first. The flag holds until
    every one of them is done again: one slot would lose an open item to the next."""
    return [k for k in (doc.spec_flag or "").split(",") if k]


def live_or_newest(rows: list[Document]) -> tuple[Document | None, bool]:
    """The version a reader gets with no version named (GRPH-3268): the live one; failing
    that the newest approved, marked not live. `(None, False)` when nothing is locked."""
    live = next((r for r in reversed(rows) if r.status == LOCKED and r.spec_state == "live"),
                None)
    if live is not None:
        return live, True
    return _newest_lock(rows), False


def check_live_answers(db: Session, prd: Prd, answers: dict[str, bool], *,
                       dispositions: list[dict] | None = None) -> None:
    """Refuse an answer before anything commits (GRPH-3268). A person answers only for a PRD
    closed with deferred work: `dispositions` are the ones being recorded by a close in
    progress; otherwise the PRD's own close record is read. An answer naming a version the
    PRD did not produce, or saying a live version is not, is refused."""
    recorded = dispositions if dispositions is not None else (
        (prd.close_record or {}).get("dispositions") or [])
    if not any(d.get("disposition") == "deferred" for d in recorded):
        raise errors.Validation(
            f"{prd.id} has no deferred work to answer for",
            hint="a version goes live when every item of its PRD is done; a person answers "
                 "only when the PRD is closed with work deferred")
    produced = {f"{d.slug}@{spec_label(d)}": d for d in _produced(db, prd)}
    docs = set(produced)
    gone = sorted(k for k, live in answers.items() if not live and k in produced
                  and produced[k].spec_state == "live")
    if gone:
        raise errors.Validation(
            f"{', '.join(gone)} is already live",
            hint="a live version stays live; a person accepts a corrected version instead")
    unknown = sorted(k for k in answers if k not in docs)
    if unknown:
        raise errors.Validation(
            f"{', '.join(unknown)} is not a version {prd.id} produced",
            hint="produced: " + (", ".join(sorted(docs)) or "none"))


def _produced(db: Session, prd: Prd) -> list[Document]:
    """The locked versions this PRD's latest approval produced, one per slug."""
    out = []
    seen: set[str] = set()
    for r in reversed(list(db.scalars(select(PrdSpec).where(
            PrdSpec.project_id == prd.project_id, PrdSpec.prd_id == prd.id,
            PrdSpec.settled_version > 0).order_by(PrdSpec.created_at, PrdSpec.id)))):
        if not r.produces or r.slug in seen:
            continue
        seen.add(r.slug)
        doc = next((d for d in _spec_rows(db, prd.project_id, r.slug)
                    if d.status == LOCKED and spec_label(d) == r.produces), None)
        if doc is not None:
            out.append(doc)
    return out


def on_item_status(db: Session, item, prev_status: str) -> None:
    """An item's status changed (GRPH-3268, P156). Checked here, when it changes: no drain
    or scheduled job polls for it. Commits only when something moved.

    The last item of a PRD going done makes every version the PRD produced live, together.
    A PRD with no items never does, and a closed PRD with deferred work waits for the
    person's answer (`answer_live`). An item leaving `done` flags the live versions its PRD
    produced, naming it; done again clears the flag."""
    if not item.prd_id or (item.status == "done") == (prev_status == "done"):
        return
    prd = db.scalar(select(Prd).where(Prd.id == item.prd_id, Prd.project_id == item.project_id))
    if prd is None:
        return
    docs = _produced(db, prd)
    if not docs:
        return
    changed = False
    if item.status != "done":
        for d in docs:
            keys = _flag_keys(d)
            if d.spec_state == "live" and item.key not in keys:
                d.spec_flag, changed = ",".join(keys + [item.key]), True
    else:
        for d in docs:
            keys = _flag_keys(d)
            if keys and item.key in keys:
                d.spec_flag, changed = ",".join(k for k in keys if k != item.key), True
        items = list(db.scalars(select(Item.status).where(
            Item.project_id == prd.project_id, Item.prd_id == prd.id)))
        deferred = any(x.get("disposition") == "deferred"
                       for x in ((prd.close_record or {}).get("dispositions") or []))
        if items and all(s == "done" for s in items) and not deferred:
            for d in docs:
                before = d.spec_state
                _go_live(_spec_rows(db, d.project_id, d.slug), d)
                changed = changed or d.spec_state != before
    if changed:
        db.commit()


def answer_live(db: Session, prd: Prd, answers: dict[str, bool]) -> list[dict]:
    """The person closing a PRD with deferred work says, per version it produced
    (`slug@major.minor`), whether it is live (GRPH-3268). Until answered it stays approved.
    A version named that the PRD did not produce is refused."""
    check_live_answers(db, prd, answers)
    docs = {f"{d.slug}@{spec_label(d)}": d for d in _produced(db, prd)}
    for key, live in answers.items():
        if live:
            _go_live(_spec_rows(db, docs[key].project_id, docs[key].slug), docs[key])
    db.commit()
    return [to_dict(docs[k]) for k in answers]


def _idea_rows(rows: list[Document]) -> list[Document]:
    """A spec's idea: its rows that are ideas now and are newer than the newest locked
    version, oldest first. An idea at or before a lock is the locked spec's past."""
    lock = _newest_lock(rows)
    return [r for r in rows if r.status == IDEA and not r.prd_id
            and (lock is None or r.version > lock.version)]


def _stale(draft: Document, lock: Document | None) -> bool:
    """A draft whose base is older than the newest approved version."""
    return lock is not None and _version_key(draft.spec_base) < _version_key(spec_label(lock))


def _stale_line(doc: Document, lock: Document | None) -> bool:
    """A row numbered on an older line than the live lock (GRPH-3338).

    Unlinking a draft and withdrawing a PRD clear `spec_base`, so an idea records no base
    to compare: the major it carries is what survives to say which version it was edited
    from. Below the live lock's major, it is a stale idea whatever its text says.
    """
    return lock is not None and doc.spec_major < lock.spec_major


def _is_prd(db: Session, project_id: str, ref: str | None, prd: Prd) -> bool:
    """Whether `ref` names `prd` under any reference `get_prd` takes."""
    if not ref:
        return False
    if ref == prd.id:
        return True
    other = prd_svc.get_prd(db, ref, project_ids=[project_id])
    return other is not None and other.id == prd.id


def _draft_prd(db: Session, project_id: str, prd_id: str) -> Prd:
    """The PRD a draft is linked to, resolved once and able to lock it.

    `get_prd` takes a number or another casing. A caller stores `.id` of the row this
    returns, never the reference it was given: the lock matches on the stored id.
    A draft locks when its PRD is approved, so a PRD whose approval has passed, or that
    is closed, takes none. A rebaseline re-opens the grill (the PRD reads `review`), and
    its approval locks what was linked meanwhile.
    """
    prd = prd_svc.get_prd(db, prd_id, project_ids=[project_id])
    if prd is None or prd.project_id != project_id:
        raise errors.NotFound(f"prd not found in this project: {prd_id}")
    if prd.status == "closed" or prd.close_record is not None:
        raise errors.Validation(
            f"{prd.id} is closed",
            hint="a closed PRD takes no draft; link the spec to the PRD that changes it")
    if prd.status == "approved" and not prd.pending_rebaseline:
        raise errors.Validation(
            f"{prd.id} is already approved",
            hint="a draft locks when its PRD is approved, and that has passed; "
                 "request a rebaseline of the PRD first, or link a PRD still in its grill")
    return prd


def _adopt_ideas(rows: list[Document], prd: Prd, *, text: str = "") -> Document:
    """Link a spec's idea to this PRD: its idea rows become this PRD's drafts, with
    text, number and history unchanged. Returns the newest. Does not commit.

    Only `_idea_rows` (GRPH-3261): rows that are ideas now and are newer than the newest
    locked version. An idea on the live line records that lock as its base; an idea on an
    older line records the version it was edited from (its own major), so linking cannot
    hide a stale draft (GRPH-3338). A row another PRD owns is that PRD's draft or its
    history, and a row at or before a lock is the locked spec's past: neither is touched,
    whoever links.

    `text` is the body the caller is saving, when there is one: the gate checks the text
    that will become the draft, so a save that removes the idea-only block links the
    spec in the same call (GRPH-3262).
    """
    lock = _newest_lock(rows)
    ideas = _idea_rows(rows)
    if ideas:
        _refuse_idea_only(rows[0].slug, text if text.strip() else body_text(ideas[-1]))
    for row in ideas:
        row.prd_id = prd.id
        row.status = DRAFT
        if lock is None:
            row.spec_base = ""
        elif _stale_line(row, lock):
            # Unlink cleared spec_base. The surviving major is the version this idea
            # was edited from; writing the live lock here would make `_stale` false
            # and approval would lock the old text over the correction (GRPH-3338).
            row.spec_base = f"{row.spec_major}.0"
        else:
            row.spec_base = spec_label(lock)
        if row.spec_minor == 0 and row.version:
            row.spec_major, row.spec_minor = 0, row.version
    return ideas[-1]


def _settle(db: Session, commit: bool) -> None:
    if commit:
        db.commit()
    else:
        db.flush()


def _draft_source(db: Session, prd: Prd, slug: str, rows: list[Document]) -> Document:
    """The locked version a PRD with no draft to continue opens its draft from: the
    newest one. With none locked, the spec is another PRD's first draft and is refused:
    a draft belongs to one PRD at a time, and a second PRD drafts from an approved
    version."""
    top = rows[-1]
    if top.status == DRAFT and top.prd_id != prd.id \
            and _is_prd(db, prd.project_id, top.prd_id, prd):
        raise errors.Validation(
            f"{slug} belongs to {top.prd_id}",
            hint="unlink the spec from this PRD (put_document with unlink=true), "
                 "then link it to this PRD again")
    lock = _newest_lock(rows)
    if lock is None:
        if top.status != DRAFT:
            raise errors.Validation(f"{slug} is {top.status}, not an idea or a draft")
        raise errors.Validation(
            f"{slug} belongs to {top.prd_id}",
            hint="a draft belongs to one PRD at a time; a second PRD drafts "
                 "from an approved version")
    return lock


def _open_draft(
    db: Session, prd: Prd, slug: str, rows: list[Document], *, source: Document,
    body: str, title: str, created_by: str,
) -> Document:
    """A new draft from the locked version `source` (GRPH-3261): the next change on an
    approved spec, a second PRD drafting from the same base, or a stale draft brought up
    to date. A new row: never touches another PRD's rows. Does not commit.

    An empty body copies the source's text (a link with no edit yet).
    """
    text = body if (body or "").strip() else text_for_rewrite(source)
    _refuse_idea_only(slug, text)
    doc = Document(
        id=new_id(), project_id=prd.project_id, kind=SYSTEM_SPEC,
        title=title or source.title, slug=slug, screen=slug, prd_id=prd.id,
        version=rows[-1].version + 1, spec_major=source.spec_major,
        spec_minor=_next_minor(rows, source.spec_major),
        spec_base=spec_label(source), status=DRAFT,
        content_hash=content_hash(text), spec_text_hash=spec_text_hash(text),
        governing=False, created_by=created_by or source.created_by)
    _chunk(doc, text)
    for c in doc.chunks:
        c.governing = False
    db.add(doc)
    citations_svc.record_document(db, doc)
    return doc


def link_spec(
    db: Session, *, project_id: str, slug: str, prd_id: str, created_by: str = "",
    commit: bool = True,
) -> dict:
    """Link an idea to a PRD: it becomes a draft and keeps text, number and history.

    A PRD that already holds an up-to-date draft keeps it: an idea another PRD left is
    not taken in its place. A spec with no idea — locked, or one another PRD is drafting
    — opens a new draft from the newest approved version instead (GRPH-3261): the next
    change, a second PRD's draft, or a stale draft brought up to date.
    """
    slug = _spec_slug(slug)
    prd = _draft_prd(db, project_id, prd_id)
    rows = _spec_rows(db, project_id, slug)
    if not rows:
        raise errors.NotFound(f"system spec not found: {slug}")
    live = _own_live_drafts(db, rows, prd)
    if live and not _stale(live[-1], _newest_lock(rows)):
        current = live[-1]
    elif _idea_rows(rows):
        current = _adopt_ideas(rows, prd)
    else:
        current = _open_draft(
            db, prd, slug, rows, source=_draft_source(db, prd, slug, rows),
            body="", title="", created_by=created_by)
    _settle(db, commit)
    return to_dict(current)


def unlink_spec(
    db: Session, *, project_id: str, slug: str, prd_id: str, commit: bool = True,
) -> dict:
    """Unlink one PRD's draft of a spec: it is an idea again, with text, number and
    history unchanged.

    Only the named PRD's drafts (GRPH-3261): another PRD drafting the same spec keeps
    its own. Drafts an approval already settled, and locked versions, are history and
    stay as they are. `commit=False` flushes and leaves the transaction to the caller.
    """
    slug = (slug or "").strip()
    rows = _spec_rows(db, project_id, slug)
    if not rows:
        raise errors.NotFound(f"system spec not found: {slug}")
    if not prd_id:
        raise errors.Validation(
            "unlinking names a PRD",
            hint="a spec can hold drafts of several PRDs; pass the prd_id to unlink")
    prd = prd_svc.get_prd(db, prd_id, project_ids=[project_id])
    if prd is None or prd.project_id != project_id:
        raise errors.NotFound(f"prd not found in this project: {prd_id}")
    settled = _settled_through(db, rows, prd)
    # A row stored under another reference to this PRD (its number, another casing) is
    # this PRD's draft too, and unlinking is how it is put right.
    mine = [r for r in rows if r.status == DRAFT and r.version > settled
            and _is_prd(db, project_id, r.prd_id, prd)]
    if not mine:
        raise errors.Validation(
            f"{slug} has no draft of {prd.id}",
            hint="unlinking is for a draft the PRD holds; a locked version stays")
    for row in mine:
        row.prd_id = None
        row.status = IDEA
        row.spec_base = ""
    _settle(db, commit)
    return to_dict(mine[-1])


def accept_spec(
    db: Session, *, project_id: str, slug: str, accepted_by: str, at_commit: str,
    actor: str = "",
) -> dict:
    """Accept a system-spec idea as built (GRPH-3269, P156): the next major version,
    locked and live at once — the new row governs, every older row stops governing.

    A person's act. `accepted_by` names the person whose acceptance this is; an agent may
    relay it but cannot accept with no person named, and the named person cannot be an
    agent or a credential (the design-acceptance rule, `design_sets._person`). The name
    must then resolve to a real user — by id, email or the handle they go by in this
    project (`handles.resolve_project_person`) — with write on this project: an invented
    person is refused, and the row stores the same `user:<id>` form the REST route stores,
    so a relayed acceptance cannot wear a signed-in person's identity.
    `at_commit` is the commit the spec was written against; both are recorded on the locked
    row, with `relayed_by` naming the credential that passed the act on — empty when the
    person accepted signed in.

    Only an idea above the newest locked version is accepted, every diagram in it must be
    a type that can be a spec (`_refuse_idea_only`), it must carry a Rules section
    (`_refuse_no_rules`, GRPH-3270) and at least one diagram that can be a spec
    (`_refuse_no_diagram`, GRPH-3334). An idea whose text matches the live lock is refused
    (P156: no change, no version). An idea numbered on an older line than the live lock is
    refused naming both versions and the correction to save instead (GRPH-3338): a stale
    draft saved again and unlinked is not a correction of what is live. The idea rows stay
    as history below the lock; nothing of another PRD's is touched. This is also how a live
    spec that turned out to be wrong is corrected (GRPH-3270, P156): a correction idea saved
    from the live version is accepted at the next major, the wrong lock stops governing and
    stays in the history unchanged, and a PRD draft based on the old version is left stale,
    never edited.
    """
    from app.services import design_sets

    slug = _spec_slug(slug)
    person, relayed = design_sets._person(db, actor, accepted_by)
    member = handles.resolve_project_person(db, project_id, person)
    if member is None:
        raise errors.Validation(
            f"accepted_by {accepted_by!r} is not a person with write on this project",
            hint="name a real member by id, handle or email; an agent cannot invent one")
    person = f"user:{member.id}"
    relayed_by = "" if relayed == person else relayed
    if not (at_commit or "").strip():
        raise errors.Validation(
            "accepting names the commit the spec was written against",
            hint="pass commit with the revision the spec describes")
    rows = _spec_rows(db, project_id, slug)
    if not rows:
        raise errors.NotFound(f"system spec not found: {slug}")
    from app.services import spec_reviews as reviews_svc

    # GRPH-3476: at enforce, an open critical or high finding or a missing required review
    # holds the approval; at advise or off nothing is refused.
    reviews_svc.require_approval_clear(db, project_id=project_id, slug=slug)
    ideas = _idea_rows(rows)
    if not ideas:
        top = rows[-1]
        raise errors.Validation(
            f"{slug} has no idea to accept: {spec_label(top)} is {top.status}",
            hint="accepting is for an idea with no PRD; save the idea first, or link a "
                 "draft to the PRD that changes the system")
    current = ideas[-1]
    _refuse_idea_only(slug, body_text(current))
    _refuse_no_rules(slug, body_text(current))
    _refuse_no_diagram(slug, body_text(current))
    lock = _newest_lock(rows)
    if _stale_line(current, lock):
        # GRPH-3338: an idea edited from an older version is not a correction of the live
        # one. Accepting it would supersede the live lock with a text nobody rebased, and
        # number it from the idea's own older line — a second version of the same number.
        raise errors.Validation(
            f"{slug} idea {spec_label(current)} is based on an older version than "
            f"{spec_label(lock)}, which is live",
            hint=f"read {spec_label(lock)} and save a correction based on it "
                 f"(put_document with base={spec_label(lock)}), then accept that")
    body = text_for_rewrite(current)
    identity = current.spec_text_hash or spec_text_hash(body)
    if lock is not None and _same_spec_text(lock, identity):
        raise errors.Validation(
            f"{slug} is unchanged from {spec_label(lock)}",
            hint="a new major version always means something changed; "
                 "edit the correction idea before accepting it")
    # The next major above the newest LOCK, never above the idea's own line: two locked
    # versions of one spec can then never carry the same number (GRPH-3338).
    nxt_major = (lock.spec_major if lock is not None else current.spec_major) + 1
    for row in rows:
        row.governing = False
        for c in row.chunks:
            c.governing = False
    doc = Document(
        id=new_id(), project_id=project_id, kind=SYSTEM_SPEC,
        title=current.title, slug=slug, screen=slug, prd_id=None,
        version=rows[-1].version + 1, spec_major=nxt_major, spec_minor=0,
        spec_base=spec_label(lock) if lock is not None else "", status=LOCKED,
        content_hash=current.content_hash, spec_text_hash=current.spec_text_hash,
        governing=True, created_by=current.created_by,
        accepted_by=person, accepted_commit=at_commit.strip(), relayed_by=relayed_by,
        approved_by=person, stack_shape=_live_shape(db, project_id),
        spec_state="live")
    _chunk(doc, body)
    doc.content_hash = current.content_hash
    db.add(doc)
    _supersede_below(rows, doc)
    citations_svc.record_document(db, doc)
    db.commit()
    return to_dict(doc)


def _live_shape(db: Session, project_id: str) -> dict | None:
    """The Stack map's shape to store beside a version going live. Never refuses a lock:
    a map that cannot be read stores nothing, which reads as not comparable."""
    from app.services import spec_evidence

    try:
        with db.begin_nested():
            return spec_evidence.current_shape(db, project_id)
    except Exception:  # noqa: BLE001 — evidence never holds an acceptance
        logger.exception("stack shape unreadable for %s", project_id)
        return None


def put_draft(
    db: Session, *, project_id: str, body: str, title: str, slug: str,
    prd_id: str, created_by: str = "", base: str = "",
) -> dict:
    """Link an idea to a PRD, save a new draft version of a spec that PRD already owns,
    or open a draft from the newest locked version (GRPH-3261).

    One transaction: the link and the new version land together or not at all. `base`
    names the `major.minor` the save was edited from: this PRD's newest draft, the idea
    it links, or the approved version a new draft opens from. A stale base is refused
    naming the newer version, so a second editor never overwrites the first — whatever
    another PRD has saved above this PRD's draft.

    A save needs text (GRPH-3299): an empty body is refused, never a silent no-op or a
    draft copied from the locked version. Linking without new text sends the current
    text as body; `link_spec` is the no-text link.
    """
    if not created_by:
        raise errors.Validation("a draft needs a writer")
    if not (body or "").strip():
        raise errors.Validation(
            "body is empty",
            hint="a draft save needs text; to link a spec to a PRD without editing, "
                 "send its current text as body (get_document returns it)")
    slug = _spec_slug(slug)
    title = (title or "").strip()
    rows = _spec_rows(db, project_id, slug)
    if not rows:
        # A spec started from a PRD, with no prior idea: first draft is 0.1.
        if not title:
            raise errors.Validation("title is empty", hint="a draft is listed by title")
    prd = _draft_prd(db, project_id, prd_id)
    live = _own_live_drafts(db, rows, prd)
    lock = _newest_lock(rows)
    lock_label = spec_label(lock) if lock is not None else ""
    ideas = _idea_rows(rows)
    current: Document | None = None
    source: Document | None = None  # the locked version a new draft opens from
    if live:
        # This PRD's own line. Its newest draft is the version a save is based on, even
        # when another PRD's draft or a leftover idea is the newest row of the spec.
        current = live[-1]
        if base and base == lock_label and _stale(current, lock):
            source = lock  # a stale draft brought up to date on the newer approved version
        else:
            _check_base(slug, spec_label(current), base)
    elif not rows:
        _check_base(slug, "", base)
    elif ideas and not (base and base == lock_label):
        # The spec's idea becomes this PRD's draft. Naming the approved version as the
        # base instead opens a fresh draft from it and leaves the idea an idea.
        _check_base(slug, spec_label(ideas[-1]), base)
        current = _adopt_ideas(rows, prd, text=body)
    else:
        # The next change on a locked spec, or a draft beside another PRD's.
        source = _draft_source(db, prd, slug, rows)
        _check_base(slug, spec_label(source), base)
    if source is not None:
        doc = _open_draft(db, prd, slug, rows, source=source, body=body, title=title,
                          created_by=created_by)
        db.commit()
        return to_dict(doc)
    identity = spec_text_hash(body)
    if current is not None:
        if _same_spec_text(current, identity):
            # Same rule as an idea: the text decides the version. A new non-empty
            # title is written on this unlocked row so the rename is not lost.
            if title and current.title != title:
                current.title = title
            db.commit()
            return to_dict(current)
    if current is None:
        # Starting a spec from the PRD is gated; a later save of the PRD's own linked
        # draft is stored and holds the grill (P156), never refused. The adopt path was
        # gated in _adopt_ideas on the text that becomes the draft.
        _refuse_idea_only(slug, body)
    doc = Document(
        id=new_id(), project_id=project_id, kind=SYSTEM_SPEC,
        title=title or current.title, slug=slug, screen=slug, prd_id=prd.id,
        version=(rows[-1].version + 1) if rows else 1,
        spec_major=current.spec_major if current else 0,
        spec_minor=_next_minor(rows, current.spec_major) if current else 1,
        spec_base=current.spec_base if current else "", status=DRAFT,
        content_hash=content_hash(body), spec_text_hash=identity,
        governing=False, created_by=created_by)
    _chunk(doc, body)
    for c in doc.chunks:
        c.governing = False
    db.add(doc)
    citations_svc.record_document(db, doc)
    db.commit()
    return to_dict(doc)


def _settled_through(db: Session, rows: list[Document], prd: Prd) -> int:
    """The row counter of this slug up to which this PRD's drafts are history.

    Two things settle a draft. The PRD's approval locked it: `lock_prd_drafts` writes a
    new LOCKED row and leaves the drafts it locked as DRAFT, older than that row. Or the
    approval found it identical to its base and made no version: the `prd_specs` row it
    wrote says how far it settled. 0: nothing of this PRD is settled.
    """
    if not rows:
        return 0
    own_locks = [r.version for r in rows if r.status == LOCKED and r.prd_id == prd.id]
    recorded = [n for n in db.scalars(select(PrdSpec.settled_version).where(
        PrdSpec.project_id == prd.project_id, PrdSpec.prd_id == prd.id,
        PrdSpec.slug == rows[0].slug)) if n]
    return max([0, *own_locks, *recorded])


def _own_live_drafts(db: Session, rows: list[Document], prd: Prd) -> list[Document]:
    """This PRD's drafts that no approval of it has settled, oldest first.

    Settled drafts are history: a rebaseline that leaves the spec alone re-approves
    without them, and neither close, withdraw nor unlink turns them back into ideas. A
    draft this PRD opens after that approval is live.
    """
    settled = _settled_through(db, rows, prd)
    return [r for r in rows
            if r.status == DRAFT and r.prd_id == prd.id and r.version > settled]


def _owned_draft_slugs(db: Session, prd: Prd) -> list[str]:
    slugs = sorted({r.slug for r in db.scalars(select(Document).where(
        Document.project_id == prd.project_id, Document.kind == SYSTEM_SPEC,
        Document.prd_id == prd.id, Document.status == DRAFT))})
    return [slug for slug in slugs
            if _own_live_drafts(db, _spec_rows(db, prd.project_id, slug), prd)]


def drafts_for_prd(db: Session, prd: Prd) -> list[dict]:
    """The newest live draft of each spec this PRD currently holds (GRPH-3273).

    `{id, slug, title, spec_version, base}`, newest save only, sorted by slug. Settled
    drafts are history. Empty: this PRD holds no live draft. This is not `specs_for_prd`,
    which is the versions an approval recorded.
    """
    out: list[dict] = []
    for slug in _owned_draft_slugs(db, prd):
        mine = _own_live_drafts(db, _spec_rows(db, prd.project_id, slug), prd)
        if not mine:
            continue
        doc = mine[-1]
        out.append({"id": doc.id, "slug": slug, "title": doc.title,
                    "spec_version": spec_label(doc),
                    "base": doc.spec_base or None})
    return out


def reader_version_state(doc: Document) -> str:
    """The five reader states: idea, draft, approved, live, superseded. Empty for other kinds."""
    if doc.kind != SYSTEM_SPEC:
        return ""
    if doc.status == IDEA:
        return "idea"
    if doc.status == DRAFT:
        return "draft"
    return _state_of(doc) or "approved"


def spec_document_id(db: Session, project_id: str, slug: str, version: str | None) -> str | None:
    """The document id of one locked `major.minor` of `slug` in `project_id`, or None."""
    if not version:
        return None
    for row in _spec_rows(db, project_id, slug):
        if row.status == LOCKED and spec_label(row) == version:
            return row.id
    return None


def grill_spec_drafts(db: Session, prd: Prd) -> list[dict]:
    """The current draft of every spec this PRD changes, for the grill to read (GRPH-3266).

    The newest live draft of each spec the PRD owns, as
    `{slug, title, version, text, content_hash}`, sorted by slug. Settled drafts are
    history and are not read: they are what an earlier approval locked. `content_hash`
    is what the grill hold compares with the hash recorded at the last answer
    (GRPH-3267).
    """
    out: list[dict] = []
    for slug in _owned_draft_slugs(db, prd):
        mine = _own_live_drafts(db, _spec_rows(db, prd.project_id, slug), prd)
        if not mine:
            continue
        doc = mine[-1]
        text = text_for_rewrite(doc)
        out.append({"slug": slug, "title": doc.title, "version": spec_label(doc),
                    "text": text, "saved_at": doc.created_at,
                    "content_hash": doc.content_hash or content_hash(text)})
    return out


def locked_spec_texts(db: Session, prd: Prd, since) -> list[str]:
    """The text of each spec version this PRD's approval locked at or after `since`.

    The grill reads drafts until approval locks them; the locked version is then where an
    answer was written down. A version an earlier approval locked is older than `since`
    (the first answer of this interrogation) and does not count (GRPH-3387).
    """
    from datetime import timezone

    def _aware(dt):
        return dt.replace(tzinfo=timezone.utc) if dt is not None and dt.tzinfo is None else dt

    if since is None:
        return []
    since = _aware(since)
    out: list[str] = []
    slugs = sorted({r.slug for r in db.scalars(select(Document).where(
        Document.project_id == prd.project_id, Document.kind == SYSTEM_SPEC,
        Document.prd_id == prd.id, Document.status == LOCKED))})
    for slug in slugs:
        locks = [r for r in _spec_rows(db, prd.project_id, slug)
                 if r.status == LOCKED and r.prd_id == prd.id
                 and _aware(r.created_at) >= since]
        if locks:
            out.append(text_for_rewrite(locks[-1]))
    return out


def _passed_over(
    db: Session, prd: Prd, rows: list[Document], mine: Document, lock: Document | None,
) -> Document | None:
    """A version above this PRD's newest draft that locking that draft would pass over.

    Above an approved version each PRD has its own line: another PRD's draft from the
    same base, and the idea a withdrawn PRD left, are not this PRD's and never hold it.
    Two things are passed over. A draft stored under another reference to this same PRD
    is its newer text under a name the lock does not match. And a spec with no approved
    version has one line of versions, so an idea above this PRD's draft continues it.
    """
    for row in reversed(rows):
        if row.version <= mine.version:
            break
        if row.status == LOCKED:
            continue
        if row.prd_id:
            other = prd_svc.get_prd(db, row.prd_id, project_ids=[prd.project_id])
            if other is not None and other.id != prd.id:
                continue
            return row
        if lock is None:
            return row
    return None


def unlockable_drafts(db: Session, prd: Prd | None) -> list[str]:
    """One sentence per spec this PRD owns a draft of and cannot lock. Empty: all lock.

    Two holds (GRPH-3261). A draft whose base is older than the newest approved version
    cannot lock: the hold names both versions, and its author brings the draft up to
    date as a new draft based on the newer one. And a newer version that continues this
    PRD's own line without being its draft (`_passed_over`) is never passed over:
    approval holds on it and names it.

    What another PRD does to the same spec never holds this one: its concurrent draft,
    or the idea its withdrawal left on top. This PRD locks its own newest live draft.
    Drafts an approval of this PRD already settled are history and are not held, so a
    rebaseline that leaves the spec alone re-approves.
    """
    if prd is None:
        return []
    out = []
    for slug in _owned_draft_slugs(db, prd):
        rows = _spec_rows(db, prd.project_id, slug)
        live = _own_live_drafts(db, rows, prd)
        if not live:
            continue
        mine = live[-1]
        lock = _newest_lock(rows)
        if _stale(mine, lock):
            newest = spec_label(lock)
            out.append(
                f"spec {slug}: draft {spec_label(mine)} is based on "
                f"{mine.spec_base or 'no approved version'}, but {newest} is approved. "
                f"Save a new draft based on {newest}.")
            continue
        stray = _passed_over(db, prd, rows, mine, lock)
        if stray is None:
            continue
        owner = f"owned by {stray.prd_id}" if stray.prd_id else "owned by no PRD"
        out.append(
            f"spec {slug} has drafts owned by {prd.id}, but its newer version "
            f"{spec_label(stray)} is {stray.status}, {owner}. "
            f"Unlink the spec from this PRD (put_document with unlink=true), "
            f"then link it to this PRD again.")
    return out


def draft_content_holds(db: Session, prd: Prd | None) -> list[str]:
    """One sentence per way a spec draft this PRD owns cannot become a version (GRPH-3267).

    The grill holds on these because the version is about to lock: a diagram block that
    cannot be drawn, an idea-only diagram (a mind map, a freeform tag), no diagram that can
    be a spec, or no Rules section. Each names the block or what is missing.
    """
    if prd is None:
        return []
    from app.services.diagrams import diagram_problems, has_spec_diagram, idea_only_blocks

    out: list[str] = []
    for d in grill_spec_drafts(db, prd):
        slug, text = d["slug"], d["text"]
        for p in diagram_problems(text):
            where = f"block {p['block']}" + (f" line {p['line']}" if p.get("line") else "")
            out.append(f"spec {slug}: diagram {where} cannot be drawn: {p['reason']}")
        for b in idea_only_blocks(text):
            out.append(f"spec {slug}: diagram block {b['block']} is idea-only: {b['reason']}")
        if not has_spec_diagram(text):
            out.append(f"spec {slug} has no diagram that can be a spec")
        if not any(h.strip().casefold() == "rules" for h, _ in extract(text)):
            out.append(f"spec {slug} has no Rules section")
    return out


def unlockable_drafts_hold(db: Session, prd: Prd | None) -> str:
    """What holds this PRD's approval because a draft it owns cannot lock, else ""."""
    bad = unlockable_drafts(db, prd) + draft_content_holds(db, prd)
    if not bad:
        return ""
    return "A system spec this PRD owns cannot be locked: " + "; ".join(bad)


def _lock_hold_hint(db: Session, prd: Prd) -> str:
    """The way out of a lock refusal. Unlink-and-link-again is right for a passed-over
    draft and wrong for a stale one: linking again would adopt the same older line
    (GRPH-3338)."""
    stale = False
    passed = False
    for slug in _owned_draft_slugs(db, prd):
        rows = _spec_rows(db, prd.project_id, slug)
        live = _own_live_drafts(db, rows, prd)
        if not live:
            continue
        mine = live[-1]
        lock = _newest_lock(rows)
        if _stale(mine, lock):
            stale = True
        elif _passed_over(db, prd, rows, mine, lock) is not None:
            passed = True
    if passed and not stale:
        return ("unlink the spec from this PRD (put_document with unlink=true) "
                "and link it again")
    return "save a new draft based on the newest approved version"


def lock_prd_drafts(db: Session, prd: Prd, *, commit: bool = True) -> list[dict]:
    """Lock each draft this PRD owns at the next major version (GRPH-3258).

    Called when the PRD is approved, in the approval's transaction. A draft it owns and
    cannot lock refuses the whole call, so approval does not land without it. The text
    locked is this PRD's own newest live draft, whatever another PRD left above it.

    No change, no version (GRPH-3261, P156): a draft whose text is identical to its
    approved base locks nothing new — the PRD is recorded as relying on the base. Every
    approval act writes a `prd_specs` reliance row: what it relied on, what it produced,
    and how far it settled this PRD's drafts, which are history from then on.
    A cited idea is not a draft and is never locked here; a citation of a LOCKED version
    is pinned as a reliance by `_record_cited_specs` (GRPH-3263).
    """
    bad = unlockable_drafts(db, prd)
    if bad:
        raise errors.Validation("; ".join(bad), hint=_lock_hold_hint(db, prd))
    stack_state = snapshot_for_approval(db, prd)
    from app.services import spec_evidence, stack as stack_svc

    # GRPH-3457: the person whose act completed the grill, and the code-graph head at
    # approval when the map has one known head. Neither refuses anything; empty is 'unknown'.
    try:
        with db.begin_nested():
            approver = spec_evidence.prd_approver(db, prd)
            head = stack_svc.project_head_sha(db, prd.project_id) or ""
    except Exception:  # noqa: BLE001 — evidence never holds an approval
        logger.exception("spec evidence unreadable for %s", prd.id)
        approver, head = "", ""
    locked = []
    # slug -> the versions this approval's own row already names (base and produced).
    acted: dict[str, set[str]] = {}
    for slug in _owned_draft_slugs(db, prd):
        rows = _spec_rows(db, prd.project_id, slug)
        live = _own_live_drafts(db, rows, prd)
        if not live:
            continue
        current = live[-1]
        base_label = current.spec_base
        base_row = next(
            (r for r in rows if r.status == LOCKED and spec_label(r) == base_label), None)
        if (base_row is not None and base_row.spec_text_hash and current.spec_text_hash
                and base_row.spec_text_hash == current.spec_text_hash):
            # The identity hashes prove sameness; an empty hash on either row is "not
            # comparable", never "unchanged", so a legacy row still takes a version.
            _record_reliance(db, prd, slug, relies_on=base_label, produces="",
                             settled_version=current.version)
            acted[slug] = {base_label}
            continue
        # Above the newest LOCK, not the draft's own line: a linked stale idea keeps
        # the older number it was edited on, so numbering from the draft would lock a
        # second version of the number already live (GRPH-3338).
        lock = _newest_lock(rows)
        nxt_major = (lock.spec_major if lock is not None else current.spec_major) + 1
        for row in rows:
            row.governing = False
            for c in row.chunks:
                c.governing = False
        body = text_for_rewrite(current)
        doc = Document(
            id=new_id(), project_id=prd.project_id, kind=SYSTEM_SPEC,
            title=current.title, slug=slug, screen=slug, prd_id=prd.id,
            version=rows[-1].version + 1, spec_major=nxt_major, spec_minor=0,
            spec_base=base_label, status=LOCKED, content_hash=current.content_hash,
            spec_text_hash=current.spec_text_hash,
            governing=True, created_by=current.created_by,
            approved_by=approver, accepted_commit=head,
            stack_shape=_live_shape(db, prd.project_id))
        _chunk(doc, body)
        doc.content_hash = current.content_hash
        db.add(doc)
        citations_svc.record_document(db, doc)
        _record_reliance(db, prd, slug, relies_on=base_label, produces=f"{nxt_major}.0",
                         settled_version=doc.version)
        acted[slug] = {base_label, f"{nxt_major}.0"}
        locked.append(doc)
    _record_cited_specs(db, prd, acted, stack_state=stack_state)
    _settle(db, commit)
    return [to_dict(d) for d in locked]


def _record_cited_specs(db: Session, prd: Prd, acted: dict[str, set[str]],
                        stack_state: str = "") -> None:
    """Pin every `@spec:` citation in the PRD's body to an exact version (GRPH-3263).

    A versioned token pins the locked version it names; a versionless one pins the live
    version at this approval — the version it meant at that moment. A citation that
    names no locked version pins nothing: an idea is not a reliance. Every distinct
    locked version the body cites is recorded, including two versions of one slug.
    Citation pins (`settled_version` 0) are rewritten on each approval so a rebaseline
    drops a removed citation; lock rows stay, and `_settled_through` still reads them.
    A slug this approval already recorded as a draft lock keeps that change row: a
    citation of its base or of the version it produced, and a versionless one, add
    nothing to it. A citation of ANY OTHER locked version of that slug is still a
    reliance and is recorded, as is a citation of a spec this PRD produced on an
    earlier approval. A PRD is (project_id, id) (GRPH-2537): only this project's rows
    of the stored id are rewritten, never another project's PRD that shares it.

    A cross-project citation `@spec:<project>/<slug>@<version>` (GRPH-3264) pins the
    locked version of the spec in its home project, reached by a live link; the pin
    records that home project (`spec_project`). With no live link, or no locked version
    there, it pins nothing — the citation is unresolved, not a reliance. A PRD never
    locks or drafts another project's spec: a change is a PRD in the project that owns it.
    Does not commit."""
    db.execute(delete(PrdSpec).where(
        PrdSpec.project_id == prd.project_id, PrdSpec.prd_id == prd.id,
        PrdSpec.settled_version == 0, PrdSpec.produces == ""))
    seen: set[tuple[str, str, str]] = set()
    # Versionless citations first: when a body cites `@spec:stack@1.0` and `@spec:stack`
    # and both resolve to 1.0, the versionless one carries the stale mark whichever came
    # first (the sort is stable, so every other order is unchanged).
    tokens = sorted(citations_svc.spec_tokens(prd.body),
                    key=lambda t: bool(citations_svc.parse_spec_token(t)[2]))
    for token in tokens:
        project_tag, slug, version = citations_svc.parse_spec_token(token)
        home = prd.project_id
        if project_tag:
            target = prd_svc._project_by_tag(db, project_tag)
            if target is None or (target != prd.project_id
                                  and not prd_svc._live_link(db, prd.project_id, target)):
                continue
            home = target
        if home == prd.project_id and slug in acted and (not version or version in acted[slug]):
            continue
        rows = _spec_rows(db, home, slug)
        # The map could not be refreshed at this approval (GRPH-3279): a local Stack
        # citation is marked, not refused.
        # An exact version (`@spec:stack@1.0`) is the snapshot the author asked for, so
        # only the versionless citation, which falls back to the last snapshot, is marked.
        mark = (stack_state if (slug == STACK_SLUG and home == prd.project_id and not version)
                else "")
        if version:
            if not any(r.status == LOCKED and spec_label(r) == version for r in rows):
                continue
            label = version
        else:
            # A versionless citation pins the live version, else the newest approved
            # (GRPH-3268): the reader with no version named is given the same one, so a
            # PRD cannot rely on a newer version that is approved but not yet built.
            lock, _live = live_or_newest(rows)
            if lock is None:
                if mark == "none" and (home, slug, "") not in seen:
                    seen.add((home, slug, ""))
                    _record_reliance(db, prd, slug, relies_on="", produces="",
                                     settled_version=0, stack_state="none")
                continue
            label = spec_label(lock)
        if (home, slug, label) in seen:
            continue
        seen.add((home, slug, label))
        _record_reliance(db, prd, slug, relies_on=label, produces="", settled_version=0,
                         spec_project="" if home == prd.project_id else home,
                         stack_state="stale" if mark else "")


def _record_reliance(
    db: Session, prd: Prd, slug: str, *, relies_on: str, produces: str, settled_version: int,
    spec_project: str = "", stack_state: str = "",
) -> None:
    """One approval's reliance on a spec, in the approval's transaction. Does not commit.

    `settled_version` is the slug's row counter this approval settled through: the new
    locked row, or the draft that matched its base. This PRD's drafts at or below it are
    history (`_settled_through`). `spec_project` names the home project of a cross-project
    citation pin (GRPH-3264); empty is the PRD's own project, which every lock row is."""
    db.add(PrdSpec(
        id=new_id(), project_id=prd.project_id, prd_id=prd.id, slug=slug,
        relies_on=relies_on, produces=produces, settled_version=settled_version,
        spec_project=spec_project, stack_state=stack_state))


def _spec_entry(db: Session, r: PrdSpec) -> dict:
    # A cross-project pin reads its live version and behind flag from the spec's home
    # project (GRPH-3264); a local row's home is the PRD's own project.
    home = r.spec_project or r.project_id
    # With the link gone no live link reaches the home project, so it is not read: the
    # recorded version stays, `live_version` is null and the pin is not shown as current.
    reachable = (home == r.project_id
                 or prd_svc._live_link(db, r.project_id, home))
    rows = _spec_rows(db, home, r.slug) if reachable else []
    lock, is_live = live_or_newest(rows) if reachable else (None, False)
    live = spec_label(lock) if lock is not None else None
    version = r.produces or r.relies_on or None
    behind = (max(0, _version_key(live)[0] - _version_key(version)[0])
              if live is not None and version is not None else 0)
    # `live` is whether `live_version` is live. The page that asks "is this version
    # live?" needs the state of `version` itself (GRPH-3388): a later approved 2.0
    # sits beside a live 1.0, so `live` is true while 2.0 is still only approved.
    recorded = next((d for d in rows if d.status == LOCKED and spec_label(d) == version),
                    None) if version else None
    version_state = _state_of(recorded) if recorded is not None else ""
    return {"project": home, "slug": r.slug,
            "relation": "changes" if r.produces else "relies",
            "base": (r.relies_on or None) if r.produces else None,
            "version": version, "live_version": live, "behind": behind,
            "live": is_live, "version_state": version_state,
            **({"stack_state": r.stack_state} if r.stack_state else {})}


def specs_for_prd(db: Session, prd_id: str, project_id: str) -> list[dict]:
    """The exact spec versions this PRD's latest approval recorded (GRPH-3261, GRPH-3263):
    `{project, slug, relation, base, version, live_version, behind, live, version_state}`.

    `relation` is `changes` when the approval produced a version — `base` the version it
    started from (null when no approved base existed), `version` the one produced — and
    `relies` otherwise: `base` null, `version` the exact version relied on. Two cited
    versions of one slug are two rows. The latest lock row per slug is kept so a
    rebaseline still reports the version the PRD produced; citation pins are those of
    the latest approval only. `live_version` is the spec's newest locked version NOW
    (null when none is locked), and `behind` how many major versions the recorded one
    is behind it: a flag that never blocks a build, a review or a merge. `live` is
    whether that `live_version` is live, not whether `version` is. `version_state` is
    `_state_of` the recorded version: `approved`, `live` or `superseded`, empty when
    the home project cannot be read. A later lock moves `live_version`, `behind` and
    `live`; going live also moves `version_state`. The recorded `base`/`version` move
    only through a rebaseline.
    A cited idea was never linked, so it is not listed: citing is not relying. Empty:
    no approval of this PRD recorded a spec.

    `project_id` is the PRD's own project and is required: a PRD is (project_id, id)
    (GRPH-2537), so the stored id alone can name another project's PRD and its specs.
    """
    rows = list(db.scalars(select(PrdSpec).where(
        PrdSpec.project_id == project_id, PrdSpec.prd_id == prd_id)
        .order_by(PrdSpec.created_at, PrdSpec.id)))
    settled: dict[str, PrdSpec] = {}
    cited: list[PrdSpec] = []
    for r in rows:
        if r.settled_version:
            settled[r.slug] = r
        else:
            cited.append(r)
    # Keyed by home project too (GRPH-3264): a cross-project pin of a slug this PRD also
    # changes locally is a distinct reliance, and two projects' same-slug specs stay apart.
    covered: set[tuple[str, str, str]] = set()
    out = []
    for r in settled.values():
        out.append(_spec_entry(db, r))
        home = r.spec_project or r.project_id
        if r.produces:
            covered.add((home, r.slug, r.produces))
        if r.relies_on:
            covered.add((home, r.slug, r.relies_on))
    for r in cited:
        label = r.relies_on or ""
        home = r.spec_project or r.project_id
        if (home, r.slug, label) in covered:
            continue
        covered.add((home, r.slug, label))
        out.append(_spec_entry(db, r))
    return out


def changed_specs_for_item(db: Session, item) -> list[dict]:
    """The `specs_for_prd` entries of each spec this item's PRD CHANGES (GRPH-3263):
    what a builder handed the item is given. The PRD is the item's own project's when
    two projects share the stored id. Empty: no PRD, or its approvals changed no spec."""
    if not item.prd_id:
        return []
    prd = prd_svc._item_prd(db, item)
    if prd is None:
        return []
    return [s for s in specs_for_prd(db, prd.id, prd.project_id) if s["relation"] == "changes"]


def release_prd_drafts(db: Session, prd: Prd, *, commit: bool = True) -> int:
    """Turn every live draft this PRD owns back into an idea. Locked versions stay
    locked, drafts an approval settled stay history, and another PRD's drafts of the
    same spec are untouched (GRPH-3261).

    `commit=False` flushes only: close and withdraw call it inside their own transaction.
    """
    n = 0
    for slug in _owned_draft_slugs(db, prd):
        for row in _own_live_drafts(db, _spec_rows(db, prd.project_id, slug), prd):
            row.prd_id = None
            row.status = IDEA
            row.spec_base = ""
        n += 1
    _settle(db, commit)
    return n


def references_for(db: Session, *, prd_id: str | None = None, item_id: str | None = None) -> list[dict]:
    """Latest version of each reference document linked to a PRD or item: id and title only."""
    col = Document.prd_id if prd_id else Document.item_id
    rows = db.scalars(select(Document).where(
        Document.kind == REFERENCE, col == (prd_id or item_id)).order_by(Document.version))
    latest: dict[tuple[str, str], Document] = {}
    for r in rows:
        latest[(r.project_id, r.title)] = r
    return [{"id": r.id, "title": r.title, "version": r.version} for r in latest.values()]


def put_document(
    db: Session, *, project_id: str, kind: str, body: str, prd_id: str | None,
    title: str = "", created_by: str = "", item_id: str | None = None, slug: str = "",
    base: str = "", create: bool = False,
) -> dict:
    """Write a preamble, reference, or system-spec idea. The reply carries `diagram_problems`
    and `unresolved_citations` for the body (GRPH-3011): always present, empty when the body
    was checked and nothing was found, and never a reason to refuse the write.
    The slug `stack` is reserved for the generated Stack map and is refused.
    `base` names the spec version a system-spec save was edited from (GRPH-3261).
    `create` on a system-spec idea always stores a new slug (GRPH-3272)."""
    out = _put_document_row(db, project_id=project_id, kind=kind, body=body, prd_id=prd_id,
                            title=title, created_by=created_by, item_id=item_id, slug=slug,
                            base=base, create=create)
    return out | citations_svc.write_feedback(db, project_id, body)


def _put_document_row(
    db: Session, *, project_id: str, kind: str, body: str, prd_id: str | None,
    title: str = "", created_by: str = "", item_id: str | None = None, slug: str = "",
    base: str = "", create: bool = False,
) -> dict:
    if kind not in KINDS:
        raise errors.Validation(f"unknown kind {kind!r}", hint=f"one of {', '.join(KINDS)}")
    _refuse_stack_slug(slug)
    if kind == REFERENCE:
        if not created_by:
            raise errors.Validation("a reference document needs a writer")
        return put_reference(db, project_id=project_id, body=body, title=title, prd_id=prd_id,
                             item_id=item_id, created_by=created_by)
    if kind == SYSTEM_SPEC:
        if prd_id:
            return put_draft(db, project_id=project_id, body=body, title=title, slug=slug,
                             prd_id=prd_id, created_by=created_by, base=base)
        return put_idea(db, project_id=project_id, body=body, title=title, slug=slug,
                        prd_id=prd_id, created_by=created_by, base=base, create=create)
    if kind not in PUT_KINDS:
        hint = "prompt, constraint, review and canvas rows come from the design-set operations"
        if kind == CONTRACT:
            hint = "a contract is written with put_contract, by the project that owns the link"
        raise errors.Validation(f"put_document does not write {kind!r} rows", hint=hint)
    if not created_by.startswith(("key:", "user:")):
        # A registered agent id is not a person. `caller_identity` stamps a bare credential
        # as `key:<name>`, and a signed-in person (the web reader) is `user:<id>`; anything
        # else is an agent seat.
        raise errors.Validation(
            "preamble rows are written by a person, not an agent seat",
            hint="call put_document with a human credential")
    if not (body or "").strip():
        raise errors.Validation("body is empty", hint="a preamble needs text")
    prd = base = None
    if prd_id:
        prd = prd_svc.get_prd(db, prd_id, project_ids=[project_id])
        if prd is None or not _may_cite(db, project_id, prd.project_id):
            # One message for "no such PRD" and "a PRD you may not cite", so a refusal never
            # tells the caller that a PRD id exists in another tenant.
            raise errors.NotFound(f"prd not found in this project: {prd_id}")
        base = prd_svc.baseline_of(db, prd.id, project_id=prd.project_id)
        if base is None:
            # A precondition on the cited PRD, not a policy refusal: a Validation, so it stays
            # out of the bare-409 ratchet (scripts/refusal_ratchet.py).
            raise errors.Validation(
                f"{prd.id} has no baseline", hint="the preamble cites the baseline body hash; "
                "approve the visual-system PRD first")
    # No PRD: stored, citing nothing, and never approved to build (spec_alignment).
    cite_hash = content_hash(base.body) if base is not None else ""
    digest = content_hash(body)
    rows = list(db.scalars(select(Document).where(
        Document.project_id == project_id, Document.kind == kind,
        Document.set_id == "", Document.screen == "").order_by(Document.version)))
    current = next((r for r in reversed(rows) if r.governing), None)
    if current and current.content_hash == digest and current.prd_hash == cite_hash:
        return to_dict(current)  # same text, same citation: not a new version
    for r in rows:
        r.governing = False
        for c in r.chunks:
            c.governing = False
    doc = Document(
        id=new_id(), project_id=project_id, kind=kind, title=title or "Preamble",
        prd_id=prd.id if prd else None, prd_hash=cite_hash, version=(rows[-1].version + 1) if rows else 1,
        status="active", content_hash=digest, governing=True, created_by=created_by)
    _chunk(doc, body)
    db.add(doc)
    citations_svc.record_document(db, doc)  # GRPH-3007; never refuses the write
    db.commit()
    from app.services import design_sets as design_svc

    design_svc.refresh(db, project_id)  # sets compiled from the old preamble are now stale
    return to_dict(doc)


def body_text(doc: Document) -> str:
    """The row's text, reassembled from its chunks.

    A chunk keeps its heading apart from its text. A chunk with no heading is
    the text before the first `##`, which for a contract that names no section
    is the whole body.
    """
    chunks = sorted(doc.chunks, key=lambda c: c.ordinal)
    if _exact_row(doc):
        return "".join(f"##{c.text}" if c.heading else c.text for c in chunks)
    parts: list[str] = []
    for c in chunks:
        if not (c.governing or doc.kind in _KEPT_TEXT):
            continue
        joiner = _cont_joiner(c.extractor_version)
        if joiner is not None and parts:  # a long section's later piece: no heading again
            parts[-1] += joiner + c.text
            continue
        parts.append(f"## {c.heading}\n{c.text}" if c.heading else c.text)
    return "\n\n".join(parts)


def _spaced_text(doc: Document) -> str:
    """The blank-line-after-heading shape `extract` drops, with long-section pieces joined."""
    merged: list[tuple[str, str]] = []
    for c in sorted(doc.chunks, key=lambda c: c.ordinal):
        if merged and c.heading and merged[-1][0] == c.heading:
            merged[-1] = (c.heading, f"{merged[-1][1]}\n\n{c.text}")
        else:
            merged.append((c.heading, c.text))
    return "\n\n".join(f"## {h}\n\n{t}" if h else t for h, t in merged)


def stored_text(doc: Document) -> str | None:
    """The text that hashes to the row, or None when neither kept shape matches.

    A new system spec stores the saved text, so `body_text` is enough. A row written
    before that (extractor 1) kept sections, not spacing: try the tight rebuild, then a
    blank line after each heading. Anything else is not guessed at.
    """
    if not doc.content_hash:
        return None
    tight = body_text(doc)
    if content_hash(tight) == doc.content_hash:
        return tight
    if doc.kind in _KEPT_TEXT and not _exact_row(doc):
        spaced = _spaced_text(doc)
        if content_hash(spaced) == doc.content_hash:
            return spaced
    return None


def text_for_rewrite(doc: Document) -> str:
    """The text to copy onto a new row. Hash-matching when a kept shape matches; otherwise
    today's `body_text`, so an unreadable row stays unreadable rather than being guessed."""
    return stored_text(doc) or body_text(doc)


def reader_sections(doc: Document) -> list[dict]:
    """Heading and text as search and `get_document` have always returned them: split at
    the embed limit, stripped, no blank pieces. Exact storage is for `body_text` only."""
    from app.config import settings

    limit = max(1, int(settings.embed_max_chars))
    out: list[dict] = []
    exact = _exact_row(doc)
    for c in sorted(doc.chunks, key=lambda c: c.ordinal):
        if not (c.governing or doc.kind in _KEPT_TEXT):
            continue
        heading = (c.heading or "").strip()
        text = c.text or ""
        if exact:
            if heading:
                nl = text.find("\n")
                text = text[nl + 1:] if nl >= 0 else ""
            for piece in _split_long(text, limit) if text.strip() else []:
                piece = piece.strip()
                if not piece:
                    continue
                out.append({"heading": heading, "text": piece,
                            "content_hash": content_hash(piece),
                            "extractor_version": c.extractor_version})
        else:
            out.append({"heading": heading, "text": text,
                        "content_hash": c.content_hash,
                        "extractor_version": c.extractor_version})
    return out


def write_contract_version(
    db: Session, *, project_id: str, set_id: str, body: str, created_by: str,
) -> tuple[Document, bool]:
    """Store a new governing contract for this link, or return the current one.

    Does not commit: the caller points the link at the row in the same
    transaction. The same body hash is not a new version — the bool is whether
    this call wrote one. An empty body is refused.
    """
    text = body or ""
    if not text.strip():
        raise errors.Validation("body is empty", hint="a contract needs text")
    digest = content_hash(text)
    rows = list(db.scalars(select(Document).where(
        Document.project_id == project_id, Document.kind == CONTRACT,
        Document.set_id == set_id, Document.screen == "",
    ).order_by(Document.version)))
    current = next((r for r in reversed(rows) if r.governing), None)
    if current is not None and current.content_hash == digest:
        return current, False
    for r in rows:
        r.governing = False
        for c in r.chunks:
            c.governing = False
    doc = Document(
        id=new_id(), project_id=project_id, kind=CONTRACT, title="Contract",
        set_id=set_id, screen="", version=(rows[-1].version + 1) if rows else 1,
        status="active", content_hash=digest, governing=True, created_by=created_by or "",
    )
    _chunk(doc, text)
    db.add(doc)
    db.flush()
    citations_svc.record_document(db, doc)  # GRPH-3007; never refuses the write
    return doc, True


def to_dict(doc: Document) -> dict:
    out = {
        "id": doc.id, "project_id": doc.project_id, "kind": doc.kind, "title": doc.title,
        "slug": doc.slug, "prd_id": doc.prd_id, "item_id": doc.item_id, "prd_hash": doc.prd_hash,
        "set_id": doc.set_id, "screen": doc.screen, "version": doc.version, "status": doc.status,
        "spec_version": spec_label(doc) if doc.kind == SYSTEM_SPEC else "",
        "spec_base": doc.spec_base if doc.kind == SYSTEM_SPEC else "",
        "content_hash": doc.content_hash, "governing": doc.governing,
        "accepted": doc.accepted, "blob_status": doc.blob_status,
        "spec_state": _state_of(doc),
        "chunks": reader_sections(doc),
    }
    if doc.stale_reason:
        out["stale_reason"] = doc.stale_reason
    if doc.spec_flag:
        out["spec_flag"] = doc.spec_flag
    # An as-built acceptance (GRPH-3269). Omitted when absent: a version locked by a PRD's
    # approval was grilled, not accepted as built, and "" would read as "nobody accepted".
    # relayed_by is omitted when the person accepted signed in — no relay happened.
    if doc.accepted_by:
        out["accepted_by"], out["accepted_commit"] = doc.accepted_by, doc.accepted_commit
        if doc.relayed_by:
            out["relayed_by"] = doc.relayed_by
    # No byte key, pending or stored: the key is omitted, never `null` or `""`. Bytes come
    # only from `read_blob`; `blob_status` is the field a client branches on.
    if doc.blob_status != "none":
        out["blob_mime"], out["blob_size"] = doc.blob_mime, doc.blob_size
    return out


def default_backend(db: Session | None = None):
    """The blob store of the configured adapter (GRPH-3017): `SPEC_STORE=s3`, the bucket at
    `blobs/<sha256>`; `local`, the box's blob directory (GRPH-1320: `sync_storage_config.blob_dir`,
    default `<SYNC_DIR>/blobs`). Changing either does not move bytes already stored."""
    from app.services.sync_storage import blob_backend

    return blob_backend(db)


def _store(db: Session, doc: Document, data: bytes, backend) -> None:
    try:
        backend.put_bytes(doc.content_hash, data)
    except Exception as e:  # noqa: BLE001 — any backend failure leaves the row pending
        name = getattr(backend, "name", type(backend).__name__)
        raise errors.Unavailable(
            f"blob backend {name} failed: {e}",
            hint=f"the row is kept with blob_status pending; retry the put to store the same "
                 f"hash {doc.content_hash}") from e
    doc.blob_status, doc.blob_key = "stored", doc.content_hash
    db.commit()


def put_blob(
    db: Session, *, project_id: str, kind: str, data: bytes, mime: str, prd_id: str | None = None,
    set_id: str = "", screen: str = "", title: str = "", created_by: str = "", backend=None,
) -> dict:
    """Content-addressed put. The ledger row is written (and committed) before the backend
    call, so a backend failure leaves a `pending` row and a retry stores the same hash."""
    if kind not in KINDS:
        raise errors.Validation(f"unknown kind {kind!r}", hint=f"one of {', '.join(KINDS)}")
    backend = backend or default_backend(db)
    digest = hashlib.sha256(data).hexdigest()
    rows = list(db.scalars(select(Document).where(
        Document.project_id == project_id, Document.kind == kind,
        Document.set_id == set_id, Document.screen == screen).order_by(Document.version)))
    current = next((r for r in reversed(rows) if r.governing), None)
    if current and current.content_hash == digest and current.blob_status != "none":
        doc = current  # same bytes: not a new version; a pending one is retried
    else:
        for r in rows:
            r.governing = False
            for c in r.chunks:
                c.governing = False
        doc = Document(
            id=new_id(), project_id=project_id, kind=kind, title=title or kind, prd_id=prd_id,
            set_id=set_id, screen=screen, version=(rows[-1].version + 1) if rows else 1,
            status="active", content_hash=digest, governing=True, created_by=created_by,
            blob_status="pending", blob_mime=mime, blob_size=len(data))
        # A canvas has no extraction, so there are no chunks to write before the backend call.
        db.add(doc)
        db.commit()
    if doc.blob_status != "stored":
        _store(db, doc, data, backend)
    return to_dict(doc)


def read_blob(db: Session, project_id: str, doc_id: str, backend=None) -> tuple[bytes, str]:
    doc = db.get(Document, doc_id)
    if doc is None or doc.project_id != project_id:
        raise errors.NotFound(f"document not found: {doc_id}")
    if doc.blob_status == "pending":
        raise errors.BlobPending(
            f"bytes for {doc_id} are not stored yet",
            hint=f"blob {doc.content_hash} is pending; a retry of the put stores that same hash")
    if doc.blob_status != "stored":
        raise errors.NotFound(f"document has no bytes: {doc_id}")
    store = backend or default_backend(db)
    name = getattr(store, "name", type(store).__name__)
    try:
        data = store.get_bytes(doc.blob_key)
    except Unreadable as e:
        # The object is there and cannot be read: not the same answer as absent.
        raise errors.Unavailable(f"blob {doc.blob_key} is in store {name} but unreadable: {e}") from e
    if data is None:
        # The row says stored; the configured store does not hold the object. Never empty bytes.
        raise errors.NotFound(
            f"blob {doc.blob_key} is not in this store ({name})",
            hint="the row says stored, but the configured store has no object at that hash; "
                 "copy the blob into this store or point the box back at the store that holds it")
    return data, doc.blob_mime


def resolve_citations(db: Session, project_id: str, tokens: list[str]) -> dict:
    """Every citation in one document — prose and every diagram together — in one call.

    The reader sends the whole document's tokens at once (GRPH-3005): prose, list
    items, headings and each diagram's node labels share this one batch, so a
    document with several diagrams still makes one request. One row per token, in
    the order sent, duplicates included; a token is looked up once however many
    times the document repeats it. A miss is `unresolved` with a reason.
    """
    return prd_svc.resolve_diagram_citations(db, project_id, list(tokens or []))


def _refuse_stack_slug(slug: str) -> None:
    if (slug or "").strip() == STACK_SLUG:
        raise errors.Validation(
            "the slug 'stack' is reserved for the generated Stack map",
            hint="nobody edits the Stack map; read it with get_document slug=stack")


def stack_identity(exported: dict) -> str:
    """The identity of a Stack map for snapshots (GRPH-3278, P156): its boxes and
    connections only. Liveness, freshness, commit and provenance are left out — a box
    briefly down is not a change of architecture. A box or connection drawn only
    because something is online now (`drawn_when_online`) is left out too: an agent
    connecting or leaving is not a change of architecture."""
    import json

    boxes = sorted((str(b.get("id") or ""), str(b.get("label") or ""), str(b.get("kind") or ""))
                   for b in exported.get("boxes") or []
                   if not b.get("drawn_when_online"))
    edges = sorted((str(e.get("from") or ""), str(e.get("to") or ""),
                    str(e.get("protocol") or ""), str(e.get("label") or ""))
                   for e in exported.get("connections") or []
                   if not e.get("drawn_when_online"))
    return content_hash(json.dumps({"boxes": boxes, "connections": edges}, sort_keys=True))


def snapshot_stack(db: Session, project_id: str, *, created_by: str,
                   commit: bool = True) -> dict:
    """Save the current Stack map as the next version (1.0, 2.0, ...).

    A map with the same boxes and connections as the newest snapshot is that snapshot:
    nothing is stored and it is returned as it is. Liveness is not compared.
    """
    from app.services import stack as stack_svc

    exported = stack_svc.export_map(db, project_id, release_offline=False)
    identity = stack_identity(exported)
    rows = _spec_rows(db, project_id, STACK_SLUG)
    newest = rows[-1] if rows else None
    if newest is not None and newest.spec_text_hash == identity:
        return to_dict(newest)
    body = stack_svc.export_markdown(exported)
    major = (newest.spec_major if newest is not None else 0) + 1
    for row in rows:
        row.governing = False
        for c in row.chunks:
            c.governing = False
    doc = Document(
        id=new_id(), project_id=project_id, kind=SYSTEM_SPEC, title="Stack map",
        slug=STACK_SLUG, screen=STACK_SLUG, prd_id=None,
        version=(newest.version + 1) if newest is not None else 1,
        spec_major=major, spec_minor=0, spec_base="", status=LOCKED,
        content_hash=content_hash(body), spec_text_hash=identity,
        governing=True, created_by=created_by, spec_state="live")
    _supersede_below(rows, doc)
    # Keep the saved Markdown as one chunk. `_chunk` splits on `## ` and drops the
    # headings and blank lines, so `@spec:stack@1.0` would not return the snapshot
    # as it was saved. The generated map already presents itself as one chunk.
    doc.chunks.append(DocumentChunk(
        project_id=doc.project_id, kind=doc.kind, ordinal=0, heading="", text=body,
        version=str(doc.version or ""), content_hash=content_hash(body),
        extractor_version=EXTRACTOR_VERSION, governing=True, embedding=None))
    db.add(doc)
    citations_svc.record_document(db, doc)
    _settle(db, commit)
    return to_dict(doc)


def _cites_local_stack(db: Session, prd: Prd) -> bool:
    """True when the PRD cites this project's Stack map, including `@spec:<own tag>/stack`.

    `_record_cited_specs` treats a project's own tag as local (GRPH-3264); a snapshot
    on approval does the same. A citation of another project's map is not this map.
    """
    for token in citations_svc.spec_tokens(prd.body):
        project_tag, slug, _version = citations_svc.parse_spec_token(token)
        if slug != STACK_SLUG:
            continue
        if not project_tag:
            return True
        if prd_svc._project_by_tag(db, project_tag) == prd.project_id:
            return True
    return False


def snapshot_for_approval(db: Session, prd: Prd) -> str:
    """A PRD that cites `@spec:stack` takes a snapshot when it is approved. Does not
    commit. A map that cannot be read leaves the approval alone (GRPH-3279): the PRD
    relies on the last snapshot, returned as "stale", or on none, returned as "none".
    "" is a snapshot taken, or no citation of the map."""
    if not _cites_local_stack(db, prd):
        return ""
    try:
        with db.begin_nested():
            snapshot_stack(db, prd.project_id, created_by="system", commit=False)
    except Exception:  # noqa: BLE001 — approval must land even if the map cannot be built
        logger.exception("stack snapshot failed during approval of %s", prd.id)
        return "stale" if _newest_lock(_spec_rows(db, prd.project_id, STACK_SLUG)) else "none"
    return ""


def _generated_stack(db: Session, project_id: str) -> dict:
    """The current Stack map as a generated spec. Not a stored row: nobody edits it."""
    from app.services import stack as stack_svc

    exported = stack_svc.export_map(db, project_id)
    body = stack_svc.export_markdown(exported)
    digest = content_hash(body)
    cited = citations_svc.cited_by_state(db)
    return {
        "id": STACK_SLUG, "project_id": project_id, "kind": SYSTEM_SPEC,
        "title": "Stack map", "slug": STACK_SLUG, "prd_id": None, "item_id": None,
        "prd_hash": "", "set_id": "", "screen": STACK_SLUG, "version": 0,
        "status": "generated", "content_hash": digest, "governing": False,
        "accepted": False, "blob_status": "none", "generated": True,
        "freshness": exported.get("freshness"), "commit": exported.get("commit"),
        "gaps": list(exported.get("gaps") or []), "body": body,
        "chunks": [{"heading": "", "text": body, "content_hash": digest,
                    "extractor_version": EXTRACTOR_VERSION}],
        "alignment": spec_alignment.assess(db, None, [body], project_id=project_id),
        "cited_by": [] if cited == citations_svc.BUILT else None,
        "cited_by_state": cited,
    }


def _stack_snapshot(db: Session, project_id: str, version: str) -> dict:
    """A saved Stack snapshot read by its label (`@spec:stack@1.0`). A version that was
    never saved is refused naming the ones that were, never answered with the current map."""
    rows = [r for r in _spec_rows(db, project_id, STACK_SLUG) if r.status == LOCKED]
    row = next((r for r in rows if spec_label(r) == version), None)
    if row is None:
        have = ", ".join(spec_label(r) for r in rows) or "none"
        raise errors.NotFound(f"no Stack snapshot {version} (saved: {have})")
    # An older snapshot's chunks are no longer governing. `body_text` keeps SYSTEM_SPEC
    # text, sorts by ordinal, and restores `##` headings on snapshots stored before the
    # body was kept whole.
    return to_dict(row) | {"body": body_text(row), "generated": False}


def _spec_by_slug(db: Session, project_id: str, slug: str, version: str) -> dict:
    """A system spec read by slug (GRPH-3274). No version: the live one; failing that the
    newest approved, marked `live: false`; failing that the newest idea or draft, marked by
    its `version_state`. Always names `newer_approved` when a later approved version exists,
    and carries each diagram's type."""
    from app.services import diagrams as diagrams_svc

    rows = _spec_rows(db, project_id, slug)
    if not rows:
        raise errors.NotFound(f"no system spec with slug {slug!r}")
    if version:
        doc = next((r for r in reversed(rows) if spec_label(r) == version), None)
        if doc is None:
            have = ", ".join(spec_label(r) for r in rows)
            raise errors.NotFound(f"no version {version} of {slug} (have: {have})")
    else:
        doc, _ = live_or_newest(rows)
        if doc is None:
            doc = rows[-1]
    # The text that hashes to the row when a kept shape matches (GRPH-3390), so a row
    # stored before the saved text was kept reads back as it was written.
    body = text_for_rewrite(doc)
    state = reader_version_state(doc)
    live_row = next((r for r in rows if r.status == LOCKED and r.spec_state == "live"), None)
    newer = [r for r in rows if r.status == LOCKED
             and _version_key(spec_label(r)) > _version_key(spec_label(doc))]
    payload = {
        "body": body, "slug": slug, "spec_version": spec_label(doc),
        "version_state": state, "live": state == "live",
        "live_version": spec_label(live_row) if live_row is not None else None,
        "newer_approved": spec_label(newer[-1]) if newer else None,
        "diagrams": diagrams_svc.diagram_types(body),
        "alignment": spec_alignment.for_document(db, doc),
    }
    if state == "live":
        # GRPH-3464: the same evidence the Evidence tab shows, so an agent sent a compliance
        # ticket can read what is missing. Reading writes nothing; failing to read never
        # fails the spec.
        from app.services import spec_evidence

        try:
            with db.begin_nested():
                payload["evidence"] = spec_evidence.design_evidence(db, project_id, slug)
        except Exception:  # noqa: BLE001
            logger.exception("spec evidence unreadable for %s", slug)
            payload["evidence"] = None
    return _attach_public_review(
        db, project_id, to_dict(doc) | payload | citations_svc.cited_by_document(db, doc))


def _attach_public_review(db: Session, project_id: str, payload: dict) -> dict:
    """The Security review section on a system-spec read, without finding details.

    Exports and `get_document` are what leave the box and what an agent reads, so they
    carry `public_section` (summary, severity, item_id) and never a finding's details.
    The spec body is left unchanged: a review is not spec text (GRPH-3471).
    """
    if payload.get("kind") != SYSTEM_SPEC:
        return payload
    slug = (payload.get("slug") or "").strip()
    if not slug or slug == STACK_SLUG:
        return payload
    from app.services import spec_reviews as reviews_svc

    return payload | {"security_review": reviews_svc.public_section(
        db, project_id=project_id, slug=slug)}


def get_document(db: Session, project_id: str, doc_id: str = "", *, slug: str = "",
                 version: str = "") -> dict:
    """`stack` is the current generated map; `stack@2.0` (or `version="2.0"`) is that
    saved snapshot (GRPH-3276). The current map is read live, past the newest snapshot."""
    slug = (slug or "").strip()
    doc_id = (doc_id or "").strip()
    version = (version or "").strip()
    if "@" in slug:
        slug, _, at = slug.partition("@")
        version = version or at.strip()
    if "@" in doc_id and doc_id.partition("@")[0] == STACK_SLUG:
        doc_id, _, at = doc_id.partition("@")
        version = version or at.strip()
    if version and (slug == STACK_SLUG or (not slug and doc_id == STACK_SLUG)):
        return _stack_snapshot(db, project_id, version)
    if slug and slug != STACK_SLUG:
        return _spec_by_slug(db, project_id, slug, version)
    if slug == STACK_SLUG or (not slug and doc_id == STACK_SLUG):
        return _generated_stack(db, project_id)
    if not doc_id:
        raise errors.Validation("id or slug is required",
                                hint="id names a stored document; slug stack is the Stack map")
    doc = db.get(Document, doc_id)
    if doc is None or doc.project_id != project_id:
        raise errors.NotFound(f"document not found: {doc_id}")
    # GRPH-3008: `cited_by` / `cited_by_state` from the stored citations.
    return _attach_public_review(db, project_id, to_dict(doc) | {
        "alignment": spec_alignment.for_document(db, doc)}
            | citations_svc.cited_by_document(db, doc))


def _doc_status(doc: Document, chunk: DocumentChunk, approved: bool) -> str:
    if doc.kind == SYSTEM_SPEC:
        # idea, draft, approved, live or superseded: what the version is, not whether it governs
        return reader_version_state(doc)
    if not chunk.governing:
        return "superseded"
    if doc.status == "stale":
        return "stale"
    return "approved" if approved else "draft"


# `search_docs(kinds=...)` (GRPH-3000). `prd` is PRD baselines, `draft` is draft PRDs (and
# draft design rows), `design` is approved design documents. `preamble`, `reference` and
# `contract` are never the spec: searched only when named, and every hit names its kind.
SEARCH_KINDS = ("prd", "draft", "design", "preamble", "reference", "contract")
# What the Specs page search box reads when it names no kinds.
DEFAULT_SEARCH_KINDS = ("prd", "draft")
# The named kinds that search system specs too (GRPH-3274). Naming only the others
# (preamble, reference, contract) returns no spec hit.
SPEC_SEARCH_KINDS = frozenset({"prd", "draft", "design"})


def parse_kinds(raw: str | list[str] | tuple[str, ...] | None) -> tuple[str, ...] | None:
    """`kinds` as given (comma-separated or a list), or None when it names none. An unknown
    kind is refused, never silently dropped."""
    if raw is None:
        return None
    parts = raw.split(",") if isinstance(raw, str) else list(raw)
    kinds = tuple(dict.fromkeys(k.strip() for k in parts if k and k.strip()))
    bad = [k for k in kinds if k not in SEARCH_KINDS]
    if bad:
        raise errors.Validation(f"unknown search kind(s): {', '.join(bad)}",
                                hint=f"one of {', '.join(SEARCH_KINDS)}")
    return kinds or None


def _text_only_cands(db: Session, project_id: str, kinds: tuple[str, ...]) -> list[dict]:
    """Preamble and contract chunks: stored, never embedded, so matched by text only.

    The preamble is this project's governing one. A contract is the governing contract on each
    live link this project is an end of — the same rows the Specs library lists — wherever
    the document is held."""
    out: list[dict] = []
    docs: list[tuple[Document, dict]] = []
    if "preamble" in kinds:
        pre = db.scalars(select(Document).where(
            Document.project_id == project_id, Document.kind == "preamble",
            Document.set_id == "", Document.screen == "", Document.governing.is_(True),
        ).order_by(Document.version.desc())).first()
        if pre is not None:
            docs.append((pre, {}))
    if "contract" in kinds:
        from sqlalchemy import or_

        from app.models import ProjectLink
        from app.services import project_links as links_svc

        for link in db.scalars(select(ProjectLink).where(
                or_(ProjectLink.from_project_id == project_id,
                    ProjectLink.to_project_id == project_id),
                ProjectLink.removed_at.is_(None), ProjectLink.consent == "live").order_by(ProjectLink.id)):
            doc = links_svc.load_contract(db, link, missing="soft")
            if doc is not None:
                docs.append((doc, {"link_id": link.id}))
    for doc, extra in docs:
        for c in sorted(doc.chunks, key=lambda c: c.ordinal):
            if not c.governing:
                continue
            out.append({"source_id": doc.id, "document_id": doc.id, "kind": doc.kind,
                        "status": doc.kind, **extra, "version": doc.version,
                        "heading": c.heading, "text": c.text, "content_hash": c.content_hash})
    return out


def _spec_search_keep(
    db: Session, rows: list[Document], *, include_drafts: bool, history: bool,
) -> dict[str, str]:
    """Which rows of one spec slug search may return, mapped to the status the hit carries.

    A spec's current rows are worked out first, whatever the flags are: the live version,
    each approved version that is not live yet, the newest idea that no lock has taken,
    and the newest live draft of each PRD. A current row carries its own state and is
    never called superseded. Live is always returned; the others only with
    `include_drafts`.

    Every other row is history, returned only when `history` is true (`status` names
    `superseded`) and labelled superseded: without `include_drafts` only locked versions
    that a later one replaced, with it older idea saves and older or settled drafts too.
    """
    current: dict[str, str] = {}
    for r in rows:
        if r.status == LOCKED and _state_of(r) in ("live", "approved"):
            current[r.id] = _state_of(r)
    ideas = _idea_rows(rows)
    if ideas:
        current[ideas[-1].id] = "idea"
    for ref in sorted({r.prd_id for r in rows if r.status == DRAFT and r.prd_id}):
        # A draft can be stored under another reference to its PRD (its number, another
        # casing). It is still that PRD's draft, so resolve the PRD before reading how
        # far its approvals settled; a reference that names no PRD has settled nothing.
        prd = db.get(Prd, ref) or prd_svc.get_prd(db, ref, project_ids=[rows[0].project_id])
        if prd is not None and prd.project_id != rows[0].project_id:
            prd = None
        settled = _settled_through(db, rows, prd) if prd is not None else 0
        mine = [r for r in rows
                if r.status == DRAFT and r.prd_id == ref and r.version > settled]
        if mine:
            current[mine[-1].id] = "draft"
    keep = {doc_id: st for doc_id, st in current.items() if st == "live" or include_drafts}
    if history:
        for r in rows:
            if r.id not in current and (r.status == LOCKED or include_drafts):
                keep[r.id] = "superseded"
    return keep


def _live_ahead_of_same_spec(hits: list[dict]) -> list[dict]:
    """A live spec hit ranks ahead of an idea or draft of the same slug (GRPH-3274)."""
    out = list(hits)
    slugs = [h["slug"] for h in out
             if h.get("kind") == SYSTEM_SPEC and h.get("slug") and h.get("status") == "live"]
    for slug in dict.fromkeys(slugs):
        live_idx = [i for i, h in enumerate(out)
                    if h.get("kind") == SYSTEM_SPEC and h.get("slug") == slug
                    and h.get("status") == "live"]
        other_idx = [i for i, h in enumerate(out)
                     if h.get("kind") == SYSTEM_SPEC and h.get("slug") == slug
                     and h.get("status") in ("idea", "draft")]
        if not live_idx or not other_idx or min(live_idx) < min(other_idx):
            continue
        live_hits = [out[i] for i in live_idx]
        for i in reversed(live_idx):
            del out[i]
        insert_at = next(i for i, h in enumerate(out)
                         if h.get("kind") == SYSTEM_SPEC and h.get("slug") == slug
                         and h.get("status") in ("idea", "draft"))
        for j, hit in enumerate(live_hits):
            out.insert(insert_at + j, hit)
    return out


def search_docs(
    db: Session, project_id: str, query: str, *, top_k: int = 10, include_drafts: bool = False,
    include_design: bool = False, include_reference: bool = False,
    kinds: str | list[str] | tuple[str, ...] | None = None, status: str | None = None,
) -> dict:
    """Search the governing text: baselined PRD chunks, plus design chunks on request.

    `kinds` (GRPH-3000), when given, decides what is searched and the `include_*` flags are
    ignored; when absent the flags decide, as before. `status`, when given, keeps only hits
    whose `status` it names (comma-separated).

    Ranked by vector when the query and a chunk both have one; a chunk stored without a vector
    is matched by substring (`match: "text"`). A cosine and a term count do not compare, so
    the two rankings alternate: appending one to the other cut every text match off at `top_k`
    (GRPH-2804). A chunk whose text holds every query term ranks ahead of any vector match
    below `SIMILARITY_FLOOR` (GRPH-3001). `text_matches_cut` counts the text matches `top_k` still left out. A hit is not the spec: open the section
    with `get_prd` / `get_document`.
    """
    from app.embeddings import cosine_similarity

    terms = [t for t in re.findall(r"\w+", (query or "").lower()) if t]
    if not terms:
        raise errors.Validation("query is empty")
    named = parse_kinds(kinds)
    if named is not None:
        include_drafts, include_design = "draft" in named, "design" in named
        include_reference = "reference" in named
        search = named
    else:
        search = ("prd",) + (("draft",) if include_drafts else ()) + (
            ("design",) if include_design else ()) + (
            ("reference",) if include_reference else ())
    include_baselines = "prd" in search
    statuses = {x.strip() for x in (status or "").split(",") if x.strip()}
    # A retired baseline is history, not the spec, and its text may not be in the document a
    # hit opens (GRPH-3148). Under `kinds` it is searched only when `status` names
    # `superseded`; `draft` does not let it in. The older `include_drafts` flag keeps its
    # coupling when no kinds are named.
    include_superseded = "superseded" in statuses if named is not None else include_drafts

    def lexical(hit: dict) -> tuple[int, int]:
        """(distinct query terms present, total occurrences). Distinct terms come first, so a
        chunk repeating one common word does not outrank the chunk that has all of them."""
        low = f"{hit['heading']}\n{hit['text']}".lower()
        counts = [low.count(t) for t in set(terms)]
        return sum(1 for n in counts if n), sum(counts)

    unbaselined = 0
    cands: list[tuple[dict, list[float] | None]] = []
    indexed_prds = set(db.scalars(select(DocumentChunk.prd_id).where(
        DocumentChunk.project_id == project_id, DocumentChunk.kind == "prd",
        DocumentChunk.governing.is_(True))))
    for prd in db.scalars(select(Prd).where(Prd.project_id == project_id)):
        base = prd_svc.baseline_of(db, prd.id, project_id=prd.project_id)
        if base is None:
            unbaselined += 1
            if include_drafts:
                for heading, text in extract(prd.body):
                    cands.append(({"source_id": prd.id, "prd_id": prd.id, "kind": "prd",
                                   "version": prd.version, "status": "draft", "heading": heading,
                                   "text": text, "content_hash": content_hash(prd.body)}, None))
            continue
        if prd.id not in indexed_prds and include_baselines:
            # A baseline frozen before the index existed. Search is a read: match its body
            # lexically here and leave the write (and the embedding) to `/memory/backfill`.
            digest = content_hash(base.body)
            for heading, text in extract(base.body) or [("", base.body or "")]:
                cands.append(({"source_id": prd.id, "prd_id": prd.id, "kind": "prd",
                               "version": base.version, "status": "baseline",
                               "heading": heading, "text": text, "content_hash": digest}, None))
    rows = db.execute(
        select(DocumentChunk, Document)
        .outerjoin(Document, DocumentChunk.document_id == Document.id)
        .where(DocumentChunk.project_id == project_id)).all()
    verdicts: dict[str, bool] = {}
    latest_ref: dict[str, int] = {}
    spec_keep: dict[str, str] = {}
    history = "superseded" in statuses
    # A spec is searched when no kinds are named (live by default) or when `kinds` names
    # prd, draft or design. A caller narrowing to references, contracts or the preamble
    # gets no spec text mixed in: `kinds`, when given, decides what is searched.
    include_specs = named is None or bool(SPEC_SEARCH_KINDS & set(named))
    spec_slugs = {doc.slug for _, doc in rows if doc is not None and doc.kind == SYSTEM_SPEC}
    for slug in spec_slugs if include_specs else ():
        spec_keep.update(_spec_search_keep(
            db, _spec_rows(db, project_id, slug),
            include_drafts=include_drafts, history=history))
    seen_exact: set[str] = set()
    for c, doc in rows:
        if doc is None:  # PRD baseline chunk
            st = "baseline" if c.governing else "superseded"
            if st == "superseded" and not include_superseded:
                continue
            if st == "baseline" and not include_baselines:
                continue
            hit = {"source_id": c.prd_id, "prd_id": c.prd_id, "kind": "prd", "status": st}
        else:
            if doc.kind == REFERENCE and not doc.governing:
                # Never the spec: only on request, only the newest version of each title
                # (older versions are read by id), and every hit says `kind: "reference"`.
                if not include_reference:
                    continue
                if doc.screen not in latest_ref:
                    latest_ref[doc.screen] = max(db.scalars(select(Document.version).where(
                        Document.project_id == project_id, Document.kind == REFERENCE,
                        Document.set_id == "", Document.screen == doc.screen)))
                if doc.version != latest_ref[doc.screen]:
                    continue
                cands.append(({"source_id": doc.id, "document_id": doc.id, "kind": REFERENCE,
                               "status": "reference", "version": c.version, "heading": c.heading,
                               "text": c.text, "content_hash": c.content_hash}, c.embedding))
                continue
            if doc.kind == SYSTEM_SPEC:
                # Live by default. Ideas and drafts only with include_drafts, and only the
                # newest unlocked idea and the newest live draft of each PRD: every save is
                # a row, and older saves otherwise fill top_k and hide the live version
                # (GRPH-3274). History only when status names superseded.
                st = spec_keep.get(doc.id)
                if st is None:
                    continue
                label = spec_label(doc)
                hit = {"source_id": doc.id, "document_id": doc.id, "kind": doc.kind,
                       "status": st, "slug": doc.slug, "spec_version": label,
                       "version": label}
                if not _exact_row(doc):
                    # A row from before the saved text was kept: one chunk is one section.
                    cands.append(({**hit, "heading": c.heading, "text": c.text,
                                   "content_hash": c.content_hash}, c.embedding))
                elif doc.id not in seen_exact:
                    # A row that stores the saved text exactly (GRPH-3390): read it once,
                    # as the reader does, so a hit is a piece no longer than the embed
                    # limit and its text does not carry the heading line.
                    seen_exact.add(doc.id)
                    for s in reader_sections(doc):
                        cands.append(({**hit, "heading": s["heading"], "text": s["text"],
                                       "content_hash": s["content_hash"]}, None))
                continue
            if doc.kind in NEVER_INDEXED or (not doc.governing and not include_drafts):
                continue
            if doc.id not in verdicts:
                verdicts[doc.id] = spec_alignment.approved(db, doc)
            st = _doc_status(doc, c, verdicts[doc.id])
            if st in ("draft", "superseded"):
                if not include_drafts or (st == "superseded" and not include_superseded):
                    continue
            elif not include_design:
                continue
            hit = {"source_id": doc.id, "document_id": doc.id, "kind": doc.kind, "status": st}
            if st == "stale" and doc.stale_reason in ("preamble", "prd_baseline"):
                hit["stale_reason"] = doc.stale_reason
            if _exact_row(doc):
                if doc.id in seen_exact:
                    continue
                seen_exact.add(doc.id)
                for s in reader_sections(doc):
                    cands.append(({**hit, "version": c.version, "heading": s["heading"],
                                   "text": s["text"], "content_hash": s["content_hash"]},
                                  None))
                continue
        hit.update(version=c.version, heading=c.heading, text=c.text, content_hash=c.content_hash)
        cands.append((hit, c.embedding))
    cands.extend((hit, None) for hit in _text_only_cands(db, project_id, search))
    if statuses:
        cands = [(h, v) for h, v in cands if h["status"] in statuses]

    from app.config import settings
    qvec = None
    if settings.embed_provider != "stub" and any(v is not None for _, v in cands):
        from app.embeddings import safe_embed
        qvec = safe_embed(query)
    semantic: list[dict] = []
    text_ranked: list[tuple[tuple[int, int], dict]] = []
    vector_terms = 0  # the most distinct query terms any vector-ranked chunk contains
    for hit, vec in cands:
        rank = lexical(hit)
        if qvec is not None and vec is not None:
            vector_terms = max(vector_terms, rank[0])
            semantic.append({**hit, "match": "vector",
                             "score": round(cosine_similarity(qvec, vec), 6)})
        elif rank[0]:
            text_ranked.append((rank, {**hit, "match": "text", "score": rank[1]}))
    semantic.sort(key=lambda h: -h["score"])
    text_ranked.sort(key=lambda r: r[0], reverse=True)
    lexical_hits = [h for _, h in text_ranked]
    # The text side leads only when it holds more of the query's words than any embedded chunk
    # does; then the exact match is returned even at top_k=1.
    text_leads = bool(text_ranked) and text_ranked[0][0][0] > vector_terms
    first, second = (lexical_hits, semantic) if text_leads else (semantic, lexical_hits)
    alternated = [h for pair in zip_longest(first, second) for h in pair if h is not None]
    # A vector match below the floor waits until every chunk holding all the query's terms
    # has been placed; a partial text match still alternates with it.
    n_terms = len(set(terms))
    full_left = sum(1 for r, _ in text_ranked if r[0] == n_terms)
    merged: list[dict] = []
    weak: list[dict] = []
    for h in alternated:
        if h["match"] == "vector" and h["score"] < SIMILARITY_FLOOR and full_left:
            weak.append(h)
            continue
        merged.append(h)
        if h["match"] == "text" and lexical(h)[0] == n_terms:
            full_left -= 1
            if not full_left:
                merged.extend(weak)
                weak = []
    merged.extend(weak)
    merged = _live_ahead_of_same_spec(merged)
    k = max(1, int(top_k))
    hits = merged[:k]
    text_cut = sum(1 for h in merged[k:] if h["match"] == "text")
    ranking = ("lexical" if not semantic else "semantic" if not lexical_hits else "mixed")
    out = {"results": hits, "ranking": ranking, "text_matches_cut": text_cut,
           "similarity_floor": SIMILARITY_FLOOR,
           "include_drafts": include_drafts, "include_design": include_design,
           "include_reference": include_reference, "kinds": list(search)}
    if status is not None:
        out["status"] = sorted(statuses)
    if not include_reference:
        out["reference_note"] = ("reference documents were excluded; pass include_reference "
                                 "to search reviews, analyses and audits")
    if ranking != "semantic":
        out["ranking_note"] = ("ranking is lexical (substring match over stored text)"
                               if ranking == "lexical" else
                               "some chunks have no vector; those were matched by substring "
                               "(match: text, score: occurrences) and alternate with the "
                               "vector-ranked ones (match: vector, score: cosine); a chunk "
                               f"holding every query term ranks ahead of a vector match "
                               f"below cosine {SIMILARITY_FLOOR}")
        if text_cut:
            out["ranking_note"] += f"; {text_cut} substring match(es) were cut by top_k"
    if not hits:
        # Empty is not "no draft exists".
        out["note"] = ("no match; draft PRDs were excluded" if not include_drafts
                       else "no match") + (
            "; reference documents were excluded" if not include_reference else "") + (
            f" ({unbaselined} PRD(s) have no baseline)" if unbaselined and not include_drafts else "")
    return out
