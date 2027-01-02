"""Which changes are checked against a reviewed spec (GRPH-3473, P165).

A change is checked when it touches code a reviewed, live spec cites, or when its PRD
changes that spec. A change touching no cited code, with no such PRD, gets no check."""
# area: core
from sqlalchemy import select
from sqlalchemy.orm import Session

from app import errors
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


VERDICTS = ("matches", "differs", "not verified")
_WRONG = ("code", "spec")


def _s(v: dict, key: str) -> str:
    return str(v.get(key) or "").strip()


def judge_verdicts(verdicts: list[dict]) -> dict:
    """Validate and label the verdicts on the rules a change affects (GRPH-3474, P165).

    `matches` needs a `code_location`; with a `test` it is `matches`, without one it is
    shown as `matches by reading`. `not verified` needs a `reason` and is never counted
    as matching. `differs` names the rule, the code location and which one (`code` or
    `spec`) the reviewer thinks is wrong; a person decides any change to an approved spec."""
    shown: list[dict] = []
    for i, v in enumerate(verdicts):
        rule, kind = _s(v, "rule"), _s(v, "verdict")
        where = f"verdict {i + 1}"
        if not rule:
            raise errors.Validation(f"{where}: name the rule")
        if kind not in VERDICTS:
            raise errors.Validation(f"{where}: verdict must be one of {', '.join(VERDICTS)}")
        loc, test = _s(v, "code_location"), _s(v, "test")
        row = {"rule": rule, "verdict": kind, "code_location": loc or None,
               "test": test or None, "label": kind}
        if kind == "matches":
            if not loc:
                raise errors.Validation(f"{where}: matches needs the code location")
            if not test:
                row["label"] = "matches by reading"
        elif kind == "not verified":
            reason = _s(v, "reason")
            if not reason:
                raise errors.Validation(f"{where}: not verified needs a reason")
            row["reason"] = reason
        else:
            wrong = _s(v, "wrong")
            if not loc:
                raise errors.Validation(f"{where}: differs needs the code location")
            if wrong not in _WRONG:
                raise errors.Validation(f"{where}: differs says which is wrong: code or spec")
            row["wrong"] = wrong
            row["decided_by"] = "a person decides any change to an approved spec"
        shown.append(row)
    # `matching` counts only matches; not verified is reported apart and never added to it.
    return {"verdicts": shown,
            "counts": {"matches": sum(r["verdict"] == "matches" for r in shown),
                       "matches_by_reading": sum(r["label"] == "matches by reading" for r in shown),
                       "differs": sum(r["verdict"] == "differs" for r in shown),
                       "not_verified": sum(r["verdict"] == "not verified" for r in shown)}}
