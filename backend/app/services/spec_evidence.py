"""Who wrote a system spec, who approved it, against which commit (GRPH-3457, GRPH-P160 S1).

These checks report; they never refuse (D2). Accepting a spec and approving a PRD work as
they did. Unknown stays unknown (D5): an approver or author nobody could resolve, an
unreadable diagram line, a commit no run has checked, are each reported as that — never as
a pass.

Each live spec gets exactly one status, the first that applies:

    unreadable        a diagram line the parser could not read
    unknown           the approver, or any author, cannot be resolved to a person
    by_author         the approver is one of the authors
    commit_unverified the commit has not been checked, or is not on the default branch
    verified          an independent approver, and a commit on the default branch

The commit is checked by the CLI, which has the repository (`record_commit_check`); the
box never probes anything.
"""
from __future__ import annotations

from datetime import datetime, timezone

from sqlalchemy import select
from sqlalchemy.orm import Session

from app import errors
from app.models import Agent, ApiKey, Document, GrillTurn, Prd
from app.services import diagrams as diagrams_svc
from app.services import documents as documents_svc

UNREADABLE = "unreadable"
UNKNOWN = "unknown"
BY_AUTHOR = "by_author"
COMMIT_UNVERIFIED = "commit_unverified"
VERIFIED = "verified"
STATUSES = (UNREADABLE, UNKNOWN, BY_AUTHOR, COMMIT_UNVERIFIED, VERIFIED)

#: What the CLI may report for a commit, and the reason shown on the box for each failure.
COMMIT_RESULTS = {
    "verified": "",
    "not_found": "the commit does not exist in the repository",
    "not_on_default": "the commit is not on the project's default branch",
}


def resolve_owner(db: Session, project_id: str, identity: str) -> str | None:
    """The person (`user:<id>`) behind who wrote or relayed something, or None.

    A person is themselves. An agent or a key counts as the person who owns its key.
    Anything that cannot be traced to exactly one owner is None, never a guess."""
    who = (identity or "").strip()
    if not who:
        return None
    if who.startswith("user:"):
        return who if who[5:] else None
    if who.startswith("agent:") or who.startswith("key:"):
        name = who.split(":", 1)[1]
        agent = db.get(Agent, name)
        if agent is not None and agent.project_id == project_id:
            return _key_owner(db, agent.api_key_id)
        keys = db.scalars(select(ApiKey).where(
            ApiKey.name == name,
            (ApiKey.project_id == project_id) | (ApiKey.project_id.is_(None)))).all()
        owners = {k.user_id for k in keys}
        return f"user:{owners.pop()}" if len(owners) == 1 else None
    agent = db.get(Agent, who)
    if agent is not None and agent.project_id == project_id:
        return _key_owner(db, agent.api_key_id)
    return None


def _key_owner(db: Session, key_id: str | None) -> str | None:
    key = db.get(ApiKey, key_id) if key_id else None
    return f"user:{key.user_id}" if key is not None and key.user_id else None


def prd_approver(db: Session, prd: Prd) -> str:
    """The person whose act completed the PRD's grill: the supplier of the last answer in
    the current interrogation. "" when no person can be named."""
    turn = db.scalars(select(GrillTurn).where(
        GrillTurn.prd_id == prd.id, GrillTurn.project_id == prd.project_id,
        GrillTurn.role == "user").order_by(GrillTurn.seq.desc())).first()
    if turn is None:
        return ""
    actor = (turn.actor or "").strip()
    if turn.via == "human" and actor:
        return f"user:{actor.removeprefix('user:')}"
    return resolve_owner(db, prd.project_id, actor) or ""


def authors_of(db: Session, doc: Document, rows: list[Document]) -> list[str | None]:
    """Everyone who saved text for `doc` since the previous locked version of the slug, as
    persons; None stands for an author who could not be resolved. Another PRD's drafts are
    not this version's text."""
    below = [r for r in rows if r.status == documents_svc.LOCKED and r.version < doc.version]
    floor = below[-1].version if below else 0
    seen: list[str | None] = []
    for r in rows:
        if r.version <= floor or r.version > doc.version:
            continue
        if r is not doc and (r.status == documents_svc.LOCKED or r.prd_id not in (None, doc.prd_id)):
            continue
        person = resolve_owner(db, doc.project_id, r.created_by)
        if person not in seen:
            seen.append(person)
    return seen


def evidence(db: Session, doc: Document, rows: list[Document] | None = None) -> dict:
    """The evidence for one locked version."""
    rows = rows if rows is not None else documents_svc._spec_rows(db, doc.project_id, doc.slug)
    approver = (doc.approved_by or doc.accepted_by or "").strip() or None
    authors = authors_of(db, doc, rows)
    known = [a for a in authors if a is not None]
    if approver is None or None in authors or not authors:
        independent: bool | None = None
        if approver is not None and approver in known:
            independent = False  # a known fact even when another author is unknown
    else:
        independent = approver not in known
    problems = diagrams_svc.diagram_problems(documents_svc.body_text(doc))
    commit = (doc.accepted_commit or "").strip()
    if not commit:
        commit_state, reason = "unverified", "no commit was recorded for this version"
    elif doc.commit_check == "verified":
        commit_state, reason = "verified", ""
    elif doc.commit_check:
        commit_state = "unverified"
        reason = doc.commit_reason or COMMIT_RESULTS.get(doc.commit_check, "")
    else:
        commit_state, reason = "unverified", "no run has checked this commit yet"
    if problems:
        status = UNREADABLE
    elif approver is None or None in authors or not authors:
        status = UNKNOWN
    elif not independent:
        status = BY_AUTHOR
    elif commit_state != "verified":
        status = COMMIT_UNVERIFIED
    else:
        status = VERIFIED
    return {
        "slug": doc.slug, "spec_version": documents_svc.spec_label(doc), "status": status,
        "approver": approver,
        "authors": [a for a in authors],
        "independent": independent,
        "commit": commit, "commit_state": commit_state, "commit_reason": reason,
        "commit_checked_at": (doc.commit_checked_at.isoformat()
                              if doc.commit_checked_at is not None else None),
        "unreadable_lines": len(problems),
    }


def live_specs(db: Session, project_id: str) -> list[dict]:
    """Evidence for each live system spec: the governing locked version of each slug."""
    docs = db.scalars(select(Document).where(
        Document.project_id == project_id, Document.kind == documents_svc.SYSTEM_SPEC,
        Document.status == documents_svc.LOCKED, Document.governing.is_(True),
        Document.slug != documents_svc.STACK_SLUG).order_by(Document.slug)).all()
    return [evidence(db, d) for d in docs]


def record_commit_check(
    db: Session, *, project_id: str, slug: str, spec_version: str, commit: str, result: str,
    reason: str = "",
) -> dict:
    """Record what the CLI found when it checked a version's commit. Reporting only: a
    result for a commit the version does not carry is refused, so a stale run cannot
    mark a changed version."""
    if result not in COMMIT_RESULTS:
        raise errors.Validation(
            f"result {result!r} is not one of {sorted(COMMIT_RESULTS)}")
    rows = documents_svc._spec_rows(db, project_id, slug)
    doc = next((r for r in rows if r.status == documents_svc.LOCKED
                and documents_svc.spec_label(r) == spec_version), None)
    if doc is None:
        raise errors.NotFound(f"no locked version {spec_version} of {slug}")
    if (doc.accepted_commit or "").strip() != (commit or "").strip():
        raise errors.Validation(
            f"{slug} {spec_version} was accepted against {doc.accepted_commit!r}, not {commit!r}")
    doc.commit_check = result
    doc.commit_reason = (reason or COMMIT_RESULTS[result]).strip()
    doc.commit_checked_at = datetime.now(timezone.utc)
    db.commit()
    return evidence(db, doc, rows)
