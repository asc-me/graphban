"""Contract negotiation between the two sides of a project link (GRPH-P174).

Stores a negotiation, its clauses and one turn row per answer, and decides who may take a
turn. No agent, key or page yet. Sides are `from` and `to`, the link's two directions.

Rules:
- `take_turn` saves a side's answers and any new clauses in one transaction, then passes the
  turn. The negotiation row is locked first, so two turns sent together store one.
- A turn from the side whose turn it isn't is refused, as is one that leaves a clause waiting
  for that side unanswered, or refuses without a reason. Refused turns store nothing.
- A clause is agreed when both sides accepted the same text. Writing text counts as
  accepting it; countering an agreed clause opens it again.
- When every kept clause is agreed the state is `ready_to_sign`.
- Removing the link stops an open negotiation and keeps its rows (`stop_for_link`).
- `rounds` counts stored turns, for the limits a later ticket sets.
- A live link whose "agree a contract" choice is on gets a negotiation (`begin_for_link`). It
  is `waiting_for_work` until `shared_work.find` lists something, then `running` with the
  linking (`from`) side first. A contract already on the link becomes the first clauses,
  already agreed, so only changes are discussed (GRPH-3669). `recheck_project` is the one
  hook the ticket, PRD, dependency and PRD-join writers call.
"""
# area: core
from __future__ import annotations

import logging
import re
import uuid
from datetime import datetime, timezone

from sqlalchemy import or_, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.errors import NotFound, Validation
from app.models import ApiKey, ContractClause, ContractNegotiation, ContractTurn, ProjectLink

SIDES = ("from", "to")
VERBS = ("propose", "accept", "counter", "refuse")
OPEN_STATES = ("waiting_for_work", "running", "needs_person", "ready_to_sign")
TURN_STATES = ("waiting_for_work", "running")


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _other(side: str) -> str:
    return "to" if side == "from" else "from"


def _check_side(side: str) -> None:
    if side not in SIDES:
        raise Validation("side must be 'from' or 'to'")


def open_negotiation(db: Session, link_id: str) -> ContractNegotiation | None:
    return db.scalar(select(ContractNegotiation).where(
        ContractNegotiation.link_id == link_id,
        ContractNegotiation.state.in_(OPEN_STATES)))


def start(db: Session, *, link_id: str, first_side: str = "from",
          base_contract_version: str = "") -> ContractNegotiation:
    """Open a negotiation on a live link. A link has at most one open."""
    _check_side(first_side)
    link = db.get(ProjectLink, link_id)
    if link is None or link.removed_at is not None:
        raise NotFound(f"no live link {link_id}")
    if open_negotiation(db, link_id) is not None:
        raise Validation("this link already has an open negotiation")
    neg = ContractNegotiation(
        id=f"neg_{uuid.uuid4().hex[:12]}", link_id=link_id,
        base_contract_version=base_contract_version, state="waiting_for_work",
        turn_side=first_side, created_at=_now(), updated_at=_now())
    db.add(neg)
    try:
        db.commit()
    except IntegrityError:
        db.rollback()
        raise Validation("this link already has an open negotiation") from None
    return neg


_BULLET = re.compile(r"(?:[-*+]|\d+[.)])\s+(.*)")


def contract_rules(body: str) -> list[str]:
    """The rules of a contract text: its list items, else its paragraphs. Headings are not rules."""
    bullets: list[list[str]] = []
    paragraphs: list[str] = []
    for block in re.split(r"\n\s*\n", body or ""):
        para: list[str] = []
        in_list = any(_BULLET.match(ln.strip()) for ln in block.splitlines())
        for line in (ln.strip() for ln in block.splitlines()):
            if not line or line.startswith("#"):
                continue
            m = _BULLET.match(line)
            if m:
                bullets.append([m.group(1).strip()])
            elif bullets and in_list:
                bullets[-1].append(line)
            else:
                para.append(line)
        if para:
            paragraphs.append(" ".join(para))
    rules = [" ".join(b) for b in bullets]
    return rules or paragraphs


def _seed_from_contract(db: Session, neg: ContractNegotiation, link: ProjectLink) -> None:
    from app.services import documents as documents_svc
    from app.services import project_links as links_svc

    doc = links_svc.load_contract(db, link, missing="soft")
    if doc is None:
        return
    neg.base_contract_version = str(doc.version)
    for position, text in enumerate(contract_rules(documents_svc.body_text(doc)), start=1):
        db.add(ContractClause(
            negotiation_id=neg.id, position=position, text=text, written_by_side="to",
            state="agreed", accepted_by=list(SIDES)))


def begin_for_link(db: Session, link: ProjectLink) -> ContractNegotiation | None:
    """The link's open negotiation, made if it has none. None when the link is not live or
    its contract choice is off. Commits only when it makes one."""
    if link.removed_at is not None or not link.is_live or not link.agree_contract:
        return None
    neg = open_negotiation(db, link.id)
    if neg is not None:
        return neg
    try:
        neg = ContractNegotiation(
            id=f"neg_{uuid.uuid4().hex[:12]}", link_id=link.id, state="waiting_for_work",
            turn_side="from", created_at=_now(), updated_at=_now())
        db.add(neg)
        db.flush()
        _seed_from_contract(db, neg, link)
        db.commit()
    except IntegrityError:
        db.rollback()
        return open_negotiation(db, link.id)
    return neg


def check_link(db: Session, link: ProjectLink) -> ContractNegotiation | None:
    """Begin the link's negotiation if needed, and move a waiting one to running when there
    is shared work. The linking side goes first."""
    neg = begin_for_link(db, link)
    if neg is None or neg.state != "waiting_for_work":
        return neg
    from app.services import shared_work

    if shared_work.find(db, link):
        neg.state, neg.turn_side, neg.updated_at = "running", "from", _now()
        db.commit()
    return neg


def recheck_project(db: Session, project_id: str) -> None:
    """Called after a ticket or PRD is made or its text changes, or a dependency or PRD join
    is made. One query for a project with no live link that agrees a contract. Never raises:
    the write it follows is already committed."""
    try:
        links = list(db.scalars(select(ProjectLink).where(
            ProjectLink.removed_at.is_(None), ProjectLink.consent == "live",
            ProjectLink.agree_contract.is_(True),
            or_(ProjectLink.from_project_id == project_id,
                ProjectLink.to_project_id == project_id))))
        for link in links:
            check_link(db, link)
    except Exception:  # noqa: BLE001 - a hook must not fail the write it follows
        db.rollback()
        logging.getLogger(__name__).exception("negotiation recheck failed for %s", project_id)


def clauses(db: Session, negotiation_id: str) -> list[ContractClause]:
    return list(db.scalars(select(ContractClause).where(
        ContractClause.negotiation_id == negotiation_id).order_by(ContractClause.position)))


def turns(db: Session, negotiation_id: str) -> list[ContractTurn]:
    return list(db.scalars(select(ContractTurn).where(
        ContractTurn.negotiation_id == negotiation_id).order_by(ContractTurn.id)))


def side_turn_count(db: Session, negotiation_id: str, side: str) -> int:
    """Turns a side took since a person last answered in their own words: that answer gives
    the negotiation a fresh turn allowance (GRPH-3672)."""
    rows = turns(db, negotiation_id)
    last = max((t.id for t in rows if t.verb == "answer"), default=0)
    return len({t.round for t in rows if t.id > last and t.side == side})


def waiting_for(clause: ContractClause, side: str) -> bool:
    """An open clause whose current text this side has not accepted."""
    return clause.state == "open" and side not in (clause.accepted_by or [])


def take_turn(db: Session, *, negotiation_id: str, side: str,
              answers: list[dict] | None = None, new_clauses: list[str] | None = None,
              agent_id: str | None = None, defer=None) -> ContractNegotiation:
    """Store one side's turn and pass it. Raises before writing anything if it is refused.

    `answers`: {clause_id, verb: accept|counter|refuse, text?, reason?}.
    `new_clauses`: texts written by this side (verb `propose`).
    """
    _check_side(side)
    answers = answers or []
    new_clauses = [t for t in (new_clauses or [])]
    try:
        neg = db.get(ContractNegotiation, negotiation_id, with_for_update=True)
        if neg is None:
            raise NotFound(f"no negotiation {negotiation_id}")
        db.refresh(neg)  # a lock taken after a stale load must read the winner's row
        if neg.state not in TURN_STATES:
            raise Validation(f"the negotiation is {neg.state}; no turn can be taken")
        if neg.turn_side != side:
            raise Validation(f"it is not the {side} side's turn")
        from app.services import negotiation_questions as nq

        link = db.get(ProjectLink, neg.link_id)
        rows = {c.id: c for c in clauses(db, neg.id)}
        by_id: dict[int, dict] = {}
        found: dict[int, tuple[str, dict]] = {}  # clause -> (cause, detail) for a question
        kept_before = sum(1 for c in rows.values() if c.state != "dropped")
        side_turns = side_turn_count(db, neg.id, side)
        if side_turns >= nq.SIDE_TURN_LIMIT:
            raise Validation(
                f"the {side} side has taken {nq.SIDE_TURN_LIMIT} turns; no further turn")
        if new_clauses and kept_before + len(new_clauses) > nq.CLAUSE_LIMIT:
            raise Validation(
                f"a negotiation keeps at most {nq.CLAUSE_LIMIT} clauses")
        for a in answers:
            cid = a.get("clause_id")
            if cid not in rows:
                raise Validation(f"clause {cid} is not in this negotiation")
            if cid in by_id:
                raise Validation(f"clause {cid} is answered twice")
            verb = a.get("verb")
            if verb not in ("accept", "counter", "refuse"):
                raise Validation("an answer's verb is accept, counter or refuse")
            clause = rows[cid]
            if clause.state in ("dropped", "needs_person"):
                raise Validation(f"clause {cid} is {clause.state}")
            if verb == "accept" and not waiting_for(clause, side):
                raise Validation(f"clause {cid} is not waiting for the {side} side")
            if verb == "counter" and not (a.get("text") or "").strip():
                raise Validation("a counter needs text")
            if verb == "refuse" and not (a.get("reason") or "").strip():
                raise Validation("a refusal needs a reason")
            if a.get("needs_action") or a.get("contradicts_prd"):
                if a.get("needs_action") and a.get("contradicts_prd"):
                    raise Validation("a clause needs an action or contradicts a PRD, not both")
                if verb != "refuse":
                    raise Validation("needs_action and contradicts_prd go on a refusal")
                if a.get("needs_action"):
                    found[cid] = ("action_off", {"action": nq.check_action(
                        link, a["needs_action"])})
                else:
                    found[cid] = ("prd_conflict", {"prd": nq.check_prd(
                        db, side_project(link, side), a["contradicts_prd"])})
            by_id[cid] = a
        unanswered = [c.id for c in rows.values() if waiting_for(c, side) and c.id not in by_id]
        if unanswered:
            raise Validation(f"clauses waiting for the {side} side are unanswered: {unanswered}")
        if any(not (t or "").strip() for t in new_clauses):
            raise Validation("a new clause needs text")
        if not by_id and not new_clauses:
            raise Validation("a turn answers a clause or adds one")

        neg.rounds += 1
        now = _now()
        for cid, a in by_id.items():
            clause, verb = rows[cid], a["verb"]
            text = (a.get("text") or "").strip()
            if verb == "accept":
                clause.accepted_by = sorted({*(clause.accepted_by or []), side})
                if set(clause.accepted_by) >= set(SIDES):
                    clause.state = "agreed"
                text = clause.text
            elif verb == "counter":
                clause.text, clause.written_by_side = text, side
                clause.accepted_by = [side]
                clause.state = "open"
            else:
                clause.state = "needs_person"
            db.add(ContractTurn(
                negotiation_id=neg.id, clause_id=clause.id, round=neg.rounds, side=side,
                agent_id=agent_id, verb=verb, text=text,
                reason=(a.get("reason") or "").strip(), created_at=now))
        position = max((c.position for c in rows.values()), default=0)
        for t in new_clauses:
            position += 1
            clause = ContractClause(
                negotiation_id=neg.id, position=position, text=t.strip(),
                written_by_side=side, state="open", accepted_by=[side])
            db.add(clause)
            db.flush()
            rows[clause.id] = clause
            db.add(ContractTurn(
                negotiation_id=neg.id, clause_id=clause.id, round=neg.rounds, side=side,
                agent_id=agent_id, verb="propose", text=clause.text, reason="", created_at=now))

        db.flush()
        for cid, a in by_id.items():
            if rows[cid].state == "needs_person":
                found.setdefault(cid, ("refused", {}))
            elif (rows[cid].state == "open" and a["verb"] == "counter"
                  and nq.clause_rounds(db, cid) >= 2 * nq.ROUNDS_LIMIT):
                rows[cid].state = "needs_person"
                found[cid] = ("rounds", {"n": nq.ROUNDS_LIMIT})
        kept = [c for c in rows.values() if c.state != "dropped"]
        for cause, crossed, n in (
                ("clause_limit", kept_before < nq.CLAUSE_LIMIT <= len(kept), nq.CLAUSE_LIMIT),
                ("turn_limit", side_turns + 1 == nq.SIDE_TURN_LIMIT, nq.SIDE_TURN_LIMIT)):
            first = next((c for c in sorted(kept, key=lambda c: c.position)
                          if c.state == "open"), None)
            if crossed and first is not None:
                first.state = "needs_person"
                found[first.id] = (cause, {"n": n})
        for cid, (cause, detail) in found.items():
            nq.ask(db, neg, rows[cid], cause=cause, agent_id=agent_id, **detail)
        live = [c for c in kept if c.state != "needs_person"]
        stopped = len(live) != len(kept)
        next_side = _other(side)
        next_turns = side_turn_count(db, neg.id, next_side)
        if stopped and all(c.state == "agreed" for c in live):
            # Nothing else can move: only a person can.
            neg.state, neg.turn_side = "needs_person", None
        elif not stopped and kept and all(c.state == "agreed" for c in kept):
            neg.state, neg.turn_side = "ready_to_sign", None
        elif next_turns >= nq.SIDE_TURN_LIMIT:
            # The side whose turn it would be has used its 12; nothing else can move.
            neg.state, neg.turn_side = "needs_person", None
        else:
            neg.state, neg.turn_side = "running", next_side
        neg.updated_at = now
        # A change to any clause clears the signatures in this same transaction (GRPH-3673).
        from app.services import contract_signing

        contract_signing.clear(db, neg, "a clause changed")
        # A turn stored by a still-running agent settles the failed-turn question it left open.
        nq.close_agent_failed(db, neg.id, reason="the turn was taken", side=side,
                              round=neg.rounds - 1, defer=defer)
        db.commit()
    except Exception:
        db.rollback()
        raise
    run_pending(db, negotiation_id)
    return db.get(ContractNegotiation, negotiation_id)


def stop_for_link(db: Session, link_id: str, *, reason: str = "link removed",
                  defer=None) -> bool:
    """Stop the link's open negotiation, keeping its rows. Commits with the caller."""
    neg = open_negotiation(db, link_id)
    if neg is None:
        return False
    neg.state, neg.turn_side = "stopped", None
    neg.stopped_at = neg.updated_at = _now()
    neg.stop_reason = reason
    from app.services import negotiation_questions as nq

    nq.close_agent_failed(db, neg.id, reason="the negotiation stopped", defer=defer)
    return True


# ── The negotiation key (GRPH-3670) ────────────────────────────────────────────────────

#: How long a negotiation key lasts if its turn is not taken.
KEY_MINUTES = 20


def side_project(link: ProjectLink, side: str) -> str:
    """The project a side speaks for: `from` is the link's from project."""
    _check_side(side)
    return link.from_project_id if side == "from" else link.to_project_id


def mint_key(db: Session, *, negotiation_id: str, side: str, user_id: str,
             commit: bool = True) -> tuple[ApiKey, str]:
    """Mint the key one side's agent takes its turn with. Returns `(row, plaintext)`.

    Bound to this negotiation, this side and the round it is in. It reads as an ordinary
    read key of the side's own project (and across the link only what the link's action list
    allows), and its only write is `take_turn`. It carries no `gate` scope and no fleet role.
    Refused unless it is that side's turn on an open negotiation.
    """
    from datetime import timedelta

    from app.security.apikey import generate_api_key

    _check_side(side)
    neg = db.get(ContractNegotiation, negotiation_id)
    if neg is None:
        raise NotFound(f"no negotiation {negotiation_id}")
    if neg.state not in TURN_STATES or neg.turn_side != side:
        raise Validation(f"it is not the {side} side's turn")
    link = db.get(ProjectLink, neg.link_id)
    if link is None or link.removed_at is not None:
        raise NotFound(f"no live link {neg.link_id}")
    row, plaintext = generate_api_key(
        db, user_id, f"negotiation {neg.id} {side}", ["read", "write"],
        side_project(link, side), None, origin="negotiation", roles=[], commit=False)
    row.expires_at = _now() + timedelta(minutes=KEY_MINUTES)
    row.negotiation_id, row.negotiation_side = neg.id, side
    row.negotiation_round = neg.rounds
    if commit:
        db.commit()
        db.refresh(row)
    else:
        db.flush()
    return row, plaintext


def _not_running(db: Session, neg: ContractNegotiation) -> dict | None:
    """Why no agent is running on the negotiation, in words (GRPH-3675); None when one is."""
    from app.services import negotiation_starts

    why = negotiation_starts.why_not_running(db, neg)
    return None if why is None else {"reason": why["reason"], "text": why["text"],
                                     "resume_at": why["resume_at"]}


def view(db: Session, *, negotiation_id: str, side: str) -> dict:
    """What a side reads before its turn: the clauses with their turns, which wait for
    `side`, the shared work, the action list for `side`, and the contract it started from."""
    from app.models import Item, Link
    from app.security import authz
    from app.services import project_links

    _check_side(side)
    neg = db.get(ContractNegotiation, negotiation_id)
    if neg is None:
        raise NotFound(f"no negotiation {negotiation_id}")
    link = db.get(ProjectLink, neg.link_id)
    if link is None:
        raise NotFound(f"no link {neg.link_id}")
    all_turns = turns(db, neg.id)
    by_clause: dict[int, list[dict]] = {}
    for t in all_turns:
        by_clause.setdefault(t.clause_id, []).append({
            "round": t.round, "side": t.side, "verb": t.verb, "text": t.text,
            "reason": t.reason,
            **({"from_a_person": True, "by": t.agent_id} if t.side == "person" else {})})
    rows = clauses(db, neg.id)
    mine, theirs = side_project(link, side), side_project(link, _other(side))
    # The other project's ticket text is only read when the link's action list allows it,
    # the same check get_item_details goes through; otherwise the id alone is given.
    via = authz.link_side(db, mine, theirs)
    may_read = via is not None and "read_tickets" in authz.side_actions(*via)
    ours = {i for i in db.scalars(select(Item.id).where(Item.project_id == mine))}
    others = {i: (t, s) for i, t, s in db.execute(
        select(Item.id, Item.title, Item.status).where(Item.project_id == theirs))}
    shared = []
    for lk in db.scalars(select(Link).where(Link.project_id.in_([mine, theirs]))):
        for near, far in ((lk.a, lk.b), (lk.b, lk.a)):
            if near in ours and far in others:
                entry = {"item": near, "other_item": far, "type": lk.type}
                if may_read:
                    entry["other_title"], entry["other_status"] = others[far]
                shared.append(entry)
    actions = link.forward_actions if side == "from" else link.back_actions
    base = project_links.load_contract(db, link, missing="soft")
    return {
        "id": neg.id, "link_id": link.id, "side": side, "state": neg.state,
        "turn_side": neg.turn_side, "your_turn": neg.turn_side == side,
        "rounds": neg.rounds,
        "your_project": mine, "other_project": theirs,
        "clauses": [{
            "id": c.id, "position": c.position, "text": c.text, "state": c.state,
            "written_by_side": c.written_by_side, "accepted_by": list(c.accepted_by or []),
            "waiting_for_you": waiting_for(c, side),
            "turns": by_clause.get(c.id, [])} for c in rows],
        "waiting_for_you": [c.id for c in rows if waiting_for(c, side)],
        "shared_work": shared,
        "link_actions": list(actions or []),
        "starting_contract": (None if base is None else {
            "id": base.id, "version": base.version,
            "body": project_links._documents().body_text(base)}),
        "base_contract_version": neg.base_contract_version,
        "not_running": _not_running(db, neg),
        # What a person said on a clause, as an instruction to both sides (GRPH-3672).
        "from_a_person": [{"clause_id": t.clause_id, "verb": t.verb, "text": t.text,
                           "by": t.agent_id} for t in all_turns if t.side == "person"],
    }


_NO_AGENT = ("no_model", "no_machine", "out_of_quota", "signed_out")


def _page_state(link: ProjectLink, neg: ContractNegotiation | None, contract,
                why: dict | None) -> str:
    if link.removed_at is not None:
        return "removed"
    if link.consent == "declined":
        return "declined"
    if link.consent == "requested":
        return "waiting_for_owner"
    if neg is None or neg.state == "stopped":
        return "in_force" if contract is not None else "linked_no_contract"
    if neg.state == "signed":
        return "in_force"
    if neg.state == "waiting_for_work":
        return "nothing_to_agree"
    if neg.state == "needs_person":
        return "needs_person"
    if neg.state == "ready_to_sign":
        return "ready_to_sign"
    if why is not None and why["reason"] in _NO_AGENT:
        return why["reason"]
    return "negotiating"


_NOW_LINE = {
    "waiting_for_owner": "Waiting for the other project's owner to answer the request",
    "nothing_to_agree": "Nothing to agree yet: the projects share no work",
    "negotiating": "The two agents are agreeing the contract",
    "needs_person": "The agents could not agree; a question is waiting in Triage",
    "ready_to_sign": "The agents agree. The contract is ready to sign",
    "in_force": "The contract is in force",
    "linked_no_contract": "Linked, with no contract to agree",
    "removed": "This link was removed",
    "declined": "The request was declined",
}


def link_page(db: Session, link: ProjectLink) -> dict:
    """Everything the link's page shows (GRPH-3678): both ends, the steps, the two agents,
    the clauses with their turns, the signatures, why nothing is running and the contract in
    force. Text comes only from the link and its negotiation, never the projects' tickets."""
    from app.models import NegotiationStart, Project, User
    from app.services import contract_signing, negotiation_starts, project_links

    def end(pid: str) -> dict:
        p = db.get(Project, pid)
        return {"id": pid, "name": p.name if p else pid, "tag": p.tag if p else "",
                "accent": p.accent if p else "#c6f24e"}

    neg = db.scalar(select(ContractNegotiation).where(
        ContractNegotiation.link_id == link.id).order_by(
        ContractNegotiation.created_at.desc(), ContractNegotiation.id.desc()).limit(1))
    contract = project_links.load_contract(db, link, missing="soft")
    why = _not_running(db, neg) if neg is not None and neg.state not in (
        "signed", "stopped") else None
    state = _page_state(link, neg, contract, why)
    body = project_links.as_dict(link)

    clause_rows: list[dict] = []
    agents: list[dict] = []
    signatures: list[dict] = []
    if neg is not None:
        by_clause: dict[int, list[dict]] = {}
        for t in turns(db, neg.id):
            by_clause.setdefault(t.clause_id, []).append({
                "id": t.id, "round": t.round, "side": t.side, "verb": t.verb,
                "text": t.text, "reason": t.reason,
                "at": t.created_at.isoformat() if t.created_at else None})
        from app.services import negotiation_questions as nq

        def needed(c) -> str | None:
            if c.state != "needs_person":
                return None
            q = nq.question_for(db, neg, c.id)
            info = (q.decision or {}).get("negotiation") if q is not None else None
            return info.get("action") if isinstance(info, dict) else None

        clause_rows = [{
            "id": c.id, "position": c.position, "text": c.text, "state": c.state,
            "accepted_by": list(c.accepted_by or []), "turns": by_clause.get(c.id, []),
            "needed_action": needed(c)}
            for c in clauses(db, neg.id) if c.state != "dropped"]
        read = contract_signing.read(db, neg.id)
        names = {u.id: u.name for u in db.scalars(select(User).where(
            User.id.in_([s["user_id"] for s in read["signatures"]] or [""])))}
        signatures = [{"project_id": s["project_id"], "signed_at": s["signed_at"],
                       "by": names.get(s["user_id"], "an owner")} for s in read["signatures"]]
        open_start = (negotiation_starts.open_start(db, neg)
                      if neg.state == "running" else None)
        for side in ("from", "to"):
            mine = open_start if open_start is not None and open_start.side == side else None
            model = (mine.model if mine is not None else "")
            if not model:
                last = db.scalars(select(NegotiationStart).where(
                    NegotiationStart.negotiation_id == neg.id,
                    NegotiationStart.side == side).order_by(
                    NegotiationStart.started_at.desc()).limit(1)).first()
                model = last.model if last is not None else ""
            if mine is not None:
                other = end(side_project(link, _other(side)))["tag"]
                doing = ("Writing" if side_turn_count(db, neg.id, side) else
                         f"Reading {other}'s tickets")
            elif neg.state == "running" and neg.turn_side == side:
                doing = "Waiting for its turn to start"
            else:
                doing = "Waiting for its turn"
            agents.append({"side": side, "project_id": side_project(link, side),
                           "model": model, "machine": mine.machine if mine else "",
                           "doing": doing,
                           "its_turn": neg.state == "running" and neg.turn_side == side})
    else:
        for side in ("from", "to"):
            agents.append({"side": side, "project_id": side_project(link, side), "model": "",
                           "machine": "", "doing": "Waiting for its turn", "its_turn": False})

    has_contract = state not in ("waiting_for_owner", "linked_no_contract", "removed", "declined")
    order = ["linked", "agree", "sign", "in_force"]
    current = {"needs_person": "agree", "negotiating": "agree", "nothing_to_agree": "agree",
               "no_model": "agree", "no_machine": "agree", "out_of_quota": "agree",
               "signed_out": "agree", "ready_to_sign": "sign",
               "in_force": "in_force"}.get(state, "linked")
    labels = {"linked": "Linked", "agree": "Agents agree", "sign": "You sign",
              "in_force": "In force"}
    steps = [{"key": k, "label": labels[k],
              "done": order.index(k) < order.index(current) or (k == "in_force" and
                                                                current == "in_force"),
              "current": k == current} for k in (order if has_contract else order[:1])]
    agreed = sum(1 for c in clause_rows if c["state"] == "agreed")
    return {
        "link": body, "state": state,
        "now": (why["text"] if why is not None and state in _NO_AGENT else _NOW_LINE[state]),
        "from_project": end(link.from_project_id), "to_project": end(link.to_project_id),
        "steps": steps,
        "asked": {"forward_actions": body["forward_actions"], "back_actions": body["back_actions"],
                  "agree_contract": body["agree_contract"]},
        "negotiation": None if neg is None else {
            "id": neg.id, "state": neg.state, "turn_side": neg.turn_side, "rounds": neg.rounds,
            "send_back_note": neg.send_back_note},
        "agents": agents,
        "clauses": clause_rows,
        "clauses_agreed": agreed,
        "signatures": signatures,
        "not_running": why,
        "contract": None if contract is None else {
            "id": contract.id, "version": contract.version,
            "signed": project_links._is_signed(contract, link)},
        "setup_machine": state in ("no_model", "no_machine"),
    }


# --- contract texts sent as proposals (GRPH-3674) ---------------------------------------

def _norm(text: str) -> str:
    return " ".join((text or "").split())


def plan_turn(rows: list[ContractClause], side: str, rules: list[str]) -> tuple[list, list]:
    """Turn the rules of a proposed contract into a turn for `side`, against the kept clauses.

    An unchanged rule stays as it is (a clause waiting for the side is accepted); a changed
    one is a counter; a new one is a proposal; a clause left out is a refusal, which sends it
    to a person as a proposal to remove. Returns (answers, new_clauses); both empty when the
    text changes nothing.
    """
    import difflib

    kept = [c for c in rows if c.state in ("open", "agreed")]
    left = list(rules)
    unmatched: list[ContractClause] = []
    answers: list[dict] = []
    for c in kept:
        hit = next((r for r in left if _norm(r) == _norm(c.text)), None)
        if hit is None:
            unmatched.append(c)
            continue
        left.remove(hit)
        if waiting_for(c, side):
            answers.append({"clause_id": c.id, "verb": "accept"})
    pairs = sorted(
        ((difflib.SequenceMatcher(None, _norm(c.text), _norm(r)).ratio(), c.position, i, c, r)
         for c in unmatched for i, r in enumerate(left)),
        key=lambda t: (-t[0], t[1], t[2]))
    used_c: set[int] = set()
    used_r: set[int] = set()
    for ratio, _pos, i, c, r in pairs:
        if ratio < 0.5 or c.id in used_c or i in used_r:
            continue
        used_c.add(c.id)
        used_r.add(i)
        answers.append({"clause_id": c.id, "verb": "counter", "text": r.strip()})
    for c in unmatched:
        if c.id not in used_c:
            answers.append({
                "clause_id": c.id, "verb": "refuse",
                "reason": "the proposed contract leaves this clause out"})
    new = [r.strip() for i, r in enumerate(left) if i not in used_r]
    changed = [a for a in answers if a["verb"] != "accept"] or new
    if not changed:
        return [], []
    return answers, new


def _rules_of(body: str) -> list[str]:
    return contract_rules(body)


def _proposal_reply(neg: ContractNegotiation, *, sent: bool, queued: bool, reason: str) -> dict:
    return {
        "sent": sent, "queued": queued, "reason": reason,
        "negotiation": None if neg is None else {
            "id": neg.id, "state": neg.state, "turn_side": neg.turn_side},
        "needs_signatures": sent,
    }


def propose(db: Session, link: ProjectLink, *, side: str, body: str,
            agent_id: str | None = None) -> dict:
    """Put a whole contract text into the link's negotiation, as `side`'s proposal.

    Starts a negotiation from the current contract when none is open, even with no shared
    work and even when the link's contract choice is off. It never stores a version: the
    version is written when both owners have signed. Sent on the side's turn, it is a turn;
    sent out of turn it is kept and used at the start of the side's next turn.
    """
    from app.services import project_links as links_svc

    _check_side(side)
    rules = _rules_of(body)
    if not rules:
        raise Validation("the contract has no clauses", hint="write a list or paragraphs")
    neg = open_negotiation(db, link.id)
    if neg is None:
        if link.removed_at is not None:
            raise NotFound(f"no live link {link.id}")
        doc = links_svc.load_contract(db, link, missing="soft")
        if doc is not None:
            from app.services import documents as documents_svc

            if ([_norm(r) for r in contract_rules(documents_svc.body_text(doc))]
                    == [_norm(r) for r in rules]):
                return _proposal_reply(
                    None, sent=False, queued=False,
                    reason="the contract is unchanged; nothing was sent")
        try:
            neg = ContractNegotiation(
                id=f"neg_{uuid.uuid4().hex[:12]}", link_id=link.id, state="waiting_for_work",
                turn_side=side, created_at=_now(), updated_at=_now())
            db.add(neg)
            db.flush()
            _seed_from_contract(db, neg, link)
            db.commit()
        except IntegrityError:
            db.rollback()
            neg = open_negotiation(db, link.id)
            if neg is None:
                raise
    db.refresh(neg)
    if neg.state == "waiting_for_work":
        neg.state, neg.turn_side, neg.updated_at = "running", side, _now()
        db.commit()
    if neg.state in TURN_STATES and neg.turn_side == side:
        answers, new = plan_turn(clauses(db, neg.id), side, rules)
        if not answers and not new:
            return _proposal_reply(
                neg, sent=False, queued=False,
                reason="the negotiation already says this; nothing was sent")
        neg = take_turn(db, negotiation_id=neg.id, side=side, answers=answers,
                        new_clauses=new, agent_id=agent_id)
        return _proposal_reply(
            neg, sent=True, queued=False,
            reason=f"sent to the negotiation {neg.id}; it needs both owners' signatures")
    neg.pending_proposals = [*(neg.pending_proposals or []),
                             {"side": side, "body": body, "at": _now().isoformat()}]
    neg.updated_at = _now()
    db.commit()
    return _proposal_reply(
        neg, sent=True, queued=True,
        reason=(f"kept in the negotiation {neg.id} and used at the start of the {side} "
                "side's next turn; it needs both owners' signatures"))


def run_pending(db: Session, negotiation_id: str) -> None:
    """Use the proposals kept for the side whose turn it now is. Never raises: the turn that
    called it is already stored."""
    try:
        for _ in range(4):
            neg = db.get(ContractNegotiation, negotiation_id)
            if neg is None:
                return
            db.refresh(neg)
            side = neg.turn_side
            held = list(neg.pending_proposals or [])
            mine = [p for p in held if p.get("side") == side]
            if neg.state not in TURN_STATES or side is None or not mine:
                return
            neg.pending_proposals = [p for p in held if p.get("side") != side]
            answers, new = plan_turn(clauses(db, neg.id), side, _rules_of(mine[-1]["body"]))
            db.commit()
            if not answers and not new:
                continue
            try:
                take_turn(db, negotiation_id=negotiation_id, side=side, answers=answers,
                          new_clauses=new)
            except Exception:  # noqa: BLE001 - kept for the next turn, not lost
                db.rollback()
                neg = db.get(ContractNegotiation, negotiation_id)
                neg.pending_proposals = [*(neg.pending_proposals or []), *mine]
                db.commit()
                raise
            return
    except Exception:  # noqa: BLE001
        logging.getLogger(__name__).exception("pending proposal failed for %s", negotiation_id)
