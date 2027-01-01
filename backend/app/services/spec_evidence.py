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

from datetime import datetime, timedelta, timezone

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
# S2 (GRPH-3458): is the design still current. `changed` wins over `overdue`.
CURRENT = "current"
CHANGED = "changed"
OVERDUE = "overdue"
NOT_COMPARABLE = "not_comparable"
CURRENCY_STATUSES = (CURRENT, CHANGED, OVERDUE, NOT_COMPARABLE)
REVIEW_DUE = timedelta(days=365)  # GBC-P38 D12: 12 months since the last review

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


_UNREAD = object()


def evidence(db: Session, doc: Document, rows: list[Document] | None = None,
             now_shape=_UNREAD) -> dict:
    """The evidence for one locked version. `now_shape` is the Stack map's shape already
    read for this request (None: unreadable); omitted, the map is read here."""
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
        "currency": currency(db, doc, shape=now_shape),
    }


def live_specs(db: Session, project_id: str) -> list[dict]:
    """Evidence for each live system spec: the governing locked version of each slug."""
    docs = db.scalars(select(Document).where(
        Document.project_id == project_id, Document.kind == documents_svc.SYSTEM_SPEC,
        Document.status == documents_svc.LOCKED, Document.governing.is_(True),
        Document.slug != documents_svc.STACK_SLUG).order_by(Document.slug)).all()
    shape = readable_shape(db, project_id) if docs else None
    return [evidence(db, d, now_shape=shape) for d in docs]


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


def _shape_of(exported: dict) -> dict:
    """Ids and connections only: liveness, labels and provenance are left out, and so is a
    box or connection drawn only because something is online now (as for snapshots)."""
    boxes = sorted({str(b.get("id") or "") for b in exported.get("boxes") or []
                    if isinstance(b, dict) and not b.get("drawn_when_online")} - {""})
    edges = sorted({(str(e.get("from") or ""), str(e.get("to") or ""),
                     str(e.get("protocol") or ""))
                    for e in exported.get("connections") or []
                    if isinstance(e, dict) and not e.get("drawn_when_online")})
    return {"boxes": boxes, "connections": [list(e) for e in edges]}


def current_shape(db: Session, project_id: str, *, require_current: bool = False) -> dict | None:
    """The Stack map's shape today, or None when there is no map (or, with
    `require_current`, no current one). Writes nothing."""
    from app.services import stack as stack_svc

    exported = stack_svc.export_map(db, project_id, release_offline=False)
    state = exported.get("freshness") or "unmapped"
    if state == "unmapped" or (require_current and state != "mapped"):
        return None
    return _shape_of(exported)


def _edge_key(e) -> str:
    a, b, proto = (list(e) + ["", "", ""])[:3]
    return f"{a} > {b}" + (f" ({proto})" if proto else "")


def _diff(old: dict, new: dict) -> dict:
    ob, nb = set(old.get("boxes") or []), set(new.get("boxes") or [])
    oe = {tuple(e) for e in old.get("connections") or []}
    ne = {tuple(e) for e in new.get("connections") or []}
    return {"added": sorted(nb - ob) + sorted(_edge_key(e) for e in ne - oe),
            "removed": sorted(ob - nb) + sorted(_edge_key(e) for e in oe - ne)}


def readable_shape(db: Session, project_id: str) -> dict | None:
    """The current map's shape, or None when it cannot be read. The read runs in a
    savepoint, so a database error leaves the request's transaction usable."""
    try:
        with db.begin_nested():
            return current_shape(db, project_id, require_current=True)
    except Exception:  # noqa: BLE001 — an unreadable map is unknown, not a pass
        return None


def currency(db: Session, doc: Document, now: datetime | None = None, *,
             shape=_UNREAD) -> dict:
    """Is a live version still current: `changed` (the map's shape differs from the one
    stored at the last review, listing what was added and removed), `overdue` (more than 12
    months since it), `not_comparable` (no shape then, or no readable current map now), or
    `current`. Reads only; writes nothing."""
    now = now or datetime.now(timezone.utc)
    reviewed = doc.reviewed_at or doc.created_at
    if reviewed is not None and reviewed.tzinfo is None:
        reviewed = reviewed.replace(tzinfo=timezone.utc)
    out = {"status": CURRENT, "reviewed_at": reviewed.isoformat() if reviewed else None,
           "added": [], "removed": []}
    now_shape = readable_shape(db, doc.project_id) if shape is _UNREAD else shape
    then = doc.stack_shape if isinstance(doc.stack_shape, dict) else None
    if then is None or now_shape is None:
        out["status"] = NOT_COMPARABLE
        out["reason"] = ("no Stack map was recorded when this version was last reviewed"
                         if then is None else "there is no readable, current Stack map")
        return out
    diff = _diff(then, now_shape)
    out.update(diff)
    if diff["added"] or diff["removed"]:
        out["status"] = CHANGED
    elif reviewed is not None and now - reviewed > REVIEW_DUE:
        out["status"] = OVERDUE
    return out


def review_spec(db: Session, *, project_id: str, slug: str, reviewed_by: str, at_commit: str,
                actor: str = "") -> dict:
    """A person records "still correct at this commit" on the live version (GRPH-3459).

    Makes no version and leaves the text alone: it stores the person, the time, the commit
    and the Stack map's current shape, which clears `changed` and `overdue`. An agent is
    refused on the accepting rule: a person must be named, and must be a member with write.
    """
    from app.services import design_sets, handles

    slug = documents_svc._spec_slug(slug)
    person, _relayed = design_sets._person(db, actor, reviewed_by)
    member = handles.resolve_project_person(db, project_id, person)
    if member is None:
        raise errors.Validation(
            f"reviewed_by {reviewed_by!r} is not a person with write on this project",
            hint="name a real member by id, handle or email; an agent cannot invent one")
    if not (at_commit or "").strip():
        raise errors.Validation("reviewing names the commit the spec was checked against",
                                hint="pass commit with the revision the spec describes")
    rows = documents_svc._spec_rows(db, project_id, slug)
    if not rows:
        raise errors.NotFound(f"system spec not found: {slug}")
    live = next((r for r in reversed(rows) if r.status == documents_svc.LOCKED and r.governing), None)
    if live is None:
        raise errors.Validation(f"{slug} has no live version to review",
                                hint="accept the spec first")
    live.reviewed_by = f"user:{member.id}"
    live.reviewed_at = datetime.now(timezone.utc)
    live.reviewed_commit = at_commit.strip()
    live.stack_shape = documents_svc._live_shape(db, project_id)
    db.commit()
    return currency(db, live)
