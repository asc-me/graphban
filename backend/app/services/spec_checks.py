"""Which changes are checked against a reviewed spec (GRPH-3473, P165).

A change is checked when it touches code a reviewed, live spec cites, or when its PRD
changes that spec. A change touching no cited code, with no such PRD, gets no check."""
# area: core
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.models import Document, SpecReview
from app.services import documents as docs
from app.services import spec_reviews as reviews


def _live_row(db: Session, project_id: str, slug: str) -> Document | None:
    rows = [r for r in docs._spec_rows(db, project_id, slug) if docs._state_of(r) == "live"]
    return rows[-1] if rows else None


def _reviewed(db: Session, project_id: str, slug: str) -> bool:
    return db.scalars(select(SpecReview.id).where(
        SpecReview.project_id == project_id, SpecReview.slug == slug)).first() is not None


def _cites(cited: str, path: str) -> bool:
    cited = cited.strip().rstrip("/")
    return bool(cited) and (path == cited or path.startswith(cited + "/"))


def checks_for_change(db: Session, *, project_id: str, paths: list[str],
                      prd_id: str | None = None) -> dict:
    """`{checks: [{slug, spec_version, reasons, paths}]}`: the reviewed live specs this
    change must be checked against. `reasons` is `cites code` and/or `prd changes spec`."""
    paths = [p.strip().lstrip("./") if p.startswith("./") else p.strip()
             for p in paths if p and p.strip()]
    changed: set[str] = set()
    if prd_id:
        changed = {s["slug"] for s in docs.specs_for_prd(db, prd_id, project_id)
                   if s.get("relation") == "changes"}
    slugs = set(db.scalars(select(Document.slug).where(
        Document.project_id == project_id, Document.kind == docs.SYSTEM_SPEC,
        Document.slug.is_not(None))))
    out: list[dict] = []
    for slug in sorted(slugs):
        live = _live_row(db, project_id, slug)
        if live is None or not _reviewed(db, project_id, slug):
            continue
        cited = reviews._cited_paths(docs.body_text(live) or "")
        hit = sorted({p for p in paths for c in cited if _cites(c, p)})
        reasons = (["cites code"] if hit else []) + (
            ["prd changes spec"] if slug in changed else [])
        if reasons:
            out.append({"slug": slug, "spec_version": docs.spec_label(live),
                        "reasons": reasons, "paths": hit})
    return {"checks": out}
