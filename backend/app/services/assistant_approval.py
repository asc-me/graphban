"""Action safety & audit for the in-app assistant (AL-177) — propose-then-approve.

A write tool call the assistant makes does NOT execute. It's staged as a pending
`AssistantProposedAction`; the human `apply`s (which runs the underlying op, captures the
prior value for reversibility, and records an audit event attributed to
`assistant:<provider>`) or `reject`s. Because writes require explicit approval,
prompt-injected content in an item/PRD/memory can at most *propose* a rejected action —
it can never cause an unapproved write.

`executor()` is the `execute` the AL-172 tool loop calls: reads run immediately, writes
stage. AL-175 wires it into the SSE loop; the apply/reject endpoints call this too.
"""
from __future__ import annotations

import difflib
import uuid

from sqlalchemy.orm import Session

from app.models import AssistantProposedAction, AssistantThread, Item, Prd, utcnow
from app.providers.toolcall import ToolCall, ToolResult
from app.security import authz
from app.services import assistant as asst
from app.services import assistant_tools as at
from app.services import diagram_edit
from app.services import events as events_svc

_REVERTIBLE = {"update_item", "update_prd", "grill_apply", "edit_diagram", "update_spec_draft"}  # prior_value can be re-applied
_DRAFT_WRITES = ("update_spec_draft", "edit_diagram")  # the writes that change a spec draft's text


def _ctx(db: Session, thread: AssistantThread, user_id: str, defer=None,
         restoring: bool = False, reads: set[str] | None = None) -> at.ToolContext:
    return at.ToolContext(db=db, user_id=user_id, project_id=thread.project_id,
                          entity_type=thread.entity_type, entity_id=thread.entity_id,
                          thread_id=thread.id, defer=defer, restoring=restoring, reads=reads)


def process_call(
    db: Session, thread: AssistantThread, user_id: str, call: ToolCall,
    reads: set[str] | None = None,
) -> tuple[ToolResult, AssistantProposedAction | None]:
    """Route one tool call for the assistant loop: reads execute immediately; writes stage
    a pending proposal. Returns (result-fed-back-to-model, proposed action or None). The
    SSE surface uses the returned action to emit a `proposed_action` event.

    `reads` is one turn's record of the draft sections the model read in full. The caller
    keeps one set for the whole turn, so a read and the edit that follows it share it."""
    if not asst.thread_entity_ok(db, thread):
        return ToolResult(id=call.id, content="not found", is_error=True), None
    ctx = _ctx(db, thread, user_id, reads=reads)
    kind = at.tool_kind(call.name)
    if kind is None:
        return ToolResult(id=call.id, content=f"unknown tool: {call.name}", is_error=True), None
    if kind == "read":
        return at.dispatch(ctx, call), None  # dispatch enforces read authz
    # write → stage behind approval
    if not at.is_available(ctx, call.name):
        return ToolResult(id=call.id, is_error=True,
                          content=f"{call.name} is not available on a {ctx.entity_type} thread"), None
    if not authz.can_write(db, user_id, thread.project_id):
        return ToolResult(id=call.id, content="not authorized to write in this project", is_error=True), None
    # A diagram edit that cannot be drawn is not staged. An empty proposal would read as a
    # change that is not there.
    if thread.entity_type == "document" and call.name in _DRAFT_WRITES:
        # A draft write is staged with a fingerprint of the text it replaces. It is refused
        # here when the model was not shown that text, and at apply when the text has
        # changed since. `seen` is the server's: one sent by the model is dropped.
        args = {k: v for k, v in (call.input or {}).items() if k != "seen"}
        try:
            args["seen"] = at.draft_edit_seen(ctx, call.name, args)
        except ValueError as e:
            return ToolResult(id=call.id, content=str(e), is_error=True), None
        call = ToolCall(id=call.id, name=call.name, input=args)
    elif call.name == "edit_diagram":
        problem = diagram_edit.refusal(db, thread.entity_type, thread.entity_id, call.input or {})
        if problem:
            return ToolResult(id=call.id, content=problem, is_error=True), None
    action = stage(db, thread, call)
    return ToolResult(id=call.id, content=f"Proposed (awaiting your approval): {action.summary}"), action


def executor(db: Session, thread: AssistantThread, user_id: str):
    """The `execute` callback for run_tool_loop (non-streaming callers): reads execute,
    writes stage. SSE callers use process_call directly to surface proposals."""
    reads: set[str] = set()  # one loop is one turn

    def execute(call: ToolCall) -> ToolResult:
        return process_call(db, thread, user_id, call, reads)[0]

    return execute


def stage(db: Session, thread: AssistantThread, call: ToolCall) -> AssistantProposedAction:
    """Record a write as a pending proposed action. Does not execute or authz-check — the
    caller (executor) gates; apply() re-checks authz at execution time."""
    action = AssistantProposedAction(
        id="pa_" + uuid.uuid4().hex[:12],
        thread_id=thread.id,
        project_id=thread.project_id,
        tool=call.name,
        args=call.input or {},
        summary=_summarize(thread, call),
        status="pending",
        provider=thread.provider,
    )
    db.add(action)
    db.commit()
    db.refresh(action)
    return action


def action_statuses(db: Session, thread_id: str) -> dict[str, str]:
    """Each proposal's status now (pending | applied | rejected | reverted), by id."""
    return {a.id: a.status for a in _thread_actions(db, thread_id)}


def list_pending(db: Session, thread_id: str) -> list[AssistantProposedAction]:
    return [a for a in _thread_actions(db, thread_id) if a.status == "pending"]


def apply(db: Session, action_id: str, *, user_id: str,
          defer=None) -> tuple[AssistantProposedAction | None, str]:
    """Execute a pending proposal: authz-re-checked, prior value captured, audited. Returns
    (action, result_text). Non-pending or unauthorized → an error string, no state change."""
    action = db.get(AssistantProposedAction, action_id)
    if action is None:
        return None, "proposed action not found"
    if action.status != "pending":
        return action, f"already {action.status}"
    thread = db.get(AssistantThread, action.thread_id)
    if thread is None or not asst.thread_entity_ok(db, thread):
        return action, "not found"
    ctx = _ctx(db, thread, user_id, defer)

    prior = _capture_prior(db, ctx, action)  # snapshot BEFORE the change, for revert
    result = at.dispatch(ctx, ToolCall(id=action.id, name=action.tool, input=action.args))
    if result.is_error:
        return action, result.content  # leave pending so it can be retried/rejected

    if prior is not None and thread.entity_type == "document":
        # The draft version this write made. Undo must not drop a later save (GRPH-3389).
        from app.services import diagram_edit

        head = diagram_edit.draft_head(db, thread.entity_id)
        if head is not None:
            prior = {**prior, "after_version": head.version}
    action.prior_value = prior
    action.status = "applied"
    action.decided_at = utcnow()
    events_svc.record(
        db, actor_type="user", actor_id=user_id, surface="rest",
        action="assistant_apply", target_type=thread.entity_type, target_id=thread.entity_id,
        project_id=thread.project_id,
        meta={"origin": f"assistant:{action.provider}", "tool": action.tool,
              "args": action.args, "prior": prior},
    )
    db.commit()
    return action, result.content


def reject(db: Session, action_id: str) -> AssistantProposedAction | None:
    action = db.get(AssistantProposedAction, action_id)
    if action is None or action.status != "pending":
        return action
    action.status = "rejected"
    action.decided_at = utcnow()
    db.commit()
    return action


def revert(db: Session, action_id: str, *, user_id: str) -> tuple[AssistantProposedAction | None, str]:
    """Undo an applied write by re-applying its captured prior value (update_* only)."""
    action = db.get(AssistantProposedAction, action_id)
    if action is None:
        return None, "proposed action not found"
    if action.status != "applied":
        return action, f"cannot revert a {action.status} action"
    if action.tool not in _REVERTIBLE or not action.prior_value:
        return action, f"{action.tool} is not revertible"
    thread = db.get(AssistantThread, action.thread_id)
    if thread is None or not asst.thread_entity_ok(db, thread):
        return action, "not found"
    ctx = _ctx(db, thread, user_id, restoring=True)
    if thread.entity_type == "document" and "after_version" in action.prior_value:
        from app.services import diagram_edit

        head = diagram_edit.draft_head(db, thread.entity_id)
        if head is None or head.version != action.prior_value["after_version"]:
            return action, ("not undone: the draft was saved again after this change, and undoing "
                            "would drop that later save. Edit the newest version instead.")
    # grill_apply and edit_diagram rewrote the body; undo them with a plain field restore.
    if action.tool == "grill_apply":
        revert_tool = "update_prd"
    elif action.tool == "edit_diagram":
        revert_tool = {"prd": "update_prd", "document": "update_spec_draft"}.get(thread.entity_type, "update_item")
    else:
        revert_tool = action.tool
    result = at.dispatch(ctx, ToolCall(id=action.id, name=revert_tool, input=action.prior_value))
    if result.is_error:
        return action, result.content
    action.status = "reverted"
    action.decided_at = utcnow()
    events_svc.record(
        db, actor_type="user", actor_id=user_id, surface="rest", action="assistant_revert",
        target_type=thread.entity_type, target_id=thread.entity_id, project_id=thread.project_id,
        meta={"tool": action.tool, "restored": action.prior_value},
    )
    db.commit()
    return action, result.content


# ---- helpers ----
def _thread_actions(db: Session, thread_id: str) -> list[AssistantProposedAction]:
    from sqlalchemy import select

    return list(db.scalars(
        select(AssistantProposedAction)
        .where(AssistantProposedAction.thread_id == thread_id)
        .order_by(AssistantProposedAction.created_at.asc())
    ).all())


def _capture_prior(db: Session, ctx: at.ToolContext, action: AssistantProposedAction) -> dict | None:
    """Snapshot the fields the write will change, so the action is reversible."""
    if action.tool == "update_item":
        item = db.get(Item, ctx.entity_id)
        if item:
            return {k: getattr(item, k) for k in action.args if k in ("status", "description", "effort")}
    elif action.tool == "update_prd":
        prd = db.get(Prd, ctx.entity_id)
        if prd:
            return {k: getattr(prd, k) for k in action.args if k in ("body", "status")}
    elif action.tool == "grill_apply":  # a whole-body rewrite — snapshot the body to restore
        prd = db.get(Prd, ctx.entity_id)
        if prd:
            return {"body": prd.body}
    elif action.tool == "update_spec_draft" or (action.tool == "edit_diagram" and ctx.entity_type == "document"):
        from app.services import diagram_edit

        body = diagram_edit.load_body(db, "document", ctx.entity_id)
        if body is not None:
            return {"body": body}
    elif action.tool == "edit_diagram":
        if ctx.entity_type == "prd":
            prd = db.get(Prd, ctx.entity_id)
            if prd:
                return {"body": prd.body}
        else:
            item = db.get(Item, ctx.entity_id)
            if item:
                return {"description": item.description}
    return None


def _summarize(thread: AssistantThread, call: ToolCall) -> str:
    args = call.input or {}
    if call.name == "update_item":
        changes = ", ".join(f"{k}={v!r}" for k, v in args.items())
        return f"Update {thread.entity_id}: {changes}"
    if call.name == "update_spec_draft":
        heading = args.get("heading")
        part = f"the {heading.strip()} section" if isinstance(heading, str) and heading.strip() else "the whole text"
        return f"Update spec draft {thread.entity_id}: {part}"
    if call.name == "update_prd":
        return f"Update PRD {thread.entity_id}: {', '.join(args)}"
    if call.name == "create_item":
        return f"Create item: {args.get('title', '')!r}"
    if call.name == "add_memory":
        text = str(args.get("text", ""))
        return f"Propose memory: {text[:60]}"
    if call.name == "link_items":
        return f"Link {thread.entity_id} → {args.get('target_id', '?')} ({args.get('type', 'dependency')})"
    if call.name == "decompose_prd":
        return f"Decompose PRD {thread.entity_id} into tracked tasks"
    if call.name == "grill_apply":
        return f"Rewrite PRD {thread.entity_id} body from this conversation"
    if call.name == "edit_diagram":
        convert = str(args.get("convert") or "").strip()
        if convert == "sketch_to_mermaid":
            return f"Convert the sketch in {thread.entity_id} to a Mermaid flowchart"
        if convert == "mermaid_to_sketch":
            return f"Convert the Mermaid diagram in {thread.entity_id} to a sketch"
        lang = str(args.get("lang") or "diagram").strip() or "diagram"
        return f"Change the {lang} diagram in {thread.entity_id}"
    return f"{call.name}({args})"


TEXT_DIFF_LIMIT = 20000  # chars; a longer diff is cut and says so
_NO_NEWLINE = "\\ No newline at end of file"


def _unified(before: str, after: str) -> str:
    # difflib keeps a last line that has no trailing newline as an unterminated
    # record. Joining those records concatenates "-old" and "+new" into "-old+new",
    # which the card reads as one deletion. Terminate each record and mark the
    # missing newline, including when the only change is that newline.
    records: list[str] = []
    for rec in difflib.unified_diff(
            before.splitlines(keepends=True), after.splitlines(keepends=True),
            fromfile="before", tofile="after"):
        if rec.endswith("\n"):
            records.append(rec)
        else:
            records.append(rec + "\n")
            records.append(_NO_NEWLINE + "\n")
    diff = "".join(records)
    if not diff:
        return "(the proposed text is the same as the current text)"
    if len(diff) > TEXT_DIFF_LIMIT:
        diff = diff[:TEXT_DIFF_LIMIT] + f"\n… diff cut at {TEXT_DIFF_LIMIT} characters"
    return diff


def text_diff_for(db: Session, thread: AssistantThread, action: AssistantProposedAction,
                  user_id: str = "") -> str | None:
    """The unified diff of the text a pending update_prd or update_spec_draft would replace,
    or None when the action proposes no text. Shown on the approve card so it is seen first."""
    args = action.args or {}
    if action.tool == "update_prd" and thread.entity_type == "prd":
        new_body = args.get("body")
        prd = db.get(Prd, thread.entity_id)
        if not isinstance(new_body, str) or prd is None:
            return None
        return _unified(prd.body or "", new_body)
    if action.tool == "update_spec_draft" and thread.entity_type == "document":
        try:
            text, start, end, heading = at._draft_text_target(_ctx(db, thread, user_id), args)
        except ValueError:
            return None
        new = args["body"]
        if heading:
            from app.services import assistant as asst
            replaced = asst.replace_section(text, heading, new)
            if replaced is None:
                return None
            return _unified(text, replaced)
        return _unified(text, new)
    return None
