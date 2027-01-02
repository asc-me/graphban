"""Record a published release, and read which merged tasks are in it (GRPH-3489, P166)."""
from __future__ import annotations

from fastapi import APIRouter, Depends, HTTPException
from fastapi.responses import JSONResponse
from sqlalchemy.orm import Session

from app import errors
from app.db import get_db
from app.models import User
from app.schemas import ReleaseDraftCard, ReleaseDraftStart, ReleaseRecord
from app.security import authz
from app.security.deps import get_user_or_agent_key
from app.services import release_story_approval as approval_svc
from app.services import release_story_runs as runs_svc
from app.services import releases as releases_svc

router = APIRouter(prefix="/projects/{project_id}", tags=["releases"])


def _check(principal, project_id: str, db: Session, *, write: bool) -> str:
    """A person's project access, or a key's own reach. Hidden projects read as 404."""
    if isinstance(principal, User):
        (authz.require_writable if write else authz.require_readable)(
            db, principal.id, project_id, "project")
        return principal.id
    ids = authz.key_writable_ids(db, principal) if write else authz.key_readable_ids(db, principal)
    if project_id not in ids:
        if write and project_id in authz.key_readable_ids(db, principal):
            raise HTTPException(403, "write access on the project is required to record a release")
        raise HTTPException(404, "project not found")
    return principal.id


@router.post("/releases")
def record(project_id: str, body: ReleaseRecord, db: Session = Depends(get_db),
           principal=Depends(get_user_or_agent_key)):
    who = _check(principal, project_id, db, write=True)
    try:
        row, created = releases_svc.record_release(
            db, project_id, version=body.version, tag=body.tag, commit=body.commit,
            published_at=body.published_at, commits=body.commits, recorded_by=who)
    except releases_svc.ReleaseInvalid as e:
        raise HTTPException(422, str(e))
    db.commit()
    return JSONResponse(status_code=201 if created else 200,
                        content={**releases_svc.release_dict(row), "created": created})


@router.get("/releases")
def list_(project_id: str, db: Session = Depends(get_db),
          principal=Depends(get_user_or_agent_key)):
    _check(principal, project_id, db, write=False)
    return {"releases": [releases_svc.release_dict(r)
                         for r in releases_svc.list_releases(db, project_id)]}


@router.get("/release-tasks")
def tasks(project_id: str, db: Session = Depends(get_db),
          principal=Depends(get_user_or_agent_key)):
    """Every merged task with its state (`released`, `unreleased`, `unknown`) and the release
    it first went out in."""
    _check(principal, project_id, db, write=False)
    return {"tasks": releases_svc.task_releases(db, project_id)}


@router.get("/releases/{version}")
def one(project_id: str, version: str, db: Session = Depends(get_db),
        principal=Depends(get_user_or_agent_key)):
    _check(principal, project_id, db, write=False)
    try:
        row = releases_svc.get_release(db, project_id, version)
    except errors.NotFound as e:
        raise HTTPException(404, str(e))
    return releases_svc.release_tasks(db, row)


def _draft_check(principal, project_id: str, db: Session) -> str:
    """Starting, stopping and reading a draft: the project's owner or an admin, or the release
    script's key for the project (a key that can write it). Anyone else is refused."""
    if isinstance(principal, User):
        authz.require_writable(db, principal.id, project_id, "project")
        if authz.project_role(db, principal.id, project_id) not in ("owner", "admin"):
            raise errors.Refused(403, "drafting a release story needs an owner or admin",
                           rule_id="release_story.needs_owner_or_admin")
        return principal.id
    return _check(principal, project_id, db, write=True)


@router.post("/releases/{version}/draft")
def draft_start(project_id: str, version: str, body: ReleaseDraftStart,
                db: Session = Depends(get_db), principal=Depends(get_user_or_agent_key)):
    """Start drafting the story (returns at once), or return the draft already running."""
    who = _draft_check(principal, project_id, db)
    try:
        row, started = runs_svc.start(
            db, project_id, version, body.commits, started_by=who, ticket=body.ticket,
            replace_edited=body.replace_edited)
    except runs_svc.NeedsConfirm as e:
        raise errors.Refused(409, str(e), rule_id="release_story.replace_needs_yes")
    except runs_svc.DraftInvalid as e:
        raise HTTPException(422, str(e))
    return JSONResponse(status_code=202 if started else 200,
                        content={**runs_svc.draft_dict(row), "started": started})


@router.get("/releases/{version}/draft")
def draft_read(project_id: str, version: str, db: Session = Depends(get_db),
               principal=Depends(get_user_or_agent_key)):
    _draft_check(principal, project_id, db)
    try:
        return runs_svc.draft_dict(runs_svc.get_draft(db, project_id, version))
    except errors.NotFound as e:
        raise HTTPException(404, str(e))


@router.post("/releases/{version}/draft/stop")
def draft_stop(project_id: str, version: str, db: Session = Depends(get_db),
               principal=Depends(get_user_or_agent_key)):
    _draft_check(principal, project_id, db)
    try:
        return runs_svc.draft_dict(runs_svc.stop(db, project_id, version))
    except errors.NotFound as e:
        raise HTTPException(404, str(e))


@router.put("/releases/{version}/draft/card")
def draft_card(project_id: str, version: str, body: ReleaseDraftCard,
               db: Session = Depends(get_db), principal=Depends(get_user_or_agent_key)):
    _draft_check(principal, project_id, db)
    try:
        return runs_svc.draft_dict(approval_svc.edit_card(db, project_id, version, body.card))
    except errors.NotFound as e:
        raise HTTPException(404, str(e))
    except runs_svc.DraftInvalid as e:
        raise HTTPException(422, str(e))


def _person_check(principal, project_id: str, db: Session) -> tuple[str, str | None]:
    """Approving, confirming and removing a flag: a signed-in owner or admin. An access key
    never can, whatever it may write."""
    if not isinstance(principal, User):
        raise errors.Refused(403, "only a signed-in owner or admin can do this; an access key "
                             "cannot", rule_id="release_story.needs_owner_or_admin")
    authz.require_writable(db, principal.id, project_id, "project")
    role = authz.project_role(db, principal.id, project_id)
    if role not in ("owner", "admin"):
        raise errors.Refused(403, "this needs an owner or admin",
                             rule_id="release_story.needs_owner_or_admin")
    return principal.id, role


def _person_act(fn):
    try:
        return runs_svc.draft_dict(fn())
    except errors.NotFound as e:
        raise HTTPException(404, str(e))
    except runs_svc.DraftInvalid as e:
        raise HTTPException(422, str(e))


@router.get("/releases/{version}/draft/package")
def draft_package(project_id: str, version: str, db: Session = Depends(get_db),
                  principal=Depends(get_user_or_agent_key)):
    """The approved page for the release script's second step, or why it packages none.

    Always 200: a missing, failed, running or unapproved draft is a reason, not a refusal,
    because a release is never blocked by this page. An access key that can write the
    project may read it; approving stays a person's act."""
    _draft_check(principal, project_id, db)
    return approval_svc.package_offer(db, project_id, version)


@router.post("/releases/{version}/draft/out")
def draft_out(project_id: str, version: str, db: Session = Depends(get_db),
              principal=Depends(get_user_or_agent_key)):
    """The release has gone out: later edits leave the approved page as it was."""
    _draft_check(principal, project_id, db)
    try:
        return runs_svc.draft_dict(approval_svc.mark_out(db, project_id, version))
    except errors.NotFound as e:
        raise HTTPException(404, str(e))


@router.post("/releases/{version}/draft/approve")
def draft_approve(project_id: str, version: str, db: Session = Depends(get_db),
                  principal=Depends(get_user_or_agent_key)):
    who, _ = _person_check(principal, project_id, db)
    return _person_act(lambda: approval_svc.approve(db, project_id, version, by=who))


@router.post("/releases/{version}/draft/cards/{ticket}/confirm-security")
def draft_confirm_security(project_id: str, version: str, ticket: str,
                           db: Session = Depends(get_db),
                           principal=Depends(get_user_or_agent_key)):
    _person_check(principal, project_id, db)
    return _person_act(lambda: approval_svc.confirm_security(db, project_id, version, ticket))


@router.post("/releases/{version}/draft/cards/{ticket}/remove-security")
def draft_remove_security(project_id: str, version: str, ticket: str,
                          db: Session = Depends(get_db),
                          principal=Depends(get_user_or_agent_key)):
    who, role = _person_check(principal, project_id, db)
    return _person_act(lambda: approval_svc.remove_security_flag(
        db, project_id, version, ticket, by=who, role=role))
