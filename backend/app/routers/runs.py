"""`/api/runs` — the Runs report under Observe (GRPH-2215)."""
from fastapi import APIRouter, Depends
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
