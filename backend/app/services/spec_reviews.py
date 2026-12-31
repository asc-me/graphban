"""Security reviews of system specs (GRPH-3470, P165).

A review is a record tied to a spec version and a code commit, shown as the last section of
the spec ("Security review"). It is not spec text: recording one makes no new version.
This module holds the "Checked and found sound" / "Not checked" lists; a review missing
either list is refused, so "reviewed" is never read as "secure"."""
import uuid

from sqlalchemy import select
from sqlalchemy.orm import Session

from app import errors
from app.models import SpecReview
from app.services import documents as docs


def _items(name: str, value) -> list[str]:
    items = [str(v).strip() for v in (value or []) if str(v).strip()]
    if not items:
        raise errors.Validation(
            f"a review needs a non-empty {name} list",
            hint="list what was checked and found sound, and what was not checked")
    return items


def record_review(db: Session, *, project_id: str, slug: str, commit: str,
                  sound: list[str] | None, not_checked: list[str] | None,
                  reviewer: str = "") -> dict:
    slug = docs._spec_slug(slug)
    sound_items = _items("sound", sound)
    unchecked = _items("not_checked", not_checked)
    if not (commit or "").strip():
        raise errors.Validation("a review names the commit it read",
                                hint="pass commit with the revision reviewed")
    rows = docs._spec_rows(db, project_id, slug)
    if not rows:
        raise errors.NotFound(f"system spec not found: {slug}")
    row = SpecReview(
        id=f"SR-{uuid.uuid4().hex[:12]}", project_id=project_id, slug=slug,
        spec_version=docs.spec_label(rows[-1]), commit=commit.strip(), reviewer=reviewer,
        sound=sound_items, not_checked=unchecked)
    db.add(row)
    db.commit()
    return _view(row)


def _view(r: SpecReview) -> dict:
    return {"id": r.id, "slug": r.slug, "spec_version": r.spec_version, "commit": r.commit,
            "reviewer": r.reviewer, "sound": list(r.sound), "not_checked": list(r.not_checked),
            "created_at": r.created_at.isoformat() if r.created_at else None}


def security_review(db: Session, *, project_id: str, slug: str) -> dict:
    """The Security review section: the newest review, or "Not reviewed"."""
    slug = docs._spec_slug(slug)
    row = db.scalars(select(SpecReview).where(
        SpecReview.project_id == project_id, SpecReview.slug == slug
    ).order_by(SpecReview.created_at.desc())).first()
    if row is None:
        return {"title": "Security review", "status": "Not reviewed"}
    return {"title": "Security review", "status": "Reviewed", **_view(row)}
