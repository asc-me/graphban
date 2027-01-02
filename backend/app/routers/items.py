from datetime import datetime
from typing import Literal

from fastapi import APIRouter, BackgroundTasks, Depends, HTTPException
from pydantic import BaseModel
from sqlalchemy.orm import Session

from app import errors
from app.db import get_db
from app.models import User
from app.schemas import (
    ItemCreate, ItemOut, ItemUpdate, ItemWritten, OwnerCloseIn, ReorderIn, ResolveIn, SnoozeIn, WaitAnswerIn,
    item_list_row,
)
from app.security import authz
from app.security.deps import get_current_user
from app.services import collision as collision_svc
from app.services import fleet as fleet_svc
from app.services import items as items_svc
from app.services import projects as projects_svc
from app.services import rulings as rulings_svc
from app.services import handles
from app.services import touchpoint_check
from app.services import waits as waits_svc

router = APIRouter(prefix="/items", tags=["items"])


@router.get("", response_model=None)
def list_items(
    project_id: str | None = None,
    status: str | None = None,
    fields: Literal["lean", "full"] = "lean",
    db: Session = Depends(get_db),
    user: User = Depends(get_current_user),
):
    """Lean rows by default (GRPH-1228): no description, evidence or bounce_reason — 8 MB on a
    1,100-item project, none of it drawn by a list. `?fields=full` or `GET /items/{id}` for them.

    Rendered inside `batched_row_lookups` (GRPH-1898): a row's PRD key and its `question_state`
    each used to cost their own statements, so the page cost grew with the row count — 135
    statements for 400 rows against the 7 the same page needs batched.
    """
    authz.require_readable(db, user.id, project_id)
    rows = items_svc.list_items(db, project_id=project_id, status=status)
    with items_svc.batched_row_lookups(db, rows):
        if fields == "full":
            return [ItemOut.model_validate(r).model_dump(mode="json", by_alias=True) for r in rows]
        return [item_list_row(r) for r in rows]


def _warning_areas(touchpoints) -> list:
    """Symbol touchpoints warn as their file (GRPH-2609).

    `touchpoint_check` compares the stored string to a file path, so `pkg/a.py::foo`
    matches nothing and warns even when `pkg/a.py` is in the map. The warning is about
    the file the symbol lives in. A glob, or a name that is not `file::name`, is left
    as written.
    """
    out = []
    for raw in touchpoints or []:
        area = raw
        if isinstance(raw, str) and "::" in raw and not any(c in raw for c in "*?["):
            file, _, name = raw.partition("::")
            file, name = file.strip().rstrip("/"), name.strip()
            if file and name and "/" not in name and "::" not in name:
                area = file
        out.append(area)
    return out


def _with_warnings(db: Session, item, touchpoints) -> ItemWritten:
    """The item as `ItemOut`, plus `touchpoint_warnings` for the paths just written (GRPH-1393)."""
    out = ItemWritten.model_validate(item)
    out.touchpoint_warnings = touchpoint_check.warnings(
        db, item.project_id, _warning_areas(touchpoints))
    return out


@router.post("", response_model=ItemWritten, status_code=201)
def create_item(
    body: ItemCreate,
    db: Session = Depends(get_db),
    user: User = Depends(get_current_user),
):
    writable = authz.writable_project_ids(db, user.id)
    pid = body.project_id or (writable[0] if writable else None)
    authz.require_writable(db, user.id, pid)
    projects_svc.refuse_if_archived(db, pid, "creating an item")  # GRPH-1955
    if body.status == "blocked":
        # GRPH-3352. A ticket born blocked needs a reason; a question carries its own.
        items_svc.refuse_blocked_without_reason(db, None, status="blocked",
                                                tags=body.tags, question=body.question)
    if (body.subject or "").strip() and not body.project_id and len(writable) > 1:
        # GRPH-3108: a subject belongs to one project; with several, the caller names it.
        raise HTTPException(422, "a question with a subject names its project: send project_id")
    reporter = {"name": user.name, "handle": handles.project_handle(db, user, pid), "avatar": user.avatar}
    try:
        created = items_svc.create_item(
            db,
            title=body.title,
            description=body.description,
            tags=body.tags,
            effort=body.effort,
            status=body.status,
            project_id=pid,
            touchpoints=body.touchpoints,
            prd_id=body.prd_id,
            prd_section=body.prd_section,
            reporter=reporter,
            question=body.question,
            options=body.options,
            question_kind=body.question_kind,
            subject=body.subject,
            kind=body.kind,
            line_id=body.line_id,
            severity=body.severity,
            blocks=body.blocks,
        )
        written = _with_warnings(db, created, body.touchpoints)
        if created.id in db.info.get("line_defaulted", ()):
            written.line_defaulted = True
        return written
    except items_svc.MissingAttestation as e:
        raise HTTPException(409, str(e))
    except waits_svc.SubjectOpen as e:
        raise errors.Refused(409, str(e), rule_id="decision.one_open_per_subject",
                             target=("item", e.open_item.key)) from e
    except ValueError as e:
        raise HTTPException(422, str(e))


@router.patch("/reorder", response_model=list[ItemOut])
def reorder(
    body: ReorderIn,
    db: Session = Depends(get_db),
    user: User = Depends(get_current_user),
):
    # Every project the reordered items span must be writable by the caller.
    rows = [items_svc.get_item(db, i) for i in body.ordered_ids]
    for pid in {r.project_id for r in rows if r is not None}:
        authz.require_writable(db, user.id, pid, "item")
    return items_svc.reorder_items(db, body.ordered_ids)


@router.get("/collision-clusters")
def collision_clusters(
    project_id: str | None = None,
    status: str | None = None,
    db: Session = Depends(get_db),
    user: User = Depends(get_current_user),
):
    """Non-colliding clusters over a project's items (AL-192 / PRD-10 v2): items whose
    (actual-or-predicted) code touch-areas overlap are grouped, so distinct groups are safe
    to run concurrently. Defaults to the unstarted pool (backlog + next) when no status."""
    authz.require_readable(db, user.id, project_id)
    return {"clusters": collision_svc.clusters_for_project(db, project_id, status)}


@router.get("/blockers")
def blockers(
    project_id: str | None = None,
    db: Session = Depends(get_db),
    user: User = Depends(get_current_user),
):
    """Blocked items for triage (snoozed ones hidden); decision waits carry question/options."""
    authz.require_readable(db, user.id, project_id)
    return {"blockers": waits_svc.triage_blockers(db, project_id)}


class CollisionDecisionIn(BaseModel):
    project_id: str
    members: list[str]
    decision: str
    order: list[str] | None = None
    snooze_until: datetime | None = None


def _decision_out(r) -> dict:
    return {"id": r.id, "project_id": r.project_id, "members": r.members, "decision": r.decision,
            "order": r.order, "links_added": r.links_added,
            "snooze_until": r.snooze_until.isoformat() if r.snooze_until else None,
            "decided_by": r.decided_by,
            "undone_at": r.undone_at.isoformat() if r.undone_at else None}


@router.get("/collision-triage")
def collision_triage(project_id: str, db: Session = Depends(get_db),
                     user: User = Depends(get_current_user)):
    """Colliding clusters with no live decision (GRPH-1138)."""
    authz.require_readable(db, user.id, project_id)
    return {"clusters": collision_svc.triage(db, project_id)}


@router.get("/collision-decisions")
def collision_decisions(project_id: str, db: Session = Depends(get_db),
                        user: User = Depends(get_current_user)):
    authz.require_readable(db, user.id, project_id)
    return {"decisions": [_decision_out(r) for r in collision_svc.decisions(db, project_id)]}


@router.post("/collision-decisions")
def decide_collision(body: CollisionDecisionIn, db: Session = Depends(get_db),
                     user: User = Depends(get_current_user)):
    """Serialize, allow parallel, hold, override or snooze one cluster. Override is the
    project owner's alone (a REST caller is a person, never a worker credential)."""
    authz.require_writable(db, user.id, body.project_id)
    owner = authz.project_role(db, user.id, body.project_id) == "owner"
    try:
        row = collision_svc.decide(
            db, body.project_id, body.members, body.decision,
            authority="owner" if owner else "writer", actor=user.id,
            order=body.order, snooze_until=body.snooze_until)
    except collision_svc.OverrideRefused as exc:
        raise HTTPException(403, str(exc))
    except collision_svc.DecisionError as exc:
        raise HTTPException(409, str(exc))
    return _decision_out(row)


@router.delete("/collision-decisions/{decision_id}")
def undo_collision_decision(decision_id: int, db: Session = Depends(get_db),
                            user: User = Depends(get_current_user)):
    from app.models import CollisionDecision

    row = db.get(CollisionDecision, decision_id)
    if row is None:
        raise HTTPException(404, "decision not found")
    authz.require_writable(db, user.id, row.project_id)
    return _decision_out(collision_svc.undo(db, decision_id, actor=user.id))


@router.get("/{item_id}", response_model=ItemOut)
def get_item(item_id: str, db: Session = Depends(get_db), user: User = Depends(get_current_user)):
    item = items_svc.get_item(db, item_id)
    if item is None:
        raise HTTPException(404, "item not found")
    # Authorize by the item's project — without this, any authenticated user could
    # read any item by id, across tenants (AL-76 caught this). 404 hides existence.
    authz.require_readable(db, user.id, item.project_id, "item")
    return item


@router.get("/{item_id}/instructions")
def get_item_instructions(item_id: str, db: Session = Depends(get_db),
                          user: User = Depends(get_current_user)):
    """The instruction text each attempt's child was sent (GRPH-3731), for anyone who can read
    the project. An attempt with no kept text says `recorded: false` — "not recorded"."""
    from sqlalchemy import select

    from app.models import Delegation
    from app.services import agent_instructions as instr_svc

    item = items_svc.get_item(db, item_id)
    if item is None:
        raise HTTPException(404, "item not found")
    authz.require_readable(db, user.id, item.project_id, "item")
    rows = db.scalars(select(Delegation).where(Delegation.item_id == item.id)
                      .order_by(Delegation.created_at)).all()
    return {"item": item.key,
            "attempts": [{"delegation_id": r.id, **instr_svc.for_delegation(db, r)}
                         for r in rows]}


@router.get("/{item_id}/pieces")
def get_item_pieces(item_id: str, db: Session = Depends(get_db),
                    user: User = Depends(get_current_user)):
    """A block's pieces, each done, running or waiting (GRPH-2840). `pieces` is null when the
    item is not a block, which is not the same as a block with nothing done."""
    from app.services import pieces as pieces_svc

    item = items_svc.get_item(db, item_id)
    if item is None:
        raise HTTPException(404, "item not found")
    authz.require_readable(db, user.id, item.project_id, "item")
    pieces = pieces_svc.for_item(db, item)
    return {"item": item.key, "pieces": pieces,
            "counts": pieces_svc.counts(pieces) if pieces is not None else None}


@router.patch("/{item_id}", response_model=ItemWritten)
def update_item(
    item_id: str,
    body: ItemUpdate,
    background: BackgroundTasks,
    db: Session = Depends(get_db),
    user: User = Depends(get_current_user),
):
    existing = items_svc.get_item(db, item_id)
    if existing is None:
        raise HTTPException(404, "item not found")
    authz.require_writable(db, user.id, existing.project_id, "item")
    projects_svc.refuse_if_archived(db, existing.project_id, "updating an item")  # GRPH-1955
    changes = body.model_dump(exclude_unset=True)
    # GRPH-832: `reach` is set HERE and never by `update_item`, because `update_item` is the
    # verb every agent holds and this route is the one a bearer JWT reaches. Popped before the
    # service call rather than filtered inside it, so the split is visible at the boundary
    # that enforces it.
    declared_reach = changes.pop("reach", None)
    if any(isinstance(e, dict) and e.get("adapter") == items_svc.OWNER_CLOSE_ADAPTER
           for e in (changes.get("evidence") or [])):
        # THE CALL (GRPH-1030). JWT PATCH can otherwise mint any attestation the gate
        # will read, including one wearing this adapter. Owner-close has its own
        # route so the closer, the adapter name, and the owner check cannot drift.
        raise HTTPException(
            403,
            "an owner.close receipt cannot be written via PATCH; "
            "POST /api/items/{id}/owner-close",
        )
    if changes.get("blocker") is not None:
        # GRPH-1960. A blocker names what it waits on, or it is refused before any write.
        items_svc.refuse_unnamed_blocker(db, existing, changes["blocker"],
                                         tags=changes.get("tags"))
    if changes.get("status") == "blocked":
        # GRPH-3352. Marking blocked needs a reason — the same rule and the same words
        # the agent path gets, so the page can say what to add.
        items_svc.refuse_blocked_without_reason(db, existing, status="blocked",
                                                blocker=changes.get("blocker"),
                                                tags=changes.get("tags"))
    try:
        if declared_reach is not None:
            items_svc.set_reach(db, existing, declared_reach)
        # Completion fires the judge and the lesson extractor, which are model calls
        # (GRPH-399). Scheduled here so the response does not wait on them.
        item = items_svc.update_item(
            db, item_id, defer=background.add_task, actor_role="person", **changes)
    except items_svc.EvidenceRequired as e:
        # GRPH-2370: `meta` carries the work mark the rule read, as the MCP boundary does.
        raise errors.Refused(409, str(e), rule_id=items_svc.ENGINE_EVIDENCE_RULE,
                             meta=fleet_svc.refused_work(e))
    except items_svc.MissingAttestation as e:
        # 409, not 422: the request is well formed and the caller is permitted — the ITEM is
        # not in a state that may be completed (GRPH-543). A 422 would read as "you sent
        # something malformed" and send the caller editing their payload.
        raise HTTPException(409, str(e))
    except ValueError as e:
        raise HTTPException(422, str(e))
    if item is None:
        raise HTTPException(404, "item not found")
    if changes.get("touchpoints"):
        return _with_warnings(db, item, changes["touchpoints"])
    return item


@router.post("/{item_id}/owner-close", response_model=ItemOut)
def owner_close(
    item_id: str,
    body: OwnerCloseIn,
    background: BackgroundTasks,
    db: Session = Depends(get_db),
    user: User = Depends(get_current_user),
):
    """Close a hand-merged item as the project owner (GRPH-1030). JWT only."""
    existing = items_svc.get_item(db, item_id)
    if existing is None:
        raise HTTPException(404, "item not found")
    authz.require_project_owner(db, user.id, existing.project_id)
    closer = {"id": user.id, "handle": handles.project_handle(db, user, existing.project_id), "name": user.name}
    try:
        item = items_svc.owner_close(
            db, item_id, closer=closer, commit=body.commit, pr_url=body.pr_url,
            kind=body.kind, note=body.note, url=body.url, defer=background.add_task,
        )
    except items_svc.MissingAttestation as e:
        raise HTTPException(409, str(e))
    except items_svc.PRCooldown as e:
        raise HTTPException(409, str(e))
    except ValueError as e:
        raise HTTPException(422, str(e))
    if item is None:
        raise HTTPException(404, "item not found")
    return item


@router.post("/{item_id}/resolve", response_model=ItemOut)
def resolve_item(
    item_id: str,
    body: ResolveIn,
    background: BackgroundTasks,
    db: Session = Depends(get_db),
    user: User = Depends(get_current_user),
):
    """Close an item as a duplicate or superseded, as the project owner (GRPH-1671). JWT only:
    it skips the completion gate, so it has its own route and owner check, as owner-close
    does, rather than riding on PATCH."""
    existing = items_svc.get_item(db, item_id)
    if existing is None:
        raise HTTPException(404, "item not found")
    authz.require_project_owner(db, user.id, existing.project_id)
    try:
        item = items_svc.resolve_item(
            db, item_id, kind=body.kind, of=body.of, reason=body.reason,
            actor=str(handles.project_handle(db, user, existing.project_id) or user.name or user.id), defer=background.add_task)
    except items_svc.ResolutionRefused as e:
        raise errors.Refused(409, str(e), rule_id=items_svc.RESOLUTION_RULE,
                             meta={"reason": e.reason}, target=("item", existing.id))
    if item is None:
        raise HTTPException(404, "item not found")
    return item


def _blocker_action(db: Session, user: User, item_id: str, run):
    existing = items_svc.get_item(db, item_id)
    if existing is None:
        raise HTTPException(404, "item not found")
    authz.require_writable(db, user.id, existing.project_id, "item")
    try:
        return run(existing.id)
    except waits_svc.ActionRefused as e:
        raise HTTPException(409, str(e))
    except rulings_svc.AcceptNeedsPerson as e:
        raise errors.Refused(403, str(e), rule_id="ruling.accept_by_person")
    except rulings_svc.QuestionChanged as e:
        raise errors.Refused(409, str(e), rule_id="ruling.accept_current_version",
                             meta={"question_version": e.version})
    except rulings_svc.SaysSameNeeded as e:
        raise errors.Refused(422, str(e), rule_id="ruling.says_same_needed")
    except ValueError as e:
        raise HTTPException(422, str(e))


@router.post("/{item_id}/answer")
def answer_wait(item_id: str, body: WaitAnswerIn, background: BackgroundTasks,
                db: Session = Depends(get_db), user: User = Depends(get_current_user)):
    """Answer a decision wait: stores the answer, marks it done, releases what waited on it."""
    return _blocker_action(db, user, item_id, lambda i: waits_svc.answer_wait(
        db, i, choice=body.option, text=body.text, actor=user, defer=background.add_task,
        accept_ruling=body.accept_ruling, shown_version=body.question_version,
        says_same=body.says_same))


@router.post("/{item_id}/unblock")
def unblock(item_id: str, db: Session = Depends(get_db), user: User = Depends(get_current_user)):
    return _blocker_action(db, user, item_id, lambda i: waits_svc.unblock(db, i, actor=user))


@router.post("/{item_id}/release-claim")
def release_claim(item_id: str, db: Session = Depends(get_db),
                  user: User = Depends(get_current_user)):
    return _blocker_action(db, user, item_id, lambda i: waits_svc.release_claim(db, i, actor=user))


@router.post("/{item_id}/escalate")
def escalate(item_id: str, db: Session = Depends(get_db), user: User = Depends(get_current_user)):
    return _blocker_action(db, user, item_id, lambda i: waits_svc.escalate(db, i, actor=user))


@router.post("/{item_id}/snooze")
def snooze(item_id: str, body: SnoozeIn, db: Session = Depends(get_db),
           user: User = Depends(get_current_user)):
    return _blocker_action(db, user, item_id, lambda i: waits_svc.snooze(
        db, i, until=body.until, actor=user))


@router.post("/{item_id}/undo")
def undo_blocker_action(item_id: str, db: Session = Depends(get_db),
                        user: User = Depends(get_current_user)):
    """Undo the newest blocker action on the item; refused once anything else changed it."""
    return _blocker_action(db, user, item_id, lambda i: waits_svc.undo(db, i, actor=user))
