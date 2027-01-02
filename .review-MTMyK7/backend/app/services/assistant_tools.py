"""Assistant tool surface (AL-173).

The curated, safe set of operations the in-app assistant may call, wired to existing
service implementations (no new business logic). Each tool advertises a JSON-Schema the
tool-calling layer (AL-172) surfaces to the model; `dispatch` runs a `ToolCall` scoped to
the conversation's entity + project and gated by the caller's authz — an AI action can
never exceed what the user could do.

Writes execute here; the AL-177 approve/apply flow wraps `dispatch` (using `tool_kind`)
to STAGE a write as a proposed-action instead of running it. The registry makes adding
the remaining PRD tools (link_items, decompose_prd, grill-apply) a one-entry change.
"""
# area: fleet
from __future__ import annotations

import json
from dataclasses import dataclass
from typing import Callable

from sqlalchemy.orm import Session

from app.providers.toolcall import ToolCall, ToolResult, ToolSpec
from app.security import authz
from app.services import diagram_edit
from app.services import items as items_svc
from app.services import links as links_svc
from app.services import mcp_proxy
from app.services import memory as mem_svc
from app.services import prds as prd_svc

_STR = {"type": "string"}
#: A task's type (GRPH-1358): one of `items.KINDS`. A plain string, not an enum: these
#: schemas are sent with every question, and an enum on both tools puts the stable prefix
#: past `test_prompt_cache_threshold`'s line. The service refuses any other value naming
#: the choices, and its `next` refusal (GRPH-3485) names them too.
_KIND = _STR


@dataclass
class ToolContext:
    """Scoping for one assistant turn: who is asking, and about which entity."""
    db: Session
    user_id: str
    project_id: str
    entity_type: str  # item | prd | document (a spec draft)
    entity_id: str
    thread_id: str = ""  # set for tools that read the conversation itself (grill_apply)
    # Schedules the model calls a completion triggers; None runs them inline (GRPH-3080).
    defer: Callable[[Callable[[], None]], None] | None = None
    # Undo restores the captured full draft. The model never sets this: a truncated
    # rewrite must still be refused, and a restore is the text that was saved.
    restoring: bool = False
    # Fingerprints of the draft sections read in full this turn (read_spec_section).
    # A section past the context cut may be changed only after it was read.
    reads: set[str] | None = None


@dataclass(frozen=True)
class _Tool:
    spec: ToolSpec
    kind: str  # read | write
    handler: Callable[[ToolContext, dict], str]
    entity_types: tuple[str, ...] = ()  # empty = available for any thread


# ---- handlers (each reuses an existing service op; returns a compact result string) ----
def _get_item_details(ctx: ToolContext, inp: dict) -> str:
    item_id = inp.get("item_id") or (ctx.entity_id if ctx.entity_type == "item" else "")
    readable = authz.readable_project_ids(ctx.db, ctx.user_id)
    d = items_svc.get_item_details(ctx.db, item_id, readable=readable)
    # The project check is the read's own, not only the link placeholder's: an id is global,
    # and the assistant must not read further than the user could (GRPH-1063).
    if d is None or d.get("project_id") not in readable:
        return f"item not found: {item_id}"
    return json.dumps(d, default=str)


def _search_items(ctx: ToolContext, inp: dict) -> str:
    rows = items_svc.search_items(ctx.db, query=inp.get("query", ""), project_id=ctx.project_id)
    return json.dumps([{"id": i.id, "title": i.title, "status": i.status} for i in rows[:10]])


def _search_memory(ctx: ToolContext, inp: dict) -> str:
    hits = mem_svc.search_memory(ctx.db, inp.get("query", ""), project_id=ctx.project_id)
    return json.dumps([s.text for s, _ in hits])


#: What the assistant's `update_item` may write. `kind` is here because a task needs a type
#: before it moves to `next` (GRPH-3485): a tool that can set the status must be able to set
#: the type the refusal asks for. `assistant_approval` snapshots the same fields for undo.
ITEM_UPDATE_FIELDS = ("status", "description", "effort", "kind")


def _update_item(ctx: ToolContext, inp: dict) -> str:
    # Scoped to the thread's item — the assistant can't retarget another item.
    fields = {k: inp[k] for k in ITEM_UPDATE_FIELDS if k in inp}
    if not fields:
        return f"no updatable fields provided ({' | '.join(ITEM_UPDATE_FIELDS)})"
    item = items_svc.update_item(ctx.db, ctx.entity_id, defer=ctx.defer, **fields)
    return f"updated {item.id}: {', '.join(fields)}" if item else f"item not found: {ctx.entity_id}"


def _create_item(ctx: ToolContext, inp: dict) -> str:
    title = (inp.get("title") or "").strip()
    if not title:
        return "title is required"
    # `kind` absent stays None, so the service default applies and nothing is guessed here.
    item = items_svc.create_item(ctx.db, title=title, description=inp.get("description", ""),
                                 project_id=ctx.project_id, kind=inp.get("kind"))
    return f"created {item.id}: {item.title}"


def _write_draft(ctx: ToolContext, body: str, what: str) -> str:
    """Save `body` as the next version of the spec draft this thread is about. The PRD
    body is never touched; a stale or locked draft is refused by put_draft and raises."""
    from app.services import assistant as asst
    from app.services import documents as docs_svc

    doc = asst.spec_draft_for(ctx.db, ctx.project_id, ctx.entity_id)
    if doc is None:
        raise ValueError(f"spec draft not found: {ctx.entity_id}")
    if doc.status != docs_svc.DRAFT:
        raise ValueError(f"{ctx.entity_id} is not a draft; its text is not edited here")
    out = docs_svc.put_draft(
        ctx.db, project_id=doc.project_id, body=body, title=doc.title, slug=doc.slug,
        prd_id=doc.prd_id, created_by=f"user:{ctx.user_id}", base=docs_svc.spec_label(doc))
    return f"updated {what} in spec draft {out.get('spec_version') or ctx.entity_id}"


_CHANGED = ("not applied: {what} changed after this was proposed, so the change was written "
            "against text that is no longer there. Ask for the change again.")


def _draft_text(ctx: ToolContext) -> str:
    from app.services import assistant as asst
    from app.services import documents as docs_svc

    doc = asst.spec_draft_for(ctx.db, ctx.project_id, ctx.entity_id)
    if doc is None:
        raise ValueError(f"spec draft not found: {ctx.entity_id}")
    return docs_svc.body_text(doc) or ""


def _draft_text_target(ctx: ToolContext, inp: dict) -> tuple[str, int, int, str]:
    """(draft text, start, end, heading) of what an update_spec_draft call replaces.
    Raises with the reason when the call names no body or no single section."""
    from app.services import assistant as asst

    if not isinstance(inp.get("body"), str):
        raise ValueError("body is required")
    heading = inp.get("heading")
    heading = heading.strip() if isinstance(heading, str) else ""
    text = _draft_text(ctx)
    if not heading:
        return text, 0, len(text), ""
    sec = asst.find_section(text, heading)
    if isinstance(sec, str):
        raise ValueError(sec)
    return text, sec.start, sec.end, heading


def _unseen_text(ctx: ToolContext, text: str, start: int, end: int, heading: str) -> str | None:
    """Why this text edit would drop text the assistant was not shown. None when it was shown."""
    from app.services import assistant as asst

    if asst.span_seen(text, start, end, ctx.reads):
        return None
    if not heading:
        return ("this draft is longer than the assistant was shown, so a whole-text replace "
                "would drop the unseen end. Name a heading and send only that section.")
    if end - start > asst._READ_BUDGET:
        return (f"the {heading} section was not shown in full and is too long to read here, "
                f"so replacing it would drop text the assistant has not seen. "
                f"The person can edit it in the draft editor.")
    return (f"the {heading} section was not shown in full, so replacing it would drop text "
            f"the assistant has not seen. Call read_spec_section with heading {heading!r} "
            f"first, then send the change.")


def _draft_diagram_plan(ctx: ToolContext, inp: dict) -> diagram_edit.Plan:
    """The diagram change on this thread's draft. Raises with the reason when it cannot be
    drawn, or when it would replace a block the assistant was not shown."""
    from app.services import assistant as asst

    text = _draft_text(ctx)
    planned = diagram_edit.plan(text, inp)
    if isinstance(planned, str):
        raise ValueError(planned)
    seen = inp.get("seen")
    if isinstance(seen, str) and seen:
        if draft_diagram_mark(planned) != seen:
            raise ValueError(_CHANGED.format(what="the diagram"))
        return planned
    span = diagram_edit.replaced_span(text, inp)
    if span is not None and not asst.span_seen(text, span[0], span[1], ctx.reads):
        inside = [s.heading for s in asst.sections(text) if s.start <= span[0] and span[1] <= s.end]
        how = (f"Call read_spec_section with heading {inside[0]!r} first, then send the change."
               if inside else "The person can edit it in the draft editor.")
        raise ValueError(
            f"this draft's {planned.before_lang} diagram was not shown in full, so replacing "
            f"it would drop a drawing the assistant has not seen. {how}")
    return planned


def draft_diagram_mark(planned: diagram_edit.Plan) -> str:
    from app.services import assistant as asst

    return asst.mark(f"{planned.before_lang}\n{planned.before}")


def draft_edit_seen(ctx: ToolContext, name: str, inp: dict) -> str:
    """Check a draft write before it is staged. Returns the fingerprint of the text it
    would replace; apply refuses the write if that text has changed by then. Raises with
    the reason when the write would replace text the assistant was not shown."""
    from app.services import assistant as asst

    if name == "edit_diagram":
        return draft_diagram_mark(_draft_diagram_plan(ctx, inp))
    text, start, end, heading = _draft_text_target(ctx, inp)
    problem = _unseen_text(ctx, text, start, end, heading)
    if problem:
        raise ValueError(problem)
    return asst.mark(text[start:end])


def _read_spec_section(ctx: ToolContext, inp: dict) -> str:
    from app.services import assistant as asst

    text = _draft_text(ctx)
    sec = asst.find_section(text, str(inp.get("heading") or ""))
    if isinstance(sec, str):
        raise ValueError(sec)
    chunk = text[sec.start:sec.end]
    if len(chunk) > asst._READ_BUDGET:
        raise ValueError(
            f"the {sec.heading} section is {len(chunk)} characters, more than can be read "
            f"here ({asst._READ_BUDGET}). It cannot be changed in this chat; the person can "
            f"edit it in the draft editor.")
    if ctx.reads is not None:
        ctx.reads.add(asst.mark(chunk))
    return chunk


def _update_spec_draft(ctx: ToolContext, inp: dict) -> str:
    from app.services import assistant as asst

    if ctx.restoring:
        # Undo is not a rewrite: it puts back the full text captured before the edit.
        if not isinstance(inp.get("body"), str):
            raise ValueError("body is required")
        return _write_draft(ctx, inp["body"], "the text")
    text, start, end, heading = _draft_text_target(ctx, inp)
    seen = inp.get("seen")
    if isinstance(seen, str) and seen:
        # Staged with the text it replaces fingerprinted. A save since then is not dropped.
        if asst.mark(text[start:end]) != seen:
            what = f"the {heading} section" if heading else "the draft"
            raise ValueError(_CHANGED.format(what=what))
    else:
        problem = _unseen_text(ctx, text, start, end, heading)
        if problem:
            raise ValueError(problem)
    if heading:
        replaced = asst.replace_section(text, heading, inp["body"])
        if replaced is None:
            raise ValueError(f"no section headed {heading!r} in this draft")
        return _write_draft(ctx, replaced, f"the {heading} section")
    return _write_draft(ctx, inp["body"], "the text")


def _edit_diagram(ctx: ToolContext, inp: dict) -> str:
    """Write the planned body. A refusal raises so dispatch marks the result an error
    and apply leaves the proposal pending instead of recording a change that did not happen."""
    # An approved PRD's diagram is the frozen baseline. Checked here, on the apply path,
    # so approving the card cannot write a copy even if update_prd would also refuse a
    # body edit that stays approved.
    frozen = diagram_edit.approved_refusal(ctx.db, ctx.entity_type, ctx.entity_id)
    if frozen:
        raise ValueError(frozen)
    if ctx.entity_type == "document":
        planned = _draft_diagram_plan(ctx, inp)
        return _write_draft(ctx, planned.new_body, f"the {planned.after_lang or 'new'} diagram")
    planned = diagram_edit.plan_for(ctx.db, ctx.entity_type, ctx.entity_id, inp)
    if isinstance(planned, str):
        raise ValueError(planned)
    if ctx.entity_type == "prd":
        prd = prd_svc.update_prd(ctx.db, ctx.entity_id, body=planned.new_body)
        if prd is None:
            raise ValueError(f"prd not found: {ctx.entity_id}")
    else:
        item = items_svc.update_item(ctx.db, ctx.entity_id, description=planned.new_body)
        if item is None:
            raise ValueError(f"item not found: {ctx.entity_id}")
    return f"updated the {planned.after_lang or 'new'} diagram on {ctx.entity_id}"


def _update_prd(ctx: ToolContext, inp: dict) -> str:
    fields = {k: inp[k] for k in ("body", "status") if k in inp}
    if not fields:
        return "no updatable fields provided (body | status)"
    prd = prd_svc.update_prd(ctx.db, ctx.entity_id, **fields)
    return f"updated {prd.id}: {', '.join(fields)}" if prd else f"prd not found: {ctx.entity_id}"


def _add_memory(ctx: ToolContext, inp: dict) -> str:
    text = (inp.get("text") or "").strip()
    if not text:
        return "text is required"
    is_item = ctx.entity_type == "item"
    shard = mem_svc.add_memory(
        ctx.db, text_body=text, scope="item" if is_item else "global",
        item_id=ctx.entity_id if is_item else None, project_id=ctx.project_id,
        # enters as a candidate for human review (AL-49) — never straight into trusted memory
        status="candidate", origin="assistant", source=f"assistant: {ctx.entity_id}",
    )
    return f"proposed memory {shard.id} (candidate — needs review)"


def _link_items(ctx: ToolContext, inp: dict) -> str:
    # Scoped to THIS item as one endpoint; the model names the other + link type.
    target = (inp.get("target_id") or "").strip()
    if not target:
        return "target_id is required"
    if target == ctx.entity_id:
        return "cannot link an item to itself"
    if mcp_proxy.enabled():
        # A linked box holds no authority over links: the cloud arbitrates the org boundary,
        # and a local write here would be one it never saw (GRPH-1063).
        return "links are managed by the linked cloud org on this instance; use link_items via MCP"
    # The same scope rule as the MCP tool (GRPH-1063); its refusal surfaces as a tool error.
    ia, ib = links_svc.link_endpoints(
        ctx.db, ctx.entity_id, target,
        readable=authz.readable_project_ids(ctx.db, ctx.user_id),
        writable=authz.writable_project_ids(ctx.db, ctx.user_id))
    link = links_svc.create_link(  # raises ValueError on a bad type → surfaced as a tool error
        ctx.db, a=ia.id, b=ib.id, type_=inp.get("type") or "dependency",
        reason=inp.get("reason", ""), project_id=ia.project_id)
    return f"linked {ctx.entity_id} → {target} ({link.type})"


def _decompose_prd(ctx: ToolContext, inp: dict) -> str:
    prd = prd_svc.get_prd(ctx.db, ctx.entity_id)
    if prd is None:
        return f"prd not found: {ctx.entity_id}"
    # Always create=True. A refused draft must not read as "already fully tracked" —
    # that is the absence-as-clean hole. DecomposeRequiresApproval propagates to
    # dispatch, which marks is_error.
    result = prd_svc.decompose(ctx.db, prd, create=True, include_prose=bool(inp.get("include_prose")))
    created = result.get("created", [])
    leftover = _decompose_leftovers(result)
    if not created:
        if leftover:
            # GRPH-2005: nothing filed is not "fully tracked" when decompose said some
            # acceptance landed on no item — that is the absence-as-clean hole.
            return (f"{prd.id}: no new tasks created, but the PRD is NOT fully tracked — "
                    + "; ".join(leftover))
        return f"{prd.id}: no uncovered sections to decompose (already fully tracked)"
    reply = f"decomposed {prd.id}: created {len(created)} task(s): {', '.join(created)}"
    if leftover:
        reply += " — left over: " + "; ".join(leftover)
    return reply


def _decompose_leftovers(result: dict) -> list[str]:
    """Each of decompose's answers about acceptance it did not file, rendered for a person.

    `unassigned_clauses` maps to no section; `unfiled_section_clauses` names a section no
    call will file (GRPH-2004), or a clause a rebaseline added to a section an in-flight
    item still covers (GRPH-2573, and those entries carry `items`); `unfiled_pieces` is a
    split piece whose clauses reached no item. An empty (or null) answer adds nothing.
    The held-item key is part of the sentence: dropping it leaves the clause visible and
    the item to extend unnamed, which is the report the planner cannot act on.
    """
    out: list[str] = []
    unassigned = result.get("unassigned_clauses") or []
    if unassigned:
        out.append(f"{len(unassigned)} acceptance clause(s) map to no section: "
                   + " | ".join(unassigned))
    unfiled = result.get("unfiled_section_clauses") or []
    framed = [u for u in unfiled if not u.get("items")]
    added = [u for u in unfiled if u.get("items")]
    if framed:
        out.append(f"{len(framed)} acceptance clause(s) name a section no task will be filed for: "
                   + " | ".join(f"{u['clause']} ({', '.join(u.get('sections') or [])})"
                                for u in framed))
    if added:
        out.append(
            f"{len(added)} acceptance clause(s) added since a rebaseline are on no item: "
            + " | ".join(
                f"{u['clause']} ({', '.join(u.get('sections') or [])}); "
                f"held by {', '.join(u.get('items') or [])}"
                for u in added))
    pieces = result.get("unfiled_pieces") or []
    if pieces:
        out.append(f"{len(pieces)} split piece(s) reached no task: "
                   + " | ".join(f"{p['section']} / {p['heading']}" for p in pieces))
    return out


def _thread_history(ctx: ToolContext) -> list[dict]:
    """This conversation as a grill transcript ({role, text}) for grill_apply."""
    if not ctx.thread_id:
        return []
    from app.services import assistant as asst_svc  # lazy: avoids a service import cycle

    thread = asst_svc.get_thread(ctx.db, ctx.thread_id)
    if thread is None:
        return []
    return [{"role": m.role, "text": m.content} for m in thread.messages
            if m.content and m.role in ("user", "assistant")]


def _grill_apply(ctx: ToolContext, inp: dict) -> str:
    prd = prd_svc.get_prd(ctx.db, ctx.entity_id)
    if prd is None:
        return f"prd not found: {ctx.entity_id}"
    history = _thread_history(ctx)
    if not history:
        return "no conversation yet to fold into the PRD"
    new_body = prd_svc.grill_apply(ctx.db, ctx.entity_id, history)
    updated = prd_svc.update_prd(ctx.db, ctx.entity_id, body=new_body)
    if updated is None:
        return f"prd not found: {ctx.entity_id}"
    return f"rewrote PRD {ctx.entity_id} body from the conversation ({len(new_body)} chars)"


_TOOLS: dict[str, _Tool] = {
    "get_item_details": _Tool(
        ToolSpec("get_item_details", "Read an item's full detail.",
                 {"type": "object", "properties": {"item_id": _STR}}),
        "read", _get_item_details),
    "search_items": _Tool(
        ToolSpec("search_items", "Search this project's items by free text.",
                 {"type": "object", "properties": {"query": _STR}, "required": ["query"]}),
        "read", _search_items),
    "search_memory": _Tool(
        ToolSpec("search_memory", "Semantic search over this project's published memory.",
                 {"type": "object", "properties": {"query": _STR}, "required": ["query"]}),
        "read", _search_memory),
    "update_item": _Tool(
        ToolSpec("update_item", "Update THIS item's status, description, effort, or kind.",
                 {"type": "object", "properties": {
                     "status": _STR, "description": _STR, "effort": {"type": "integer"},
                     "kind": _KIND}}),
        "write", _update_item, entity_types=("item",)),
    "create_item": _Tool(
        ToolSpec("create_item", "Create a new backlog item in this project.",
                 {"type": "object", "properties": {"title": _STR, "description": _STR,
                                                   "kind": _KIND},
                  "required": ["title"]}),
        "write", _create_item),
    "update_prd": _Tool(
        ToolSpec("update_prd", "Update THIS PRD's body or status.",
                 {"type": "object", "properties": {"body": _STR, "status": _STR}}),
        "write", _update_prd, entity_types=("prd",)),
    "edit_diagram": _Tool(
        ToolSpec(
            "edit_diagram",
            "Propose a diagram change on THIS item, PRD or spec draft. Nothing is written until the person "
            "approves. convert=\"sketch_to_mermaid\" turns the first sketch into a flowchart with "
            "one node per shape and one edge per arrow; convert=\"mermaid_to_sketch\" turns the "
            "first flowchart back into a sketch. Or pass lang (\"mermaid\" or \"sketch\") and source "
            "(the block text, fences optional) to replace that block, or to add one when there is none.",
            {"type": "object", "properties": {"convert": _STR, "lang": _STR, "source": _STR}},
        ),
        "write", _edit_diagram, entity_types=("item", "prd", "document"),
    ),
    "update_spec_draft": _Tool(
        ToolSpec("update_spec_draft", "Change THIS spec draft's text. Nothing is written until the "
                 "person approves; the PRD body is not changed. Pass heading to replace one ## "
                 "section and keep the rest; omit heading only when the whole draft was shown. "
                 "A section that was not shown in full must be read with read_spec_section first.",
                 {"type": "object", "properties": {"body": _STR, "heading": _STR},
                  "required": ["body"]}),
        "write", _update_spec_draft, entity_types=("document",)),
    "read_spec_section": _Tool(
        ToolSpec("read_spec_section", "Read one ## section of THIS spec draft in full, by its "
                 "heading. Use it for a section the context did not show in full, before "
                 "changing that section or a diagram inside it.",
                 {"type": "object", "properties": {"heading": _STR}, "required": ["heading"]}),
        "read", _read_spec_section, entity_types=("document",)),
    "add_memory": _Tool(
        ToolSpec("add_memory", "Propose a memory shard (enters review as a candidate).",
                 {"type": "object", "properties": {"text": _STR}, "required": ["text"]}),
        "write", _add_memory),
    "link_items": _Tool(
        ToolSpec("link_items", "Link THIS item to another item (default type: dependency).",
                 {"type": "object", "properties": {"target_id": _STR, "type": _STR, "reason": _STR},
                  "required": ["target_id"]}),
        "write", _link_items, entity_types=("item",)),
    "decompose_prd": _Tool(
        ToolSpec("decompose_prd", "Break THIS PRD's un-covered sections into tracked backlog items.",
                 {"type": "object", "properties": {"include_prose": {"type": "boolean"}}}),
        "write", _decompose_prd, entity_types=("prd",)),
    "grill_apply": _Tool(
        ToolSpec("grill_apply", "Rewrite THIS PRD's body to fold in the decisions from this conversation.",
                 {"type": "object", "properties": {}}),
        "write", _grill_apply, entity_types=("prd",)),
}


def available_tools(ctx: ToolContext) -> list[ToolSpec]:
    """The tools applicable to this thread's entity type (e.g. update_prd only on a PRD
    thread), for advertising to the model."""
    return [t.spec for t in _TOOLS.values() if not t.entity_types or ctx.entity_type in t.entity_types]


def tool_kind(name: str) -> str | None:
    """`read` | `write` | None — the seam AL-177 uses to gate writes behind approval."""
    tool = _TOOLS.get(name)
    return tool.kind if tool else None


def is_available(ctx: ToolContext, name: str) -> bool:
    """Whether a tool exists and applies to this thread's entity type — lets the approval
    engine (AL-177) validate a staged write without executing it."""
    tool = _TOOLS.get(name)
    return bool(tool) and (not tool.entity_types or ctx.entity_type in tool.entity_types)


def dispatch(ctx: ToolContext, call: ToolCall) -> ToolResult:
    """Run a tool call, scoped + authz-gated. Never raises — failures come back as an
    `is_error` result so the model can self-correct."""
    tool = _TOOLS.get(call.name)
    if tool is None:
        return ToolResult(id=call.id, content=f"unknown tool: {call.name}", is_error=True)
    if tool.entity_types and ctx.entity_type not in tool.entity_types:
        return ToolResult(id=call.id, is_error=True,
                          content=f"{call.name} is not available on a {ctx.entity_type} thread")
    permitted = (authz.can_write if tool.kind == "write" else authz.can_read)(
        ctx.db, ctx.user_id, ctx.project_id)
    if not permitted:
        return ToolResult(id=call.id, is_error=True,
                          content=f"not authorized to {tool.kind} in this project")
    try:
        return ToolResult(id=call.id, content=tool.handler(ctx, call.input or {}))
    except Exception as e:  # noqa: BLE001 — surface as a tool error, never crash the loop
        return ToolResult(id=call.id, content=f"error: {e}", is_error=True)
