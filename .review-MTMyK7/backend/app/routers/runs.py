"""`/api/runs` — the Runs report under Observe (GRPH-2215)."""
from fastapi import APIRouter, Depends, HTTPException
from sqlalchemy.orm import Session

from app.db import get_db
from app.models import User
from app.security import authz
from app.security.deps import get_current_user
from app.services import runs as svc

router = APIRouter(prefix="/runs", tags=["runs"])


@router.get("")
def list_runs(project_id: str, outcome: str | None = None, scope: str | None = None,
              machine: str | None = None, limit: int = 200,
              db: Session = Depends(get_db), user: User = Depends(get_current_user)):
    """One row per run, newest first. Project-scoped: `require_readable` refuses a stranger."""
    authz.require_readable(db, user.id, project_id)
    return svc.list_runs(db, project_id, outcome=outcome, scope=scope, machine=machine,
                         limit=min(max(limit, 1), 500))


@router.get("/{run_id}")
def get_run(run_id: str, project_id: str, db: Session = Depends(get_db),
            user: User = Depends(get_current_user)):
    """One run: timeline, children and the left-behind checks, each run at read time."""
    authz.require_readable(db, user.id, project_id)
    out = svc.get_run(db, project_id, run_id)
    if out is None:
        raise HTTPException(404, "run not found")
    return out
