"""The question a person gets when the agents stop on a clause (GRPH-3671, GRPH-P174).

One `wait:decision` item in the linking (`from`) project carries the clause, each side's
position and why, and one option per side's text. The other project's Triage shows the same
row (`triage._negotiation_question_rows`), so there is one question, not two.

Rules:
- Stops: a clause with three rounds and no agreement (a round is one turn from each side, so
  six stored turns on the clause); a negotiation that reaches 20 clauses or 12 turns for one
  side (the turn that crosses the limit stops the first open clause; a 21st clause and a
  13th turn from that side are refused); a clause an agent says needs an action that is off;
  a clause an agent says contradicts an approved PRD, named by PRD and section and checked
  here; a clause an agent refuses.
- Only the clause is `needs_person`; the negotiation is, when no other clause can move.
- Nobody answering changes nothing: no timer, nothing agreed by default, and the contract in
  force stays. Answering the question is GRPH-3672.
"""
# area: core
from __future__ import annotations

from sqlalchemy import String, cast, select
from sqlalchemy.orm import Session

from app.errors import Validation
from app.models import ContractClause, ContractNegotiation, ContractTurn, Item, ProjectLink

ROUNDS_LIMIT = 3          # rounds on one clause without agreement
CLAUSE_LIMIT = 20         # clauses in one negotiation
SIDE_TURN_LIMIT = 12      # turns taken by one side

CAUSES = ("rounds", "clause_limit", "turn_limit", "action_off", "prd_conflict", "refused",
          "agent_failed")  # the last is filed by negotiation_starts, on a turn, not a clause

_WHY = {
    "rounds": "it had {n} rounds without agreement",
    "clause_limit": "the negotiation reached {n} clauses",
    "turn_limit": "one side reached {n} turns",
    "action_off": "it needs an action that is off on the link",
    "prd_conflict": "it would contradict an approved PRD",
    "refused": "one side refused it",
}


def check_action(link: ProjectLink, name: str) -> str:
    """The action an agent says a clause needs. It must exist and be off in at least one
    direction of the link; returns the name."""
    from app.services import link_actions

    name = (name or "").strip()
    if name not in link_actions.ACTIONS:
        raise Validation(f"needs_action {name!r} is not a link action: "
                         f"{', '.join(link_actions.ALL_ACTIONS)}")
    if name in (link.forward_actions or []) and name in (link.back_actions or []):
        raise Validation(f"the action {name!r} is on in both directions of the link")
    return name


def check_prd(db: Session, project_id: str, ref: dict | None) -> dict:
    """The PRD and section an agent says a clause contradicts. The PRD must be an approved
    one in the agent's own project and the section one of its headings."""
    from app.services import prds as prds_svc

    if not isinstance(ref, dict):
        raise Validation("contradicts_prd is {prd_id, section}")
    pid, section = str(ref.get("prd_id") or "").strip(), str(ref.get("section") or "").strip()
    prd = prds_svc.get_prd(db, pid, project_ids=[project_id]) if pid else None
    if prd is None or prd.project_id != project_id:
        raise Validation(f"no PRD {pid!r} in this project")
    if prd.status != "approved":
        raise Validation(f"PRD {pid} is {prd.status}, not approved")
    headings = {h.strip().lower() for h in prds_svc.section_bodies(prd.body or "")}
    if not section or section.lower() not in headings:
        raise Validation(f"PRD {pid} has no section {section!r}")
    return {"prd_id": prd.id, "section": section}


def _positions(db: Session, clause: ContractClause) -> dict[str, dict]:
    """Each side's current text and its last stated reason."""
    out = {s: {"text": clause.text, "why": ""} for s in ("from", "to")}
    rows = db.scalars(select(ContractTurn).where(
        ContractTurn.clause_id == clause.id).order_by(ContractTurn.id)).all()
    for t in rows:
        if t.verb in ("propose", "counter") and t.text:
            out[t.side]["text"] = t.text
        if (t.reason or "").strip():
            out[t.side]["why"] = t.reason.strip()
    return out


def clause_rounds(db: Session, clause_id: int) -> int:
    """Stored turns on a clause that are not acceptances."""
    return len(db.scalars(select(ContractTurn.id).where(
        ContractTurn.clause_id == clause_id, ContractTurn.verb != "accept")).all())


def ask(db: Session, neg: ContractNegotiation, clause: ContractClause, *, cause: str,
        action: str | None = None, prd: dict | None = None, n: int = 0,
        agent_id: str | None = None) -> Item:
    """File the one question for a clause in the linking project; no commit. A clause with a
    question already open gets no second one."""
    from app.services import items as items_svc
    existing = question_for(db, neg, clause.id)
    if existing is not None:
        return existing
    link = db.get(ProjectLink, neg.link_id)
    pos = _positions(db, clause)
    lines = [f"Clause {clause.position}: {clause.text}", "",
             f"Stopped because {_WHY[cause].format(n=n)}.", "",
             f"Linking side wants: {pos['from']['text']}",
             f"  Why: {pos['from']['why'] or 'not given'}",
             f"Linked side wants: {pos['to']['text']}",
             f"  Why: {pos['to']['why'] or 'not given'}"]
    if action:
        from app.models import Project
        from app.services import link_actions

        proj = db.get(Project, link.to_project_id)
        lines += ["", f"It needs the action '{link_actions.words(action)}' ({action}), which is "
                      f"off. An owner of {proj.name if proj else link.to_project_id} or of "
                      "the linking project can turn it on in the link's settings."]
    if prd:
        lines += ["", f"It would contradict PRD {prd['prd_id']}, section {prd['section']}."]
    a, b = pos["from"]["text"], pos["to"]["text"]
    options = [f"Linking side's text: {a}", f"Linked side's text: {b}"]
    item = items_svc.create_item(
        db, title=f"Contract clause {clause.position} needs a person",
        description="\n".join(lines), tags=["wait:decision", "contract-clause"],
        status="blocked", project_id=link.from_project_id,
        question=f"The agents stopped on contract clause {clause.position}: "
                 f"{clause.text[:200]}. Which text stands?",
        options=options, question_kind="scope", commit=False)
    item.decision = {**(item.decision or {}), "negotiation": {
        "id": neg.id, "clause_id": clause.id, "link_id": link.id, "cause": cause,
        "action": action, "prd": prd,
        "from_project_id": link.from_project_id, "to_project_id": link.to_project_id}}
    return item


def ask_agent_failed(db: Session, neg: ContractNegotiation, link: ProjectLink, side: str,
                     rnd: int, description: str) -> Item:
    """The one question when the agents failed twice on a turn (GRPH-3675): no clause, one
    option, `Try again`; no commit. Filed in the linking project like a clause question."""
    from app.services import items as items_svc

    item = items_svc.create_item(
        db, title="Contract negotiation: the agents stopped and need a person",
        description=description, tags=["wait:decision", "contract-clause"],
        status="blocked", project_id=link.from_project_id,
        question=f"The {side} side's agent failed twice on its turn. Try again?",
        options=["Try again"], question_kind="scope", commit=False)
    item.decision = {**(item.decision or {}), "negotiation": {
        "id": neg.id, "clause_id": None, "link_id": link.id, "cause": "agent_failed",
        "round": rnd, "side": side, "action": None, "prd": None,
        "from_project_id": link.from_project_id, "to_project_id": link.to_project_id}}
    return item


def _clause_questions(db: Session, project_ids) -> list[Item]:
    ids = list(project_ids)
    if not ids:
        return []
    # Tags and the negotiation payload are JSON; filter in SQL so a Triage feed does not
    # load every unfinished item of the linking project(s).
    out = []
    for it in db.scalars(select(Item).where(
            Item.project_id.in_(ids), Item.status != "done",
            Item.decision.isnot(None),
            cast(Item.tags, String).like('%"contract-clause"%'),
            cast(Item.decision, String).like('%"negotiation"%'))):
        d = it.decision if isinstance(it.decision, dict) else {}
        if isinstance(d.get("negotiation"), dict) and not d.get("answer"):
            out.append(it)
    return out


def question_for(db: Session, neg: ContractNegotiation, clause_id: int) -> Item | None:
    """The open question for a clause, or None. It lives in the linking project."""
    link = db.get(ProjectLink, neg.link_id)
    return next((it for it in _clause_questions(db, [link.from_project_id])
                 if it.decision["negotiation"]["id"] == neg.id
                 and it.decision["negotiation"]["clause_id"] == clause_id), None)


def for_project(db: Session, project_id: str) -> list[Item]:
    """Open clause questions on links that touch this project, on either side."""
    links = list(db.scalars(select(ProjectLink).where(
        (ProjectLink.from_project_id == project_id) | (ProjectLink.to_project_id == project_id))))
    by_link = {lk.id for lk in links}
    return [it for it in _clause_questions(db, {lk.from_project_id for lk in links})
            if it.decision["negotiation"]["link_id"] in by_link]
