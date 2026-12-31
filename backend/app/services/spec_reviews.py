"""Security reviews of system specs (GRPH-3470, P165).

A review is a record tied to a spec version and a code commit, shown as the last section of
the spec ("Security review"). It is not spec text: recording one makes no new version.
This module holds the "Checked and found sound" / "Not checked" lists; a review missing
either list is refused, so "reviewed" is never read as "secure"."""
import hashlib
import uuid

from sqlalchemy import select
from sqlalchemy.orm import Session

from app import errors
from app.models import SpecFinding, SpecReview
from app.services import documents as docs

SEVERITIES = ("critical", "high", "medium", "low")
AUTO_FILED = ("critical", "high")


def _items(name: str, value) -> list[str]:
    items = [str(v).strip() for v in (value or []) if str(v).strip()]
    if not items:
        raise errors.Validation(
            f"a review needs a non-empty {name} list",
            hint="list what was checked and found sound, and what was not checked")
    return items


def record_review(db: Session, *, project_id: str, slug: str, commit: str,
                  sound: list[str] | None, not_checked: list[str] | None,
                  reviewer: str = "", findings: list[dict] | None = None) -> dict:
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
    parsed = _findings(findings)
    # Flush so the review row exists before findings reference it.
    db.flush()
    for f in parsed:
        fp = _fingerprint(f["severity"], f["summary"])
        seen = db.scalars(select(SpecFinding).where(
            SpecFinding.project_id == project_id, SpecFinding.slug == slug,
            SpecFinding.fingerprint == fp)).first()
        if seen is not None:
            continue  # the same finding recorded again: nothing new
        finding = SpecFinding(
            id=f"SF-{uuid.uuid4().hex[:12]}", project_id=project_id, slug=slug,
            review_id=row.id, severity=f["severity"], summary=f["summary"],
            details=f["details"], fingerprint=fp)
        db.add(finding)
        db.flush()
        if f["severity"] in AUTO_FILED:
            _file_fix(db, finding)
    db.commit()
    return _view(row)


def _fingerprint(severity: str, summary: str) -> str:
    return hashlib.sha256(f"{severity}\n{summary.lower()}".encode()).hexdigest()[:24]


def _findings(value) -> list[dict]:
    out = []
    for f in value or []:
        summary = str(f.get("summary") or "").strip()
        severity = str(f.get("severity") or "").strip().lower()
        if not summary:
            raise errors.Validation("a finding needs a summary")
        if severity not in SEVERITIES:
            raise errors.Validation(
                f"a finding's severity is one of {', '.join(SEVERITIES)}")
        out.append({"summary": summary, "severity": severity,
                    "details": str(f.get("details") or "").strip()})
    return out


def _file_fix(db: Session, finding: SpecFinding) -> None:
    """File the finding as a fix on the maintenance line. The ticket states what must be true
    (the summary) and never how to exploit the problem (the details)."""
    from app.services import items as items_svc
    from app.services import lines as lines_svc

    line = lines_svc.get_line(db, finding.project_id) or lines_svc.create_line(
        db, finding.project_id)
    item = items_svc.create_item(
        db, title=f"Security ({finding.severity}): {finding.summary}"[:200],
        description=(f"A security review of spec {finding.slug} found a {finding.severity} "
                     f"problem: {finding.summary}\n\nThe details are kept on the box, in "
                     f"the spec's Security review (finding {finding.id}), for people who "
                     "can write to the project.\n\n## Acceptance\n- The statement in the "
                     f"finding's summary is true and a test asserts it: {finding.summary}"),
        project_id=finding.project_id, kind="fix", line_id=line.key, commit=False)
    finding.item_id = item.key


def file_finding(db: Session, *, project_id: str, slug: str, finding_id: str) -> dict:
    """One action by a person: file a finding that was not filed automatically."""
    finding = db.get(SpecFinding, finding_id)
    if finding is None or finding.project_id != project_id or finding.slug != docs._spec_slug(slug):
        raise errors.NotFound(f"finding not found: {finding_id}")
    if finding.item_id is None:
        _file_fix(db, finding)
        db.commit()
    return finding_view(finding)


def finding_view(f: SpecFinding, *, details: bool = False) -> dict:
    out = {"id": f.id, "severity": f.severity, "summary": f.summary, "item_id": f.item_id}
    if details:
        out["details"] = f.details
    return out


def finding_details(db: Session, *, project_id: str, slug: str, finding_id: str) -> dict:
    """The details of one finding. The router allows this only to someone who can write."""
    f = db.get(SpecFinding, finding_id)
    if f is None or f.project_id != project_id or f.slug != docs._spec_slug(slug):
        raise errors.NotFound(f"finding not found: {finding_id}")
    return finding_view(f, details=True)


def _view(r: SpecReview) -> dict:
    return {"id": r.id, "slug": r.slug, "spec_version": r.spec_version, "commit": r.commit,
            "reviewer": r.reviewer, "sound": list(r.sound), "not_checked": list(r.not_checked),
            "created_at": r.created_at.isoformat() if r.created_at else None}


def security_review(db: Session, *, project_id: str, slug: str,
                    include_details: bool = False) -> dict:
    """The Security review section: the newest review, or "Not reviewed".

    The details of a finding are left out unless `include_details` is set, which only the
    on-box view for a person who can write sets. Exports, publishing, tickets and the console
    report all use the default, so none of them can carry a detail."""
    slug = docs._spec_slug(slug)
    row = db.scalars(select(SpecReview).where(
        SpecReview.project_id == project_id, SpecReview.slug == slug
    ).order_by(SpecReview.created_at.desc())).first()
    if row is None:
        return {"title": "Security review", "status": "Not reviewed"}
    found = db.scalars(select(SpecFinding).where(
        SpecFinding.project_id == project_id, SpecFinding.slug == slug
    ).order_by(SpecFinding.created_at, SpecFinding.id)).all()
    return {"title": "Security review", "status": "Reviewed", **_view(row),
            "findings": [finding_view(f, details=include_details) for f in found]}


def public_section(db: Session, *, project_id: str, slug: str) -> dict:
    """The section as exports, published specs and the console report carry it: no details."""
    return security_review(db, project_id=project_id, slug=slug, include_details=False)
