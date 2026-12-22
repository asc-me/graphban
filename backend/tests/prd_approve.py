"""Earn `approved` the way the product does — finish the grill, never set the field."""

from app.services import prds as prd_svc


def approve(db, prd):
    """Record answers on every dimension and derive status. Commits."""
    ensure_acceptance(db, prd)
    ensure_drain_cost(db, prd)
    window = prd_svc.grill_window(db, prd.id)
    prior = prd_svc.grill_history(db, prd.id, since=window)
    prd_svc.record_grill_turns(db, prd.id, prior + [
        {"role": "user", "text": f"Answer, round {len(prd_svc.baseline_chain(db, prd.id))}."}])
    for name in prd_svc.DIMENSIONS:
        prd_svc.set_dimension(db, prd.id, name, "resolved")
    return prd_svc.sync_status(db, prd)


def approve_id(prd_id: str):
    """HTTP-test helper: open a session, approve, close. The next request sees `approved`."""
    from app.db import SessionLocal

    db = SessionLocal()
    try:
        prd = prd_svc.get_prd(db, prd_id)
        if prd is None:
            raise AssertionError(f"prd not found: {prd_id}")
        return approve(db, prd)
    finally:
        db.close()


def ensure_acceptance(db, prd):
    """Give a fixture body the acceptance list a grill now requires (GRPH-2219).

    A grill does not complete on a body with implementable sections and no acceptance
    clause `decompose_prd` can read. Fixtures written before that rule get one clause per
    implementable section, naming it, so every clause routes. Commits; a body that already
    has acceptance is left alone.
    """
    if not prd_svc.acceptance_outstanding(db, prd):
        return prd
    sections = [t for t, text in prd_svc.section_bodies(prd.body).items()
                if prd_svc.is_implementable_section(t, text)]
    clauses = "\n".join(f"- {t}: built as the section says." for t in sections)
    prd.body = f"{prd.body.rstrip()}\n\n## Acceptance\n\n{clauses}\n"
    db.commit()
    return prd


#: What `ensure_drain_cost` states in a per-cycle section.
DRAIN_COST_STATEMENT = (
    "Per-cycle scope and cost: a `--prd` run reads that PRD's items, a `--line` run the "
    "line's, a `--drain` run its scopes' items; one list call per cycle each."
)


def ensure_drain_cost(db, prd):
    """Give a per-cycle drain section the scope and cost a grill now requires (GRPH-2616).

    A grill does not complete while a section that adds per-cycle drain work leaves out
    which items it reads on `--prd`, `--line` and `--drain` runs and what that costs.
    Fixtures written before that rule get one statement appended to each such section.
    Commits; a body with nothing missing is left alone.
    """
    if not prd_svc.missing_drain_cost(prd.body):
        return prd
    body = prd.body
    for title in prd_svc.per_cycle_sections(body):
        text = prd_svc.section_bodies(body).get(title, "")
        body = prd_svc.replace_section(body, title, f"{text.rstrip()}\n\n{DRAIN_COST_STATEMENT}\n")
    prd.body = body
    db.commit()
    return prd
