"""Entitlement registry REST (GRPH-1248). Thin: the logic is `services/entitlements.py`."""
from fastapi import APIRouter, Depends, HTTPException
from sqlalchemy.orm import Session

from app import errors
from app.db import get_db
from app.models import User
from app.schemas import EntitlementIn, EntitlementOut, EntitlementPatch, EntitlementsOut
from app.security import authz
from app.security.deps import get_current_user
from app.services import entitlements as svc

router = APIRouter(tags=["entitlements"])


def _http(fn, *a, **kw):
    """The service raises `errors.*`; REST speaks HTTP."""
    try:
        return fn(*a, **kw)
    except errors.Validation as e:
        raise HTTPException(422, str(e))
    except errors.NotFound as e:
        raise HTTPException(404, str(e))


@router.get("/entitlements", response_model=EntitlementsOut)
def list_entitlements(project_id: str = "core", db: Session = Depends(get_db),
                      user: User = Depends(get_current_user)):
    authz.require_readable(db, user.id, project_id)
    return {"entitlements": svc.list_entitlements(db, project_id),
            "runner_declaration_note": svc.RUNNER_DECLARATION_NOTE}


@router.post("/entitlements", response_model=EntitlementOut, status_code=201)
def create_entitlement(body: EntitlementIn, project_id: str = "core",
                       db: Session = Depends(get_db), user: User = Depends(get_current_user)):
    authz.require_writable(db, user.id, project_id)
    return _http(svc.create, db, project_id, **body.model_dump())


@router.patch("/entitlements/{entitlement_id}", response_model=EntitlementOut)
def update_entitlement(entitlement_id: str, body: EntitlementPatch, project_id: str = "core",
                       db: Session = Depends(get_db), user: User = Depends(get_current_user)):
    authz.require_writable(db, user.id, project_id)
    return _http(svc.update, db, project_id, entitlement_id,
                 **body.model_dump(exclude_unset=True))


@router.delete("/entitlements/{entitlement_id}", status_code=204)
def delete_entitlement(entitlement_id: str, project_id: str = "core",
                       db: Session = Depends(get_db), user: User = Depends(get_current_user)):
    authz.require_writable(db, user.id, project_id)
    _http(svc.delete, db, project_id, entitlement_id)
