import json

from fastapi import APIRouter, Depends, HTTPException
from fastapi.responses import StreamingResponse
from sqlalchemy.orm import Session

from app.db import get_db
from app import errors
from app.errors import Refused
from app.models import ApiKey, User
from app.providers import iter_reply, llm_meter
from app.schemas import (
    GrillApplyIn,
    GrillDeferIn,
    GrillPrototypeIn,
    PrototypeVerdictIn,
    RebaselineIn,
    GrillApplyOut,
    GrillIn,
    PrdAiIn,
    PrdAiOut,
    PrdCreate,
    PrdLinkIn,
    PrdRequestLinkIn,
    CloseIn,
    FinalCheckIn,
    SpecLiveIn,
    PromoteIn,
    PrdDetailOut,
    PrdOut,
    PrdSummary,
    PrdUpdate,
    PrdVersionIn,
    PrdVersionOut,
    WatcherOptInIn,
)
from app.security import authz
from app.security.deps import get_current_user, get_user_or_agent_key
from app.services import events as events_svc
from app.services import items as items_svc
from app.services import platform as platform_svc
from app.services import decompose as decompose_svc
from app.services import prds as prd_svc
from app.services import spec_pull as spec_pull_svc
from app.services import spec_reviews as spec_reviews_svc
from app.services import prototypes as proto_svc

router = APIRouter(prefix="/prds", tags=["prds"])


def _sse(event: str, data: str) -> str:
    return f"event: {event}\ndata: {data}\n\n"


def _visible_prd(db: Session, user: User, prd_id: str):
    """The PRD this user can see under `prd_id`.

    Readable projects include writers. A stored id two of those projects share
    stays unresolved (GRPH-2718, GRPH-2674); a display key outside them is still
    returned so `require_readable` can 403 instead of pretending it is absent.
    """
    return prd_svc.get_prd(db, prd_id, project_ids=authz.readable_project_ids(db, user.id))


def _require_writable_prd(db: Session, user: User, prd_id: str) -> None:
    """Load-and-guard for PRD mutations: 404 unknown, 404/403 per membership."""
    prd = _visible_prd(db, user, prd_id)
    if prd is None:
        raise HTTPException(404, "prd not found")
    authz.require_writable(db, user.id, prd.project_id, "prd")


def _require_readable_prd(db: Session, user: User, prd_id: str):
    """Load-and-read-guard for PRD reads (tenant isolation, AL-70)."""
    prd = _visible_prd(db, user, prd_id)
    if prd is None:
        raise HTTPException(404, "prd not found")
    authz.require_readable(db, user.id, prd.project_id, "prd")
    return prd


@router.get("", response_model=list[PrdSummary])
def list_prds(project_id: str | None = None, db: Session = Depends(get_db), user: User = Depends(get_current_user)):
    authz.require_readable(db, user.id, project_id)
    prds = prd_svc.list_prds(db, project_id=project_id)
    roll = prd_svc.request_rollups(db, [p.id for p in prds])
    return [PrdSummary.model_validate(p).model_copy(update=roll[p.id]) for p in prds]


def _request_link(db: Session, user: User, prd_id: str, request_id: str, add: bool):
    _require_writable_prd(db, user, prd_id)
    prd = _visible_prd(db, user, prd_id)
    try:
        prd_svc.link_request(db, prd, request_id, add)
    except prd_svc.PrdClosed as e:
        raise HTTPException(409, str(e))
    except prd_svc.RequestNotInProject as e:
        raise HTTPException(404, str(e))
    return {"linked": add, **prd_svc.request_rollups(db, [prd.id])[prd.id]}


@router.post("/{prd_id}/requests")
def link_prd_request(prd_id: str, body: PrdRequestLinkIn, db: Session = Depends(get_db),
                     user: User = Depends(get_current_user)):
    return _request_link(db, user, prd_id, body.request_id, True)


@router.delete("/{prd_id}/requests/{request_id}")
def unlink_prd_request(prd_id: str, request_id: str, db: Session = Depends(get_db),
                       user: User = Depends(get_current_user)):
    return _request_link(db, user, prd_id, request_id, False)


@router.get("/{prd_id}/requests")
def list_prd_requests(prd_id: str, db: Session = Depends(get_db), user: User = Depends(get_current_user)):
    prd = _require_readable_prd(db, user, prd_id)
    return [{"id": r.key, "title": r.title, "type": r.type, "votes": r.votes, "status": r.status,
             "by": r.by, "created_at": r.created_at.isoformat() if r.created_at else None,
             "linked_to": r.linked_to_key}
            for r in prd_svc.linked_requests(db, prd)]


@router.get("/{prd_id}/request-suggestions")
def prd_request_suggestions(prd_id: str, db: Session = Depends(get_db),
                            user: User = Depends(get_current_user)):
    prd = _require_readable_prd(db, user, prd_id)
    return prd_svc.request_suggestions(db, prd)


@router.post("", response_model=PrdOut, status_code=201)
def create_prd(body: PrdCreate, db: Session = Depends(get_db), user: User = Depends(get_current_user)):
    authz.require_writable(db, user.id, body.project_id)
    return prd_svc.create_prd(
        db, title=body.title, template=body.template, project_id=body.project_id, body=body.body,
        created_by=user.id,
    )


@router.get("/{prd_id}/coverage")
def prd_coverage(prd_id: str, db: Session = Depends(get_db), user: User = Depends(get_current_user)):
    prd = _require_readable_prd(db, user, prd_id)
    return prd_svc.coverage(db, prd)


@router.get("/{prd_id}/evaluate")
def prd_evaluate_get(prd_id: str, db: Session = Depends(get_db),
                     user: User = Depends(get_current_user)):
    """Mechanical pre-approval quality (GRPH-80). Does not call the chat model.

    Completeness of standard sections and `coverage` gaps. Ambiguity/testability
    stay ungraded (`cause=not_asked`) until POST. Ungraded is not a fail."""
    prd = _require_readable_prd(db, user, prd_id)
    return prd_svc.approval_eval(db, prd, judge=False)


@router.post("/{prd_id}/evaluate")
def prd_evaluate_post(prd_id: str, db: Session = Depends(get_db),
                      user: User = Depends(get_current_user)):
    """Mechanical + LLM pre-approval quality (GRPH-80). Advisory; never mutates status.

    A stub or split judge is ungraded, not ready=false. Missing/thin sections
    still fail `mechanical_ready` even if the model says ready."""
    prd = _require_readable_prd(db, user, prd_id)
    return prd_svc.approval_eval(db, prd, judge=True)


@router.get("/{prd_id}/grill")
def prd_grill_state(prd_id: str, db: Session = Depends(get_db), user: User = Depends(get_current_user)):
    """The grill as the SERVER knows it (AL-296) — no client transcript involved.

    This is the endpoint that proves the item: before it, "has this PRD been grilled?"
    was only answerable by whoever happened to be holding the conversation."""
    prd = _require_readable_prd(db, user, prd_id)
    return prd_svc.grill_state(db, prd.id, project_id=prd.project_id)


@router.post("/{prd_id}/grill/defer")
def prd_grill_defer(prd_id: str, body: GrillDeferIn, db: Session = Depends(get_db),
                    user: User = Depends(get_current_user)):
    """Deliberately leave a dimension open (AL-298).

    Deferring is the author's decision, not the model's inference, so it gets an explicit
    route — and on a stub instance, which cannot detect a deferral in prose, it is the
    ONLY way to record one. `classify_grill` never downgrades it afterwards."""
    prd = _visible_prd(db, user, prd_id)
    if prd is None:
        raise HTTPException(404, "prd not found")
    authz.require_writable(db, user.id, prd.project_id, "prd")
    try:
        prd_svc.set_dimension(db, prd.id, body.dimension, "deferred", note=body.reason,
                              graded_by="author", project_id=prd.project_id)
    except ValueError as e:
        raise HTTPException(422, str(e))
    prd_svc.sync_status(db, prd)  # a deferral can be what completes the grill
    events_svc.record_user(db, user, action="grill_defer", target_type="prd",
                           target_id=prd.id, project_id=prd.project_id,
                           meta={"dimension": body.dimension, "reason": body.reason})
    return prd_svc.grill_state(db, prd.id, project_id=prd.project_id)


def _load_writable_prd_and_item(db, user, prd_id: str, item_id: str):
    """Both halves of a handoff, guarded once. A foreign item 404s rather than 403s —
    the same existence-hiding the item routes use (AL-76)."""
    prd = _visible_prd(db, user, prd_id)
    if prd is None:
        raise HTTPException(404, "prd not found")
    authz.require_writable(db, user.id, prd.project_id, "prd")
    item = items_svc.get_item(db, item_id)
    if item is None or item.project_id != prd.project_id:
        raise HTTPException(404, "item not found in this prd's project")
    return prd, item


@router.post("/{prd_id}/grill/prototype")
def prd_grill_prototype(prd_id: str, body: GrillPrototypeIn, db: Session = Depends(get_db),
                        user: User = Depends(get_current_user)):
    """Emit the paste-ready prompt-pack for one high-fidelity question (GRPH-235).

    The grill's `open_decisions` dimension asks which questions need a prototype; this is
    the hop that hands one over. Generation stays a human paste into the design tool —
    the repo has no browser tooling, and the grilling for this item settled that emitting
    the right prompt plus capturing the result is the automatable unit. The handoff is
    recorded as a grill turn so the transcript, not a bystander's memory, knows it
    happened."""
    prd, item = _load_writable_prd_and_item(db, user, prd_id, body.item_id)
    try:
        out = proto_svc.emit_prompt_pack(db, prd, item, dimension=body.dimension,
                                         note=body.note)
    except ValueError as e:
        raise HTTPException(422, str(e))
    events_svc.record_user(db, user, action="grill_prototype_emit", target_type="prd",
                           target_id=prd.id, project_id=prd.project_id,
                           meta={"item": item.key, "dimension": body.dimension,
                                 "turn_seq": out["turn_seq"]})
    return out


@router.post("/{prd_id}/grill/prototype/verdict")
def prd_grill_prototype_verdict(prd_id: str, body: PrototypeVerdictIn,
                                db: Session = Depends(get_db),
                                user: User = Depends(get_current_user)):
    """Carry the prototype's result back into the grill — the hop that makes this a loop.

    Upload the screenshot to `/api/public/attachments` first, then post its id with the
    verdict. The verdict (a human's reading, not the pixels — providers are text-only)
    becomes a user grill turn citing the artifact URL, and a `screenshot` receipt lands on
    the item. The NEXT grill round grades it; this call does not, which keeps grading
    where grading lives. And `high → low` fidelity is only ever PROPOSED here — the author
    confirms the flip on the item, because a wrong auto-flip silently deletes the
    "needs a prototype" signal AL-68 exists to provide."""
    prd, item = _load_writable_prd_and_item(db, user, prd_id, body.item_id)
    try:
        out = proto_svc.record_verdict(db, prd, item, attachment_id=body.attachment_id,
                                       verdict=body.verdict, dimension=body.dimension)
    except ValueError as e:
        raise HTTPException(422, str(e))
    events_svc.record_user(db, user, action="grill_prototype_verdict", target_type="prd",
                           target_id=prd.id, project_id=prd.project_id,
                           meta={"item": item.key, "dimension": body.dimension,
                                 "turn_seq": out["turn_seq"]})
    return out


@router.post("/{prd_id}/rebaseline", response_model=PrdOut)
def request_rebaseline(prd_id: str, body: RebaselineIn, db: Session = Depends(get_db),
                       user: User = Depends(get_current_user)):
    """Ask for new frozen intent (AL-241). Re-opens the grill; does NOT approve anything.

    The existing baseline stays governing until a new one is earned, so work in flight is
    still measured against something real while the spec is being re-interrogated."""
    prd = _visible_prd(db, user, prd_id)
    if prd is None:
        raise HTTPException(404, "prd not found")
    authz.require_writable(db, user.id, prd.project_id, "prd")
    try:
        return prd_svc.request_rebaseline(db, prd, reason_type=body.reason_type,
                                          reason=body.reason, requested_by=f"user:{user.id}")
    except ValueError as e:
        raise HTTPException(422, str(e))


@router.get("/{prd_id}/watcher-opt-in")
def get_watcher_opt_in(prd_id: str, db: Session = Depends(get_db),
                       user: User = Depends(get_current_user)):
    """The PRD's watcher opt-in and merge choice, and whether THIS person may switch them
    (GRPH-2307). Anyone who can read the PRD reads it; `reason` says why `can_set` is false."""
    prd = _require_readable_prd(db, user, prd_id)
    refusal = prd_svc.watcher_opt_in_refusal(db, prd, user.id)
    return {"prd": prd.key, "opt_in": bool(prd.watcher_opt_in), "merge": bool(prd.watcher_merge),
            "source": prd.watcher_opt_in_source, "can_set": refusal is None, "reason": refusal}


@router.put("/{prd_id}/watcher-opt-in", response_model=PrdOut)
def set_watcher_opt_in(prd_id: str, body: WatcherOptInIn, db: Session = Depends(get_db),
                       user: User = Depends(get_current_user)):
    """Opt a PRD in (or out) of standing watchers (GRPH-P115 D2).

    `get_current_user` resolves a person's session only, so an agent credential cannot
    reach this. The PRD's owner or a project admin may set it; anyone else gets 403."""
    prd = _require_readable_prd(db, user, prd_id)
    try:
        return prd_svc.set_watcher_opt_in(db, prd, user_id=user.id, opt_in=body.opt_in,
                                         merge=body.merge)
    except prd_svc.WatcherOptInRefused as e:
        raise Refused(403, str(e), rule_id="prd.watcher_opt_in_owner_or_admin")


@router.get("/{prd_id}/intent-diff")
def prd_intent_diff(prd_id: str, db: Session = Depends(get_db), user: User = Depends(get_current_user)):
    """What a rebaseline would change, section by section (GRPH-317).

    PRD-12: without this the approver "ratifies a decision already made in chat without
    seeing its effect on the spec." Approval is the grill, so this belongs beside it."""
    prd = _require_readable_prd(db, user, prd_id)
    return prd_svc.intent_diff(db, prd)


@router.get("/{prd_id}/completeness")
def prd_completeness(prd_id: str, db: Session = Depends(get_db), user: User = Depends(get_current_user)):
    """What the governing baseline demands that has nothing delivered (GRPH-251).

    Distinct from `/coverage`, which asks whether the LIVING body is decomposed. This asks
    whether the AGREED spec was delivered, and only it can answer completeness — classifying
    work that exists can never surface work that was never done."""
    prd = _require_readable_prd(db, user, prd_id)
    return prd_svc.completeness(db, prd)


@router.get("/{prd_id}/scope-drift")
def prd_scope_drift(prd_id: str, db: Session = Depends(get_db), user: User = Depends(get_current_user)):
    """Mechanical scope drift — no LLM, no opinion (GRPH-243).

    The half of drift that is countable, so it works on a stub instance with no chat
    provider. `total` is preserved across a rebaseline rather than reset."""
    prd = _require_readable_prd(db, user, prd_id)
    return prd_svc.scope_drift(db, prd)


@router.post("/{prd_id}/close")
def prd_close(prd_id: str, payload: CloseIn, db: Session = Depends(get_db),
              user: User = Depends(get_current_user)):
    """Close a PRD — the terminal state (GRPH-244).

    409 when intent is left undispositioned: the request is well-formed and permitted, the
    PRD simply is not accountable for yet. Close gates on disposition, never on delivery."""
    _require_writable_prd(db, user, prd_id)
    prd = _visible_prd(db, user, prd_id)
    if prd is None:
        raise HTTPException(404, "prd not found")
    try:
        return prd_svc.close_prd(db, prd, dispositions=payload.dispositions,
                                 closed_by=f"user:{user.id}", created_by=user.id, verdict=payload.verdict,
                                 judge_reachable=payload.judge_reachable,
                                 spec_live=payload.spec_live or None,
                                 rule_decisions=payload.rule_decisions or None)
    except (prd_svc.CloseRefused, prd_svc.PrdClosed) as e:
        raise HTTPException(409, str(e))
    except ValueError as e:
        raise HTTPException(422, str(e))


@router.post("/{prd_id}/spec-live")
def prd_spec_live(prd_id: str, payload: SpecLiveIn, db: Session = Depends(get_db),
                  user: User = Depends(get_current_user)):
    """A person answers whether each spec version a closed PRD produced is live (GRPH-3268).
    A person's session only: an agent credential does not resolve here."""
    _require_writable_prd(db, user, prd_id)
    prd = _visible_prd(db, user, prd_id)
    if prd is None:
        raise HTTPException(404, "prd not found")
    from app.services import documents as documents_svc
    try:
        return documents_svc.answer_live(db, prd, payload.answers)
    except errors.Validation as e:
        # Not closed with deferred work is a state conflict, not a malformed answer.
        raise HTTPException(409 if "no deferred work" in str(e) else 422, str(e))


@router.get("/{prd_id}/close-report")
def prd_close_report(prd_id: str, db: Session = Depends(get_db),
                     user: User = Depends(get_current_user)):
    """Delivered work against ORIGINAL intent (GRPH-245).

    Distinct from every other surface, which read the GOVERNING baseline. Reading the
    governing one here would make the report agree with itself by construction — that is
    where the spec ended up. No verdict, no score: the counts describe what happened and
    the judgement belongs to the reader."""
    prd = _require_readable_prd(db, user, prd_id)
    return prd_svc.close_report(db, prd)


@router.get("/{prd_id}/close-readiness")
def prd_close_readiness(prd_id: str, db: Session = Depends(get_db),
                        user: User = Depends(get_current_user)):
    """Whether this PRD can close, in which mode, and what is outstanding (GRPH-311/244)."""
    prd = _require_readable_prd(db, user, prd_id)
    out = prd_svc.close_readiness(db, prd)
    out["undispositioned"] = prd_svc.dropped_intent(db, prd) if out["can_close"] else []
    out.update(_final_check_out(db, prd))
    return out


def _final_check_out(db: Session, prd) -> dict:
    """The final-check fields close readiness carries (GRPH-3475): the stored checks, the
    specs with no check of the approved version, and the rules a person must decide."""
    from app.services import spec_checks as checks_svc

    state = checks_svc.final_check_state(db, prd)
    return {"final_check": state["checks"], "final_check_missing": state["missing"],
            "final_check_stale": state["stale"], "unresolved_rules": state["unresolved_rules"]}


#: A key that can read the project but not write it is refused the final check by this rule.
FINAL_CHECK_WRITE_RULE = "spec_review.final_check_needs_write"


@router.get("/{prd_id}/final-check")
def prd_final_check(prd_id: str, db: Session = Depends(get_db),
                    user: User = Depends(get_current_user)):
    """The stored final check of this PRD against each reviewed spec it changes (GRPH-3475).
    `missing` names a spec with no check of the version this PRD approved; `stale` names
    the ones whose only check read another version."""
    prd = _require_readable_prd(db, user, prd_id)
    from app.services import spec_checks as checks_svc

    state = checks_svc.final_check_state(db, prd)
    return {"checks": state["checks"], "missing": state["missing"], "stale": state["stale"]}


@router.post("/{prd_id}/final-check")
def prd_record_final_check(prd_id: str, payload: FinalCheckIn, db: Session = Depends(get_db),
                           who: User | ApiKey = Depends(get_user_or_agent_key)):
    """Run and store the final check (GRPH-3475). Rules come from the approved spec;
    hashes from the code graph at `commit`; prior verdicts from the store. Needs write
    access: a person, or the reviewer's key. A key limited to one spec review records
    its own spec only."""
    slug = payload.slug
    if isinstance(who, ApiKey):
        # The key's own reach decides, before anything is read or stored (GRPH-3415): a PRD
        # outside the projects it reads is absent, one it can only read needs write, and a
        # key limited to one PRD records that PRD's check only.
        readable = authz.key_readable_ids(db, who)
        prd = prd_svc.get_prd(db, prd_id, project_ids=readable)
        if prd is None or prd.project_id not in readable:
            raise HTTPException(404, f"no such prd: {prd_id}")
        if prd.project_id not in authz.key_writable_ids(db, who):
            raise Refused(403, "write access on the project is required to record a final check",
                          rule_id=FINAL_CHECK_WRITE_RULE)
        if who.prd_id and who.prd_id != prd.id:
            raise Refused(403, f"api key {who.name!r} is limited to PRD {who.prd_id} and "
                          f"cannot record the final check of {prd.key}",
                          rule_id=authz.PRD_KEY_RULE)
        recorded_by = f"agent:{who.name or who.id}"
        if who.spec_review_seat_id:
            if slug and spec_reviews_svc.named_spec(db, prd.project_id, slug) != who.spec_review_slug:
                raise Refused(403, f"api key {who.name!r} is limited to one spec review; it "
                              f"records the final check of {who.spec_review_slug} only",
                              rule_id=authz.SPEC_REVIEW_KEY_RULE)
            slug = who.spec_review_slug
    else:
        _require_writable_prd(db, who, prd_id)
        prd = _visible_prd(db, who, prd_id)
        if prd is None:
            raise HTTPException(404, "prd not found")
        recorded_by = f"user:{who.id}"
    from app.services import spec_checks as checks_svc

    try:
        return checks_svc.run_final_check(
            db, prd=prd, commit=payload.commit, verdicts=payload.verdicts,
            tests_passed=payload.tests_passed, recorded_by=recorded_by, slug=slug)
    except errors.NotFound as e:
        raise HTTPException(404, str(e)) from e
    except errors.Validation as e:
        raise HTTPException(422, str(e)) from e


@router.get("/{prd_id}/audit-brief")
def prd_audit_brief(prd_id: str, db: Session = Depends(get_db),
                    user: User = Depends(get_current_user)):
    """Everything a repo-holding agent needs to audit this PRD, in one read (GRPH-252).

    Carries the authority split in the payload: drift arrives as the platform's stated
    finding, completeness arrives as the auditor's open question."""
    prd = _require_readable_prd(db, user, prd_id)
    return prd_svc.audit_brief(db, prd)


@router.get("/{prd_id}/audit-coverage")
def prd_audit_coverage(prd_id: str, db: Session = Depends(get_db),
                       user: User = Depends(get_current_user)):
    """Which intent elements actually carry a verdict (GRPH-252)."""
    prd = _require_readable_prd(db, user, prd_id)
    return prd_svc.audit_coverage(db, prd)


@router.get("/{prd_id}/classifications")
def prd_classifications(prd_id: str, db: Session = Depends(get_db),
                        user: User = Depends(get_current_user)):
    """The platform judge's read on each completed item (GRPH-249).

    serves / enables / unrelated / undecidable, stamped with the baseline judged against.
    Stale rows recompute on read — that is the lazy half of the staleness design, so a
    reader is never shown numbers that are quietly out of date."""
    prd = _require_readable_prd(db, user, prd_id)
    return prd_svc.classifications(db, prd)


@router.get("/{prd_id}/evidence")
def prd_evidence(prd_id: str, db: Session = Depends(get_db), user: User = Depends(get_current_user)):
    """What the delivered work offers as proof, bound to the intent it supports (GRPH-250).

    Two independent signals: receipts split by whether anyone but their author could check
    them, and structural corroboration of `touchpoints` against the code graph. No score —
    a weighted number would be an opinion wearing a measurement's clothes."""
    prd = _require_readable_prd(db, user, prd_id)
    return prd_svc.evidence_rollup(db, prd)


@router.get("/{prd_id}/verdicts")
def prd_verdicts(prd_id: str, db: Session = Depends(get_db), user: User = Depends(get_current_user)):
    """Sign-off verdicts recorded against this PRD (GRPH-253). Claims with provenance,
    never truth — `self_signed` and the citations are what make them arguable."""
    prd = _require_readable_prd(db, user, prd_id)
    return [
        {"id": v.id, "outcome": v.outcome, "reasoning": v.reasoning,
         "citations": v.citations or [], "signed_by": v.signed_by,
         "baseline_version": v.baseline_version, "self_signed": v.self_signed,
         "separation": v.separation,
         "self_signed_items": v.self_signed_items or []}
        for v in prd_svc.verdicts(db, prd)
    ]


@router.get("/{prd_id}/lineage")
def prd_lineage(prd_id: str, db: Session = Depends(get_db), user: User = Depends(get_current_user)):
    """Where this PRD's dropped intent came from and went (GRPH-246)."""
    prd = _require_readable_prd(db, user, prd_id)
    return prd_svc.lineage(db, prd)


@router.post("/{prd_id}/promote")
def prd_promote(prd_id: str, payload: PromoteIn, db: Session = Depends(get_db),
                user: User = Depends(get_current_user)):
    """Promote dropped intent into a backlog item or a successor PRD (GRPH-246).

    422 rather than a silent no-op when the named sections have delivered work: writing a
    lineage record that says something was dropped when it shipped would corrupt the one
    artifact this feature exists to make trustworthy."""
    _require_writable_prd(db, user, prd_id)
    prd = _visible_prd(db, user, prd_id)
    if prd is None:
        raise HTTPException(404, "no such PRD")
    try:
        if payload.target == "prd":
            out = prd_svc.promote_to_prd(db, prd, payload.sections, title=payload.title,
                                         created_by=user.id)
            return {"target": "prd", "id": out.key, "promoted_sections": out.promoted_sections}
        if len(payload.sections) != 1:
            raise ValueError("promoting to an item takes exactly one section")
        item = prd_svc.promote_to_item(db, prd, payload.sections[0], title=payload.title)
        return {"target": "item", "id": item.key, "promoted_sections": [item.prd_section]}
    except ValueError as e:
        raise HTTPException(422, str(e))


@router.get("/{prd_id}/drift")
def prd_drift(prd_id: str, db: Session = Depends(get_db), user: User = Depends(get_current_user)):
    """Structural divergence from the governing baseline (AL-240).

    The mechanical half of drift — no chat provider required. `governed: false` when the
    PRD has never been approved, because "no drift" and "nothing to drift from" are
    different facts and reporting the second as the first is the misleading green this
    feature exists to stop."""
    prd = _require_readable_prd(db, user, prd_id)
    return prd_svc.baseline_drift(db, prd)


@router.get("/{prd_id}/baselines", response_model=list[PrdVersionOut])
def prd_baseline_chain(prd_id: str, db: Session = Depends(get_db),
                       user: User = Depends(get_current_user)):
    """The whole chain, oldest first — reading it is how you tell a spec that was
    corrected once from one that kept moving."""
    prd = _require_readable_prd(db, user, prd_id)
    return prd_svc.baseline_chain(db, prd.id, project_id=prd.project_id)


@router.post("/{prd_id}/decompose")
def decompose_prd(prd_id: str, create: bool = False, include_prose: bool = False, db: Session = Depends(get_db), user: User = Depends(get_current_user)):
    try:
        spec_pull_svc.refuse_if_remote(db, prd_id)
    except spec_pull_svc.RemoteSpecRefused as e:
        raise Refused(409, str(e), rule_id=spec_pull_svc.REMOTE_SPEC_RULE)
    prd = _visible_prd(db, user, prd_id)
    if prd is None:
        raise HTTPException(404, "prd not found")
    if create:  # proposing tasks is a read; creating them is a write
        authz.require_writable(db, user.id, prd.project_id, "prd")
    try:
        # GRPH-2377. Answered inside the proxy's timeout, or `pending` with a job to resume.
        return decompose_svc.run(db, prd, create=create, include_prose=include_prose)
    except prd_svc.DecomposeRequiresApproval as e:
        # 409, like ApprovalNotEarned: the request is well-formed; the PRD is not there yet.
        # 422 would read as a malformed payload.
        raise Refused(409, str(e), rule_id="gate.decompose_requires_approval")


@router.get("/{prd_id}/decompose/jobs/{job_id}")
def decompose_job(prd_id: str, job_id: str, db: Session = Depends(get_db),
                  user: User = Depends(get_current_user)):
    """A decompose that answered `pending` (GRPH-2377): its result once done, else a reply
    whose `status` is `running`, `failed` or `lost`. Read from the job's row, so any worker
    answers it. Never waits, so polling it cannot itself time out."""
    prd = _require_readable_prd(db, user, prd_id)
    job = decompose_svc.get_job(job_id)
    if job is None or job.prd_id != prd.id:
        raise HTTPException(404, "decompose job not found (unknown, or its result expired)")
    return decompose_svc.read_job(job, prd.key)


@router.get("/{prd_id}/renumbers")
def prd_renumbers(prd_id: str, db: Session = Depends(get_db),
                  user: User = Depends(get_current_user)):
    """Undismissed renames of this PRD (GRPH-2537). The id in the path is the one it holds now."""
    from app.services import spec_ids

    prd = _require_readable_prd(db, user, prd_id)
    return spec_ids.open_notices(db, project_id=prd.project_id, prd_id=prd.id)


@router.post("/{prd_id}/renumbers/{notice_id}/dismiss")
def dismiss_prd_renumber(prd_id: str, notice_id: int, db: Session = Depends(get_db),
                         user: User = Depends(get_current_user)):
    """A person dismisses one rename notice. It leaves the PRD page and the sync status."""
    from app.services import spec_ids

    prd = _require_writable_prd(db, user, prd_id)
    # _require_writable_prd returns None; reload the row it already checked.
    row_prd = _visible_prd(db, user, prd_id)
    if spec_ids.dismiss(db, row_prd.project_id, notice_id) is None:
        raise HTTPException(404, "renumber notice not found")
    return {"dismissed": True}


@router.get("/{prd_id}", response_model=PrdDetailOut)
def get_prd(prd_id: str, db: Session = Depends(get_db), user: User = Depends(get_current_user)):
    prd = _require_readable_prd(db, user, prd_id)
    # GRPH-3008: what cites this PRD; null with `not_built` while the table is not built.
    return _detail(db, prd)


def _detail(db: Session, prd) -> PrdDetailOut:
    """The PRD with `cited_by`, and `broken_citations` when a save in this request set it."""
    from app.services import citations as citations_svc

    for name, value in citations_svc.cited_by_prd(db, prd).items():
        setattr(prd, name, value)  # plain attributes, read by from_attributes
    return PrdDetailOut.model_validate(prd)


@router.patch("/{prd_id}", response_model=PrdDetailOut)
def update_prd(prd_id: str, body: PrdUpdate, db: Session = Depends(get_db), user: User = Depends(get_current_user)):
    _require_writable_prd(db, user, prd_id)
    try:
        prd = prd_svc.update_prd(db, prd_id, **body.model_dump(exclude_unset=True))
    except prd_svc.PrdClosed as e:
        # 409: the request is well-formed and the caller is permitted — the PRD is simply
        # terminal. A 403 would read as "you may not", when the answer is "nobody may".
        raise HTTPException(409, str(e))
    except prd_svc.RebaselineExpandsScope as e:
        # 409, like ApprovalNotEarned: the request is fine, the state says no.
        raise HTTPException(409, str(e))
    except prd_svc.PrdApproved as e:
        # 409 (GRPH-2010): the approved body is the frozen baseline; the message names
        # the status and points at request_rebaseline.
        raise Refused(409, str(e), rule_id="gate.approved_body_is_baseline")
    except prd_svc.ApprovalNotEarned as e:
        # 409, not 422: the request is well-formed and permitted, the PRD just is not
        # there yet. A validation error would read as "you sent something malformed".
        raise Refused(409, str(e), rule_id="gate.approval_earned_by_grill")
    except ValueError as e:
        raise HTTPException(422, str(e))
    if prd is None:
        raise HTTPException(404, "prd not found")
    # GRPH-3008: a save that removed or renamed a cited heading says so; it is still stored.
    return _detail(db, prd)


@router.get("/{prd_id}/versions", response_model=list[PrdVersionOut])
def list_versions(prd_id: str, db: Session = Depends(get_db), user: User = Depends(get_current_user)):
    prd = _require_readable_prd(db, user, prd_id)
    return prd.versions


@router.get("/{prd_id}/baseline", response_model=PrdVersionOut | None)
def prd_baseline(prd_id: str, db: Session = Depends(get_db), user: User = Depends(get_current_user)):
    """The agreed spec, or null if this PRD has never been approved (AL-239).

    Every PRD-12 judgement cites this — "measured against v1.0" is only meaningful if the
    thing measured against is fetchable and immutable."""
    prd = _require_readable_prd(db, user, prd_id)
    return prd_svc.baseline_of(db, prd.id, project_id=prd.project_id)


@router.post("/{prd_id}/versions", response_model=PrdOut, status_code=201)
def snapshot(prd_id: str, body: PrdVersionIn, db: Session = Depends(get_db), user: User = Depends(get_current_user)):
    _require_writable_prd(db, user, prd_id)
    prd = prd_svc.create_version(db, prd_id, note=body.note)
    if prd is None:
        raise HTTPException(404, "prd not found")
    return prd


@router.post("/{prd_id}/link", response_model=PrdOut)
def link(prd_id: str, body: PrdLinkIn, db: Session = Depends(get_db), user: User = Depends(get_current_user)):
    _require_writable_prd(db, user, prd_id)
    prd = prd_svc.link_item(db, prd_id, body.item_id, add=body.add)
    if prd is None:
        raise HTTPException(404, "prd not found")
    return prd


@router.post("/{prd_id}/ai", response_model=PrdAiOut)
def ai(prd_id: str, body: PrdAiIn, db: Session = Depends(get_db), user: User = Depends(get_current_user)):
    _require_writable_prd(db, user, prd_id)
    try:
        return PrdAiOut(text=prd_svc.ai_command(db, prd_id, body.command))
    except ValueError as e:
        raise HTTPException(422, str(e))


@router.post("/{prd_id}/grill/stream")
def grill_stream(prd_id: str, body: GrillIn, db: Session = Depends(get_db), user: User = Depends(get_current_user)):
    """Interactive grill (AL-67): SSE `delta` events then `done`. The body is not edited
    here (that is grill/apply → save), but the round records the caller's answer and
    grades it, and approval derives from those grades. So it mutates → writable
    (GRPH-3361). A reader sees the conversation through GET /grill."""
    prd = _visible_prd(db, user, prd_id)
    if prd is None:
        raise HTTPException(404, "prd not found")
    authz.require_writable(db, user.id, prd.project_id, "prd")
    # Record the caller's side BEFORE generating (AL-296). The server owns the
    # conversation now, so an answer must survive a stream that dies mid-reply — losing
    # it would silently roll back progress toward approval.
    client_history = [m.model_dump() for m in body.history]
    if body.message:
        client_history = client_history + [{"role": "user", "text": body.message}]
    prd_svc.record_grill_turns(db, prd.id, client_history, via="human", actor=user.id)

    # Prefer what the server holds over what the caller sent: it is the same
    # conversation plus anything a second session contributed. Scoped to the current
    # interrogation (GRPH-322) — after a rebaseline the questions are about the new spec,
    # and this value is fed back into `record_grill_turns`, which appends the suffix past
    # what it is given: hand it the whole of history and every earlier turn re-appends.
    history = prd_svc.grill_history(db, prd.id, since=prd_svc.grill_window(db, prd.id))
    context = prd_svc.grill_context(prd, history, specs=prd_svc.grill_specs(db, prd))
    question = body.message or "Begin — ask your opening clarifying questions about this PRD."

    # Resolve the project's provider eagerly, while the request DB session is open.
    resolved = platform_svc.resolve_chat(db, prd.project_id)
    provider, chat = resolved.provider_id, resolved.chat
    # Attribution goes on the INSTANCE, not a `with llm_context(...)` around the
    # generator body: each chunk of a response generator runs in a fresh copy of the
    # caller's context (iterate_in_threadpool), where a contextvar set/reset pair is
    # illegal. The project is already bound at resolution; everything this stream asks
    # the model for is one user action (GRPH-225). The round's classification is a
    # separate chat and tags its own synchronously, inside the service.
    llm_meter.tag(chat, feature="grill")

    def gen():
        # Accumulate the reply as it streams so the questions the grill ASKED are
        # recorded too — AL-297 has to classify what was put to the author, which it
        # cannot do from the answers alone. Same in-generator write the assistant
        # thread route already relies on.
        parts: list[str] = []
        if provider == "stub":
            # Same outstanding-only list `grill_prd` returns. The one-shot editor
            # command stays on `_stub_command`, which has no transcript.
            for line in prd_svc._stub_grill(db, prd).splitlines(keepends=True):
                parts.append(line)
                yield _sse("delta", json.dumps({"text": line}))
        else:
            for piece in iter_reply(chat, system=prd_svc.GRILL_CHAT_SYSTEM,
                                    context=context, question=question):
                parts.append(piece)
                yield _sse("delta", json.dumps({"text": piece}))
        reply = "".join(parts).strip()
        if reply:
            prd_svc.record_grill_turns(db, prd.id, history + [{"role": "agent", "text": reply}])
        # Grade the round (AL-298). Classification is a separate call from the streamed
        # conversation on purpose: the stream is for the author to read, this is the
        # state approval derives from, and a malformed token should not cost both.
        prd_svc.classify_grill(db, prd)
        yield _sse("done", "{}")

    return StreamingResponse(
        gen(), media_type="text/event-stream",
        headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
    )


@router.post("/{prd_id}/grill/apply", response_model=GrillApplyOut)
def grill_apply(prd_id: str, body: GrillApplyIn, db: Session = Depends(get_db), user: User = Depends(get_current_user)):
    """Fold the grill transcript's decisions into a proposed PRD body AND preserve
    each decision as a candidate memory shard (AL-69). Returns the body + how many
    decisions were captured; the author reviews the shards in Memory Review and
    reviews/saves the body separately. Mutates → writable."""
    prd = _visible_prd(db, user, prd_id)
    if prd is None:
        raise HTTPException(404, "prd not found")
    authz.require_writable(db, user.id, prd.project_id, "prd")
    # Catch anything the stream missed — a client that grilled elsewhere, or a reply
    # that died before its turn was written. Appends only what isn't already stored.
    prd_svc.record_grill_turns(db, prd.id, [m.model_dump() for m in body.history],
                               via="human", actor=user.id)
    history = prd_svc.grill_history(db, prd.id, since=prd_svc.grill_window(db, prd.id))
    proposed = prd_svc.grill_apply(db, prd_id, history)
    shards = prd_svc.capture_grill_decisions(db, prd, history)
    prd_svc.classify_grill(db, prd)
    if shards:
        events_svc.record_user(db, user, action="grill_capture", target_type="prd",
                               target_id=prd.id, project_id=prd.project_id,
                               meta={"decisions": len(shards)})
    return GrillApplyOut(body=proposed, decisions_captured=len(shards))
