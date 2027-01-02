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
  force stays.
- A person answers (GRPH-3672, `answer`): a signed-in owner of one of the two projects only.
  Picking the other side's text settles the clause; picking one's own side's text is one of two
  answers and the question stays open, saying what was chosen; an owner of both settles it
  either way. Words of their own go to both agents as a turn (verb `answer`), the clause opens
  again and gets ROUNDS_LIMIT more rounds. The answer is stored as a turn naming the person.
  Turning on the action the clause needs is the same function as `PUT .../actions`.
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


class NotOwner(Exception):
    """The caller is not a signed-in owner of either project (403)."""


def _positions(db: Session, clause: ContractClause) -> dict[str, dict]:
    """Each side's current text and its last stated reason."""
    out = {s: {"text": clause.text, "why": ""} for s in ("from", "to")}
    rows = db.scalars(select(ContractTurn).where(
        ContractTurn.clause_id == clause.id).order_by(ContractTurn.id)).all()
    for t in rows:
        if t.side not in out:  # a person's turn (GRPH-3672)
            continue
        if t.verb in ("propose", "counter") and t.text:
            out[t.side]["text"] = t.text
        if (t.reason or "").strip():
            out[t.side]["why"] = t.reason.strip()
    return out


def clause_rounds(db: Session, clause_id: int) -> int:
    """Stored turns on a clause that are not acceptances, since a person last answered it in
    their own words (which gives it a fresh ROUNDS_LIMIT)."""
    rows = db.scalars(select(ContractTurn).where(
        ContractTurn.clause_id == clause_id).order_by(ContractTurn.id)).all()
    last = max((t.id for t in rows if t.verb == "answer"), default=0)
    return len([t for t in rows if t.id > last and t.verb not in ("accept", "pick", "answer")])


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


def _resume(db: Session, neg: ContractNegotiation, now) -> None:
    """Set the negotiation's state after a person changed a clause, as `take_turn` does."""
    from app.services import contract_signing
    from app.services import negotiations as ng

    rows = ng.clauses(db, neg.id)
    kept = [c for c in rows if c.state != "dropped"]
    live = [c for c in kept if c.state != "needs_person"]
    stopped = len(live) != len(kept)
    agent_turns = [t for t in ng.turns(db, neg.id) if t.side in ng.SIDES]
    next_side = neg.turn_side or (ng._other(agent_turns[-1].side) if agent_turns else "from")
    if stopped and all(c.state == "agreed" for c in live):
        neg.state, neg.turn_side = "needs_person", None
    elif not stopped and kept and all(c.state == "agreed" for c in kept):
        neg.state, neg.turn_side = "ready_to_sign", None
    elif ng.side_turn_count(db, neg.id, next_side) >= SIDE_TURN_LIMIT:
        neg.state, neg.turn_side = "needs_person", None
    else:
        neg.state, neg.turn_side = "running", next_side
    neg.updated_at = now
    contract_signing.clear(db, neg, "a clause changed")


def find_question(db: Session, neg: ContractNegotiation, clause_id: int) -> Item:
    item = question_for(db, neg, clause_id)
    if item is None:
        raise Validation(f"clause {clause_id} has no open question")
    return item


def _open_agent_failed(db: Session, neg: ContractNegotiation) -> Item | None:
    """The open failed-turn question for the negotiation, or None."""
    link = db.get(ProjectLink, neg.link_id)
    if link is None:
        return None
    for it in _clause_questions(db, [link.from_project_id]):
        info = (it.decision or {}).get("negotiation")
        if isinstance(info, dict) and info.get("id") == neg.id \
                and info.get("cause") == "agent_failed" \
                and info.get("clause_id") is None:
            return it
    return None


def close_agent_failed(db: Session, neg_id: str, *, reason: str,
                       side: str | None = None, round: int | None = None,
                       defer=None) -> int:
    """Close open failed-turn questions when the negotiation stopped or a turn was stored.

    A decision wait cannot go to `done` without a stored answer (P75 D7), so this records
    a system close as that answer, then completes through `items.update_item`. The close
    is not a person's `Try again`: `failures_on_turn` ignores it. `update_item` commits.

    `defer` schedules the judge and the lesson extractor that `done` triggers. A request
    handler must pass one: inline, the caller times out on a close that was recorded
    (GRPH-3080).
    """
    from app.services import items as items_svc
    from app.services import negotiations as ng

    neg = db.get(ContractNegotiation, neg_id)
    if neg is None:
        return 0
    link = db.get(ProjectLink, neg.link_id)
    if link is None:
        return 0
    now = ng._now()
    closed = 0
    for it in _clause_questions(db, [link.from_project_id]):
        info = (it.decision or {}).get("negotiation")
        if not isinstance(info, dict) or info.get("id") != neg.id \
                or info.get("cause") != "agent_failed" or info.get("clause_id") is not None:
            continue
        if side is not None and info.get("side") != side:
            continue
        if round is not None and info.get("round") != round:
            continue
        ts = int(now.timestamp())
        new_info = {**info, "closed": {"reason": reason, "at": ts}}
        # P75 D7: update_item refuses `done` on a decision wait with no stored answer.
        answer_doc = {"choice": "", "text": reason, "by": {"system": "negotiation"},
                      "at": ts, "at_iso": now.isoformat(), "closed": True}
        it.decision = {**(it.decision or {}), "negotiation": new_info, "answer": answer_doc}
        db.flush()
        items_svc.update_item(db, it.id, defer=defer, status="done", blocker="")
        db.flush()
        closed += 1
    return closed


def answer(db: Session, *, user, neg_id: str, clause_id: int | None = None,
           option: str | None = None, text: str | None = None,
           accept_ruling: int | None = None, turn_on: dict | None = None,
           defer=None) -> dict:
    """A person answers the question on a clause, or the failed-turn question with no clause.
    One transaction; a refusal stores nothing.

    `option` is one of the question's options (or `from` / `to`), `text` is their own words;
    `accept_ruling` is the arbiter's recommendation, taken as its option or text.
    `turn_on` is `{direction, action}`: the clause's action, turned on as `PUT .../actions`
    does it. With no `clause_id`, `option` is `Try again` on the failed-turn question.
    Raises NotOwner (403) when the caller cannot answer, PermissionError (403) when they
    cannot turn that action on, Validation (422) or NotFound.
    """
    from app.errors import NotFound
    from app.services import contract_signing, events as events_svc
    from app.services import items as items_svc
    from app.services import negotiations as ng
    from app.services import project_links as pl
    from app.services import rulings as rulings_svc

    user_id = getattr(user, "id", None)
    try:
        neg = contract_signing._lock(db, neg_id)
        link = db.get(ProjectLink, neg.link_id)
        owned = contract_signing._owned(db, user_id, link)
        if not owned:
            raise NotOwner("only a signed-in owner of a linked project can answer a clause")
        if clause_id is None:
            item = _open_agent_failed(db, neg)
            if item is None:
                raise Validation("this negotiation has no open failed-turn question")
            if accept_ruling is not None or turn_on:
                raise Validation("Try again takes no recommendation or link action")
            option, text = (option or "").strip(), (text or "").strip()
            if text or not option:
                raise Validation("answer the failed-turn question with option 'Try again'")
            options = list((item.decision or {}).get("options") or [])
            if options and option not in options:
                raise Validation(f"{option!r} is not one of the options")
            now = ng._now()
            name = getattr(user, "name", "") or ""
            key = item.key
            answer_doc = {"choice": option, "text": "", "by": {"user": name or user_id},
                          "at": int(now.timestamp()), "at_iso": now.isoformat()}
            item.decision = {**(item.decision or {}), "answer": answer_doc}
            rulings_svc.settle(db, item, answer_doc, accepted=None, agent=None,
                               says_same=None)
            db.flush()
            items_svc.update_item(db, item.id, defer=defer, status="done", blocker="")
            db.flush()
            db.commit()
            return {"negotiation_id": neg.id, "clause_id": None, "settled": False,
                    "clause_state": None, "state": neg.state, "turn_side": neg.turn_side,
                    "question": key, "answered_by": user_id, "picks": []}
        clause = db.get(ContractClause, clause_id)
        if clause is None or clause.negotiation_id != neg.id:
            raise NotFound(f"clause {clause_id} is not in this negotiation")
        item = find_question(db, neg, clause_id)
        if clause.state != "needs_person":
            raise Validation(f"clause {clause_id} is {clause.state}, not waiting for a person")
        options = list(item.decision.get("options") or [])
        accepted = None
        if accept_ruling is not None:
            accepted = rulings_svc.accept_target(db, item, accept_ruling, agent=None)
            option, text = accepted.option or None, accepted.text or None
        option, text = (option or "").strip(), (text or "").strip()
        if bool(option) == bool(text):
            raise Validation("answer with one of the options, or with words of your own")
        chosen = None
        if option:
            if option in ("from", "to"):
                chosen = option
            elif option in options:
                chosen = ("from", "to")[options.index(option)]
            else:
                raise Validation(f"{option!r} is not one of the options")
        if turn_on:
            info = item.decision["negotiation"]
            action = info.get("action")
            direction = turn_on.get("direction")
            if not action or turn_on.get("action") != action:
                raise Validation("the question is not about that action")
            if direction not in pl.DIRECTIONS:
                raise Validation("direction must be forward or back")
            current = list(getattr(link, f"{direction}_actions") or [])
            try:
                added, removed = pl.change_actions(
                    db, link, user_id=user_id, direction=direction,
                    actions=current if action in current else [*current, action])
            except ValueError as e:
                raise Validation(str(e)) from e
            if added or removed:
                events_svc.record_project_link(
                    db, link, surface="rest", user=user, action="change_link_actions",
                    project_ids=(link.from_project_id, link.to_project_id),
                    extra={"changed_by_user_id": user_id, "direction": direction,
                           "turned_on": added, "turned_off": removed,
                           "via": "negotiation_answer"})
        now = ng._now()
        neg.rounds += 1
        info = item.decision["negotiation"]
        closed = False
        if text:
            shown, verb, closed = text, "answer", True
            clause.state, clause.accepted_by = "open", []
        else:
            shown = _positions(db, clause)[chosen]["text"]
            mine = {"from" if p == link.from_project_id else "to" for p in owned}
            verb = "pick"
            if len(mine) == 2 or chosen not in mine:
                clause.text, clause.written_by_side = shown, chosen
                clause.state, clause.accepted_by = "agreed", ["from", "to"]
                closed = True
        db.add(ContractTurn(
            negotiation_id=neg.id, clause_id=clause.id, round=neg.rounds, side="person",
            agent_id=f"user:{user_id}", verb=verb, text=shown, reason="", created_at=now))
        name = getattr(user, "name", "") or ""
        record = {"user_id": user_id, "user": name, "verb": verb, "text": shown,
                  "chosen_side": chosen, "at": int(now.timestamp())}
        if closed:
            answer_doc = {"choice": option, "text": text, "by": {"user": name or user_id},
                          "at": int(now.timestamp()), "negotiation": record}
            if accepted is not None:
                answer_doc["recommendation"] = {"id": accepted.id,
                                                "question_version": accepted.question_version}
            item.decision = {**item.decision, "answer": answer_doc}
            rulings_svc.settle(db, item, answer_doc, accepted=accepted, agent=None,
                               says_same=None)
            db.flush()
            items_svc.update_item(db, item.id, defer=defer, status="done", blocker="")
        else:
            picks = [p for p in (info.get("picks") or []) if p.get("user_id") != user_id]
            info = {**info, "picks": [*picks, record]}
            item.decision = {**item.decision, "negotiation": info}
            item.description = (item.description or "").split("\n\nAnswered so far:")[0] + (
                "\n\nAnswered so far:\n" + "\n".join(
                    f"- {p['user'] or p['user_id']} chose the {p['chosen_side']} side's text: "
                    f"{p['text']}" for p in info["picks"]))
        db.flush()
        _resume(db, neg, now)
        db.commit()
    except Exception:
        db.rollback()
        raise
    return {"negotiation_id": neg.id, "clause_id": clause_id, "settled": clause.state == "agreed",
            "clause_state": clause.state, "state": neg.state, "turn_side": neg.turn_side,
            "question": item.key, "answered_by": user_id, "picks": info.get("picks", [])}
