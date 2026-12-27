"""Flow page REST (GRPH-2984, P146 "Flow page").

Read-only. A reader must be able to read the project; anyone else gets a 404, never the
timings. Every number comes from `services/flow.py`, which the agent tool reads too."""
from fastapi import APIRouter, Depends, HTTPException
from sqlalchemy.orm import Session

from app.db import get_db
from app.errors import NotFound, Validation
from app.models import User
from app.security import authz
from app.security.deps import get_current_user
from app.services import flow as flow_svc

router = APIRouter(tags=["flow"])


def _http(e: Exception) -> HTTPException:
    if isinstance(e, NotFound):
        return HTTPException(404, str(e))
    return HTTPException(422, str(e) + (f" — {e.hint}" if getattr(e, "hint", None) else ""))


@router.get("/flow")
def flow_page(project_id: str, start: str | None = None, end: str | None = None,
              prd: str | None = None, line: str | None = None, kind: str | None = None,
              compare: str | None = None, at: str | None = None, label: str | None = None,
              db: Session = Depends(get_db), user: User = Depends(get_current_user)):
    """The period's headline, stage bar, CI panel, findings and slowest items, and its
    comparison with the previous period, a release or a date when `compare` is given."""
    authz.require_readable(db, user.id, project_id)
    try:
        return flow_svc.page(
            db, project_id,
            start=flow_svc.parse_moment(start, "start"), end=flow_svc.parse_moment(end, "end"),
            filters=flow_svc.Filters(prd=prd or None, line=line or None, kind=kind or None),
            compare_with=compare or None, at=flow_svc.parse_moment(at, "at"), label=label)
    except (NotFound, Validation) as e:
        raise _http(e) from e


@router.get("/flow/items/{item_ref}")
def flow_item(item_ref: str, project_id: str, db: Session = Depends(get_db),
              user: User = Depends(get_current_user)):
    """One item's timeline: its stage bar, and the CI panel beside it."""
    authz.require_readable(db, user.id, project_id)
    try:
        return flow_svc.item_view(db, project_id, item_ref)
    except (NotFound, Validation) as e:
        raise _http(e) from e
