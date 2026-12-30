"""Assistant conversation threads (AL-174).

Persistence for in-app AI assistant conversations scoped to an item or PRD, plus the
context-assembly that grounds each turn in the entity + its linked memory. The
tool-calling loop (AL-172), the SSE surface + endpoints (AL-175), and the approve/apply
flow (AL-177) build on this — here we only store the conversation and assemble grounding.
"""
from __future__ import annotations

import re
import uuid

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.models import AssistantMessage, AssistantThread, Document, Item, Prd, utcnow

ENTITY_TYPES = ("item", "prd", "document")  # document = a system-spec draft
_CONTEXT_BUDGET = 6000  # chars — a stand-in token budget; trims oversized entity bodies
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
    if entity_type == "document" and spec_draft_for(db, project_id, entity_id) is None:
        raise ValueError(f"spec draft not found: {entity_id}")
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
        extra = ""
        if len(text) > _CONTEXT_BUDGET:
            heads = section_headings(text)
            named = ", ".join(heads) if heads else "(no ## headings)"
            extra = ("\nThe draft is longer than this context, so the end was not shown. "
                     "Do not replace the whole text: that would drop what you were not shown. "
                     "Call update_spec_draft with heading set to one of: "
                     f"{named} and body set to that section only.")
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


def section_headings(body: str) -> list[str]:
    """`##` headings in body order, for a truncated draft the assistant may still edit."""
    out: list[str] = []
    for line in (body or "").splitlines():
        m = _HEADING.match(line)
        if m:
            out.append(m.group(1))
    return out


def replace_section(body: str, heading: str, new_text: str) -> str | None:
    """Replace one `## heading` section. None when that heading is not in the body.
    Text outside the section, including an unseen tail, is kept."""
    want = (heading or "").strip()
    if not want:
        return None
    lines = (body or "").splitlines(keepends=True)
    start = None
    end = len(lines)
    for i, line in enumerate(lines):
        m = _HEADING.match(line.rstrip("\r\n"))
        if m and start is None and m.group(1) == want:
            start = i
            continue
        if start is not None and m:
            end = i
            break
    if start is None:
        return None
    piece = f"## {want}\n{(new_text or '').rstrip()}\n"
    if end < len(lines):
        piece += "\n"
    return "".join(lines[:start]) + piece + "".join(lines[end:])
