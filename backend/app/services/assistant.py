"""Assistant conversation threads (AL-174).

Persistence for in-app AI assistant conversations scoped to an item or PRD, plus the
context-assembly that grounds each turn in the entity + its linked memory. The
tool-calling loop (AL-172), the SSE surface + endpoints (AL-175), and the approve/apply
flow (AL-177) build on this — here we only store the conversation and assemble grounding.
"""
# area: fleet
from __future__ import annotations

import hashlib
import re
import uuid
from dataclasses import dataclass

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.models import AssistantMessage, AssistantThread, Document, Item, Prd, utcnow

ENTITY_TYPES = ("item", "prd", "document")  # document = a PRD's spec draft
# One loader per entity type: returns the entity's project_id, or None when it does not exist.
# Every type in ENTITY_TYPES must have one (a test fails otherwise), so a new type cannot skip
# the project check.
_ENTITY_PROJECT = {
    "item": lambda db, eid: (lambda e: e.project_id if e else None)(db.get(Item, eid)),
    "prd": lambda db, eid: (lambda e: e.project_id if e else None)(db.get(Prd, eid)),
    "document": lambda db, eid: _spec_draft_project(db, eid),
}


def entity_in_project(db: Session, entity_type: str, entity_id: str, project_id: str) -> bool:
    """True only when the entity exists and belongs to `project_id`."""
    loader = _ENTITY_PROJECT.get(entity_type)
    if loader is None:
        return False
    owner = loader(db, entity_id)
    return owner is not None and owner == project_id


def thread_entity_ok(db: Session, thread: AssistantThread) -> bool:
    return entity_in_project(db, thread.entity_type, thread.entity_id, thread.project_id)


_CONTEXT_BUDGET = 6000  # chars — a stand-in token budget; trims oversized entity bodies
_READ_BUDGET = 24000  # chars — the longest draft section read_spec_section returns
_HEADING = re.compile(r"^##\s+(.*\S)\s*$")


def create_thread(
    db: Session,
    *,
    project_id: str,
    entity_type: str,
    entity_id: str,
    provider: str = "",
    model: str = "",
    title: str = "",
) -> AssistantThread:
    if entity_type not in ENTITY_TYPES:
        raise ValueError(f"entity_type must be one of {ENTITY_TYPES}: {entity_type!r}")
    if not entity_in_project(db, entity_type, entity_id, project_id):
        raise LookupError("not found")
    thread = AssistantThread(
        id="th_" + uuid.uuid4().hex[:12],
        project_id=project_id,
        entity_type=entity_type,
        entity_id=entity_id,
        provider=provider,
        model=model,
        title=title,
    )
    db.add(thread)
    db.commit()
    db.refresh(thread)
    return thread


def get_thread(db: Session, thread_id: str) -> AssistantThread | None:
    return db.get(AssistantThread, thread_id)


def set_thread_model(db: Session, thread_id: str, *, provider: str, model: str = "") -> AssistantThread | None:
    """Pick the provider/model that drives a thread (AL-176 model picker)."""
    thread = db.get(AssistantThread, thread_id)
    if thread is None:
        return None
    thread.provider = provider
    thread.model = model
    thread.updated_at = utcnow()
    db.commit()
    db.refresh(thread)
    return thread


def list_threads(
    db: Session, *, project_id: str, entity_type: str | None = None, entity_id: str | None = None
) -> list[AssistantThread]:
    """Threads in a project, most-recently-active first; optionally scoped to one entity."""
    stmt = select(AssistantThread).where(AssistantThread.project_id == project_id)
    if entity_type is not None:
        stmt = stmt.where(AssistantThread.entity_type == entity_type)
    if entity_id is not None:
        # A spec draft saves a new row on each approved edit. The conversation belongs to
        # the draft line (project, slug, PRD), so listing by the new version still finds it.
        if entity_type == "document":
            ids = draft_line_ids(db, project_id, entity_id)
            stmt = stmt.where(AssistantThread.entity_id.in_(ids))
        else:
            stmt = stmt.where(AssistantThread.entity_id == entity_id)
    stmt = stmt.order_by(AssistantThread.updated_at.desc())
    return list(db.scalars(stmt).all())


def add_message(
    db: Session,
    thread_id: str,
    *,
    role: str,
    content: str = "",
    tool_calls: list | None = None,
    tool_results: list | None = None,
    proposed_actions: list | None = None,
) -> AssistantMessage | None:
    """Append a turn, assigning the next `seq` within the thread and bumping the thread's
    `updated_at` so list ordering reflects recent activity."""
    thread = db.get(AssistantThread, thread_id)
    if thread is None:
        return None
    next_seq = db.scalar(
        select(func.coalesce(func.max(AssistantMessage.seq), -1)).where(
            AssistantMessage.thread_id == thread_id
        )
    ) + 1
    msg = AssistantMessage(
        id="msg_" + uuid.uuid4().hex[:12],
        thread_id=thread_id,
        seq=next_seq,
        role=role,
        content=content,
        tool_calls=tool_calls or [],
        tool_results=tool_results or [],
        proposed_actions=proposed_actions or [],
    )
    db.add(msg)
    thread.updated_at = utcnow()  # touch so the thread sorts to the top of list_threads
    db.commit()
    db.refresh(msg)
    return msg


def thread_context(db: Session, thread: AssistantThread) -> str:
    """Grounding for the assistant: the thread's entity (PRD body or item detail) plus its
    linked memory, trimmed to a budget. The tool-calling loop prepends this as context;
    AL-175 can extend it with linked code."""
    if not thread_entity_ok(db, thread):
        return "(entity not found)"
    if thread.entity_type == "prd":
        prd = db.get(Prd, thread.entity_id)
        if prd is None:
            return f"(PRD {thread.entity_id} not found)"
        body = _trim(prd.body or "(empty)")
        return f"PRD — {prd.title} ({prd.status}):\n{body}"

    if thread.entity_type == "document":
        from app.services import documents as docs_svc

        doc = spec_draft_for(db, thread.project_id, thread.entity_id)
        if doc is None:
            return f"(spec draft {thread.entity_id} not found)"
        label = docs_svc.spec_label(doc) if doc.kind == "system_spec" else f"v{doc.version}"
        text = docs_svc.body_text(doc) or "(empty)"
        extra = draft_edit_note(text)
        return (f"Spec draft — {doc.title} {label} ({doc.status}, of {doc.prd_id}); "
                f"edits change THIS draft, never the PRD body:\n"
                f"{_trim(text)}{extra}")

    item = db.get(Item, thread.entity_id)
    if item is None:
        return f"(item {thread.entity_id} not found)"
    parts = [f"Item {item.id} — {item.title} ({item.status})"]
    if item.description:
        parts.append(_trim(item.description))
    if item.touchpoints:
        parts.append("Touchpoints: " + ", ".join(item.touchpoints))
    linked = _linked_memory(db, item.project_id, item.id)
    if linked:
        parts.append("Linked memory:\n" + "\n".join(f"- {t}" for t in linked))
    return "\n".join(parts)


def _linked_memory(db: Session, project_id: str, item_id: str, limit: int = 5) -> list[str]:
    from app.services import memory as mem_svc

    shards = [s for s in mem_svc.list_shards(db, project_id=project_id) if s.item_id == item_id]
    return [s.text for s in shards[:limit]]


def _trim(text: str) -> str:
    if len(text) <= _CONTEXT_BUDGET:
        return text
    return text[:_CONTEXT_BUDGET].rstrip() + "\n…(truncated)"


def _spec_draft_project(db: Session, doc_id: str) -> str | None:
    """The project of the PRD spec draft a document thread is about. None when the row is
    not one (a reference, an idea with no PRD, a locked version), so the thread's project
    check reads it as not found."""
    doc = db.get(Document, doc_id)
    if doc is None or spec_draft_for(db, doc.project_id, doc_id) is None:
        return None
    return doc.project_id


def spec_draft_for(db: Session, project_id: str, doc_id: str) -> Document | None:
    """The PRD spec draft this thread may read or write, or None (not found).

    The row must be in `project_id`, a `system_spec` owned by a PRD, and the newest
    draft of that line. A document in another project, a reference, an idea with no
    PRD, or a locked version is not found — loading by id alone would leak it.
    """
    from app.services import diagram_edit

    doc = db.get(Document, doc_id)
    if (doc is None or doc.project_id != project_id or doc.kind != "system_spec"
            or not doc.prd_id):
        return None
    head = diagram_edit.draft_head(db, doc_id)
    if (head is None or head.project_id != project_id or head.kind != "system_spec"
            or not head.prd_id or head.status != "draft"):
        return None
    return head


def draft_line_ids(db: Session, project_id: str, doc_id: str) -> list[str]:
    """Every version id of the draft line this document belongs to (project, slug, PRD)."""
    doc = db.get(Document, doc_id)
    if (doc is None or doc.project_id != project_id or not doc.slug or not doc.prd_id):
        return [doc_id]
    ids = list(db.scalars(select(Document.id).where(
        Document.project_id == project_id, Document.kind == doc.kind,
        Document.slug == doc.slug, Document.prd_id == doc.prd_id)).all())
    return ids or [doc_id]


@dataclass(frozen=True)
class Section:
    """One `## heading` section of a draft: the heading line up to the next `##` line."""
    heading: str
    start: int  # character offset of the heading line
    end: int    # offset of the next `##` heading line, or the end of the text


def sections(body: str) -> list[Section]:
    """`##` sections in body order. A `## ` line inside a ``` block is not a heading."""
    out: list[Section] = []
    pos = 0
    fenced = False
    text = body or ""
    for line in text.splitlines(keepends=True):
        if line.startswith("```"):
            fenced = not fenced
        elif not fenced:
            m = _HEADING.match(line.rstrip("\r\n"))
            if m:
                if out:
                    out[-1] = Section(out[-1].heading, out[-1].start, pos)
                out.append(Section(m.group(1), pos, len(text)))
        pos += len(line)
    return out


def section_headings(body: str) -> list[str]:
    """`##` headings in body order."""
    return [s.heading for s in sections(body)]


def find_section(body: str, heading: str) -> Section | str:
    """The one section with this heading, or the reason there is not exactly one."""
    want = re.sub(r"^#+\s*", "", (heading or "").strip())  # "## End" names End
    if not want:
        return "heading is required"
    found = [s for s in sections(body) if s.heading == want]
    if not found:
        return f"no section headed {want!r} in this draft"
    if len(found) > 1:
        return (f"{len(found)} sections are headed {want!r}, so the heading does not say "
                f"which one to change. The person can edit them in the draft editor.")
    return found[0]


def mark(text: str) -> str:
    """A short fingerprint of text the assistant was shown. An edit is applied only while
    the text it replaces still has the fingerprint it had when it was shown."""
    return hashlib.sha256((text or "").encode("utf-8")).hexdigest()[:16]


def span_seen(text: str, start: int, end: int, reads: set[str] | None = None) -> bool:
    """Whether the assistant was shown all of text[start:end].

    thread_context shows the first `_CONTEXT_BUDGET` characters. Past that, a span counts
    as shown only when it lies inside a section read in full this turn (read_spec_section
    records that section's `mark` in `reads`).
    """
    if len(text) <= _CONTEXT_BUDGET or end <= _CONTEXT_BUDGET:
        return True
    for s in sections(text):
        if s.start <= start and end <= s.end and mark(text[s.start:s.end]) in (reads or ()):
            return True
    return False


def draft_edit_note(text: str) -> str:
    """What a long draft's context says about the text that was cut. '' for a draft shown whole."""
    if len(text) <= _CONTEXT_BUDGET:
        return ""
    secs = sections(text)
    names = [s.heading for s in secs]
    shown = [s.heading for s in secs if s.end <= _CONTEXT_BUDGET and names.count(s.heading) == 1]
    cut = [s.heading for s in secs if s.end > _CONTEXT_BUDGET and names.count(s.heading) == 1]
    note = ("\nThe draft is longer than this context, so the rest was not shown. Do not replace "
            "the whole text: that would drop what you were not shown. Change one section at a "
            "time: call update_spec_draft with heading and body set to that section only.")
    if shown:
        note += f" Shown in full above: {', '.join(shown)}."
    if cut:
        note += (f" Not shown in full: {', '.join(cut)}. Call read_spec_section with the heading "
                 "before you change one of those, or a diagram inside it; a change to a section "
                 "you have not read is refused.")
    twice = sorted({n for n in names if names.count(n) > 1})
    if twice:
        note += (f" More than one section is headed {', '.join(twice)}; a heading that does not "
                 "name one section cannot be changed here.")
    if not shown and not cut:
        note += (" This draft has no ## section that can be named, so its text cannot be changed "
                 "here. The person can edit it in the draft editor.")
    return note


def replace_section(body: str, heading: str, new_text: str) -> str | None:
    """Replace the one `## heading` section. None when there is not exactly one.
    Text outside the section is kept."""
    sec = find_section(body, heading)
    if isinstance(sec, str):
        return None
    new = (new_text or "").strip("\n")
    first, _, rest = new.partition("\n")
    m = _HEADING.match(first.rstrip("\r"))
    if m and m.group(1) == sec.heading:  # the model sent the heading line too
        new = rest.strip("\n")
    # Keep the spacing the section ended with: the blank lines before the next heading,
    # or the way the text ends. A stored draft reads back exactly as written.
    old = body[sec.start:sec.end]
    tail = old[len(old.rstrip()):]
    return body[:sec.start] + f"## {sec.heading}\n{new.rstrip()}{tail}" + body[sec.end:]
