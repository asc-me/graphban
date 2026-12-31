"""Record a published release, and read which merged tasks are in it (GRPH-3489, P166)."""
from __future__ import annotations

from fastapi import APIRouter, Depends, HTTPException
from fastapi.responses import JSONResponse
from sqlalchemy.orm import Session

from app import errors
from app.db import get_db
from app.models import User
from app.schemas import ReleaseRecord
from app.security import authz
from app.security.deps import get_user_or_agent_key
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
