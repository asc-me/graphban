"""Document byte read (GRPH-1276 / GRPH-P64). Bytes come only from here, never from the row.

Diagram citation checks (GRPH-2705) are a read of the project the document is in: one
POST carries every token in that document. The service lives with the PRD section
lookup it uses.
"""
from fastapi import APIRouter, Depends, HTTPException, Response
from fastapi.responses import JSONResponse
from pydantic import BaseModel
from sqlalchemy.orm import Session

from app import errors
from app.db import get_db
from app.models import Document, User
from app.security import authz
from app.security.deps import get_current_user
from app.services import documents as docs_svc
from app.services import prds as prds_svc

router = APIRouter(prefix="/documents", tags=["documents"])


class ResolveCitationsIn(BaseModel):
    project_id: str
    citations: list[str]


@router.post("/citations/resolve")
def resolve_citations(
    body: ResolveCitationsIn,
    db: Session = Depends(get_db),
    user: User = Depends(get_current_user),
):
    """Every citation in one document. A miss is `unresolved` in a 200, not an error.

    An error status is reserved for a check that did not run (the client shows
    "could not check"). A stranger's project is 404, the same as any other read.
    """
    authz.require_readable(db, user.id, body.project_id)
    return prds_svc.resolve_diagram_citations(db, body.project_id, body.citations)


@router.get("/{doc_id}/bytes")
def read_bytes(doc_id: str, db: Session = Depends(get_db), user: User = Depends(get_current_user)):
    doc = db.get(Document, doc_id)
    if doc is None:
        raise HTTPException(404, "document not found")
    authz.require_readable(db, user.id, doc.project_id)
    try:
        data, mime = docs_svc.read_blob(db, doc.project_id, doc_id)
    except errors.BlobPending as e:
        return JSONResponse(status_code=409, content={
            "error": "conflict", "code": e.code, "detail": str(e), "hint": e.hint})
    except errors.NotFound as e:
        raise HTTPException(404, str(e))
    except errors.Unavailable as e:
        return JSONResponse(status_code=503, content={
            "error": "unavailable", "code": e.code, "detail": str(e), "hint": e.hint})
    return Response(content=data, media_type=mime or "application/octet-stream")
