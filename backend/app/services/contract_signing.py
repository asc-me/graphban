"""Signing a negotiated contract (GRPH-P174).

Rules:
- A signature is one owner's, for one project, on the hash of the whole contract text
  (every kept clause, in order). Rows are kept; clearing marks `cleared_at`.
- `sign` takes a signed-in person only (no key, no agent), only while the negotiation is
  `ready_to_sign`, and only for the hash they were shown. A person who owns both projects
  signs once and it counts for both.
- The negotiation row is locked first, so a signature and a change made together can't
  both win. Any change to a clause clears the signatures in the change's own transaction
  (`clear`, called by `negotiations.take_turn`).
- The last signature writes the next contract version through `project_links.put_contract`
  and marks the negotiation `signed`. Until then the earlier version stays in force.
- `send_back` reopens the negotiation with a note and clears the signatures.
- `read` returns, for each owner who signed before and no longer counts, what changed since.
"""
# area: core
from __future__ import annotations

from datetime import datetime, timezone

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.errors import NotFound, Validation
from app.hashing import content_hash
from app.models import ContractNegotiation, ContractSignature, ProjectLink
from app.services import negotiations


class NotOwner(Exception):
    """The caller is not a signed-in owner of either project."""


def _now() -> datetime:
    return datetime.now(timezone.utc)


def kept_clauses(db: Session, negotiation_id: str) -> list:
    return [c for c in negotiations.clauses(db, negotiation_id) if c.state != "dropped"]


def contract_text(db: Session, negotiation_id: str) -> str:
    return "\n\n".join(c.text for c in kept_clauses(db, negotiation_id))


def contract_hash(db: Session, negotiation_id: str) -> str:
    return content_hash(contract_text(db, negotiation_id))


def active(db: Session, negotiation_id: str) -> list[ContractSignature]:
    return list(db.scalars(select(ContractSignature).where(
        ContractSignature.negotiation_id == negotiation_id,
        ContractSignature.cleared_at.is_(None)).order_by(ContractSignature.id)))


def clear(db: Session, neg: ContractNegotiation, reason: str) -> int:
    """Mark every standing signature cleared. Commits with the caller."""
    rows = active(db, neg.id)
    now = _now()
    for r in rows:
        r.cleared_at, r.cleared_reason = now, reason
    return len(rows)


def _owned(db: Session, user_id: str | None, link: ProjectLink) -> list[str]:
    if not user_id:
        return []
    from app.security import authz

    return [p for p in (link.from_project_id, link.to_project_id)
            if authz.project_role(db, user_id, p) == "owner"]


def _lock(db: Session, negotiation_id: str) -> ContractNegotiation:
    neg = db.get(ContractNegotiation, negotiation_id, with_for_update=True)
    if neg is None:
        raise NotFound(f"no negotiation {negotiation_id}")
    db.refresh(neg)  # a lock taken after a stale load must read the winner's row
    return neg


def _live_link(db: Session, neg: ContractNegotiation) -> ProjectLink:
    link = db.get(ProjectLink, neg.link_id)
    if link is None or link.removed_at is not None:
        raise Validation("the link is gone")
    return link


def sign(db: Session, *, negotiation_id: str, user_id: str | None,
         contract_hash_shown: str) -> dict:
    """Record the person's signature for each project they own. The last one puts the
    contract in force."""
    try:
        neg = _lock(db, negotiation_id)
        link = _live_link(db, neg)
        owned = _owned(db, user_id, link)
        if not owned:
            raise NotOwner("only a signed-in owner of a linked project can sign")
        if neg.state != "ready_to_sign":
            raise Validation(f"the negotiation is {neg.state}; it is not ready to sign")
        current = contract_hash(db, neg.id)
        if contract_hash_shown != current:
            raise Validation("the contract changed since you were shown it; read it again")
        signed_for = {s.project_id for s in active(db, neg.id)}
        snapshot = {str(c.id): c.text for c in kept_clauses(db, neg.id)}
        for project_id in owned:
            if project_id in signed_for:
                continue
            db.add(ContractSignature(
                negotiation_id=neg.id, project_id=project_id, user_id=user_id,
                contract_hash=current, clauses=snapshot, signed_at=_now()))
            signed_for.add(project_id)
        db.flush()
        in_force = {link.from_project_id, link.to_project_id} <= signed_for
        if in_force:
            from app.services import project_links

            neg.state, neg.turn_side, neg.updated_at = "signed", None, _now()
            # store_contract commits the version, the pointer and this state together.
            project_links.store_contract(
                db, home_project_id=link.to_project_id,
                counterparty_project_id=link.from_project_id,
                body=contract_text(db, neg.id), link_id=link.id, user_id=user_id)
        else:
            db.commit()
    except Exception:
        db.rollback()
        raise
    return read(db, negotiation_id)


def send_back(db: Session, *, negotiation_id: str, user_id: str | None, note: str) -> dict:
    """An owner opens the negotiation again with a note. Signatures are cleared."""
    if not (note or "").strip():
        raise Validation("a send-back needs a note")
    try:
        neg = _lock(db, negotiation_id)
        link = _live_link(db, neg)
        if not _owned(db, user_id, link):
            raise NotOwner("only a signed-in owner of a linked project can send it back")
        if neg.state != "ready_to_sign":
            raise Validation(f"the negotiation is {neg.state}; only one ready to sign is sent back")
        clear(db, neg, "sent back")
        neg.state, neg.turn_side = "running", "from"
        neg.send_back_note = note.strip()
        neg.updated_at = _now()
        db.commit()
    except Exception:
        db.rollback()
        raise
    return read(db, negotiation_id)


def changes_since(db: Session, sig: ContractSignature) -> dict:
    """Clauses added, removed and reworded since this signature's snapshot."""
    now = {str(c.id): c.text for c in kept_clauses(db, sig.negotiation_id)}
    then = sig.clauses or {}
    return {
        "added": [t for k, t in now.items() if k not in then],
        "removed": [t for k, t in then.items() if k not in now],
        "reworded": [{"was": then[k], "now": t} for k, t in now.items()
                     if k in then and then[k] != t],
    }


def read(db: Session, negotiation_id: str) -> dict:
    neg = db.get(ContractNegotiation, negotiation_id)
    if neg is None:
        raise NotFound(f"no negotiation {negotiation_id}")
    link = db.get(ProjectLink, neg.link_id)
    db.refresh(neg)
    standing = active(db, neg.id)
    standing_keys = {(s.project_id) for s in standing}
    rows = list(db.scalars(select(ContractSignature).where(
        ContractSignature.negotiation_id == neg.id,
        ContractSignature.cleared_at.is_not(None)).order_by(ContractSignature.id)))
    latest: dict[str, ContractSignature] = {}
    for s in rows:
        latest[s.user_id] = s
    since = [{"user_id": s.user_id, "project_id": s.project_id,
              "signed_at": s.signed_at.isoformat(), "cleared_reason": s.cleared_reason,
              "changes": changes_since(db, s)}
             for s in latest.values()
             if s.user_id not in {a.user_id for a in standing}]
    return {
        "id": neg.id, "link_id": neg.link_id, "state": neg.state,
        "send_back_note": neg.send_back_note,
        "clauses": [{"id": c.id, "position": c.position, "text": c.text, "state": c.state}
                    for c in negotiations.clauses(db, neg.id)],
        "contract_hash": contract_hash(db, neg.id),
        "signatures": [{"project_id": s.project_id, "user_id": s.user_id,
                        "signed_at": s.signed_at.isoformat(),
                        "contract_hash": s.contract_hash} for s in standing],
        "needs_signature_from": ([] if neg.state != "ready_to_sign" or link is None else
                                 [p for p in (link.from_project_id, link.to_project_id)
                                  if p not in standing_keys]),
        "changed_since_signed": since,
    }


def needing_signature(db: Session, project_id: str) -> list[ContractNegotiation]:
    """Negotiations ready to sign on a link at this project that it has not signed."""
    negs = db.scalars(select(ContractNegotiation).join(
        ProjectLink, ProjectLink.id == ContractNegotiation.link_id).where(
        ContractNegotiation.state == "ready_to_sign", ProjectLink.removed_at.is_(None),
        (ProjectLink.from_project_id == project_id) | (ProjectLink.to_project_id == project_id)
    ).order_by(ContractNegotiation.created_at)).all()
    return [n for n in negs
            if project_id not in {s.project_id for s in active(db, n.id)}]
