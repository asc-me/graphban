"""The arbiter's recommendation record (GRPH-P153 "Recommendation record", GRPH-3107).

An agent recommends an answer to a decision wait, or declines because the question is a
person's alone. Either is one `Ruling` row on one version of the question. Recording it
changes nothing else: the wait stays open, what waits on it stays blocked, and no claim moves.
The person decides through `answer_wait` (REST or MCP), exactly as before.

- Sources use `waits.SOURCE_KINDS` and resolve through `waits._resolve_source`, the check
  `answer_wait` already applies, so a reference one refuses the other refuses too.
- A recommendation with no source must say that nothing recorded decides the question
  (`nothing_recorded=true`); the person sees `NOTHING_RECORDED`.
- One row per (wait, `question_version`). The version is a digest of the question and its
  options, so editing either makes the earlier row read `out_of_date` and frees a new one.
"""
from __future__ import annotations

import hashlib
import json

from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.models import Agent, Item, Ruling
from app.services import waits as waits_svc

KINDS = ("recommend", "decline")

#: What the person reads on a recommendation that cites nothing.
NOTHING_RECORDED = ("Nothing recorded decides this question: this recommendation is the "
                    "arbiter's own judgement.")


class RulingRefused(ValueError):
    """The recommendation cannot be recorded as sent."""


class SourceRefused(RulingRefused):
    """A source does not resolve, or none is sent without saying nothing recorded decides
    (rule `ruling.sources_resolve`)."""


class AlreadyRecommended(RulingRefused):
    """This version of the question already carries a recommendation (rule `ruling.one_per_version`)."""


class PartyRefused(RulingRefused):
    """The agent asked the question, or built or reviewed the item that waits on it
    (rule `ruling.not_by_a_party`, GRPH-3109)."""


def parties(db: Session, wait: Item) -> set[str]:
    """The agents who may not recommend on `wait`: whoever asked it, and whoever built or
    reviewed the item waiting on it (GRPH-3109).

    The asker is the agent stored as `decision.asked_by` when it was filed, plus, as
    `answer_wait` reads it, the holder or builder of an item that depends on the wait, and the
    agent that filed it through a project link. A wait that carries its own work counts as
    waiting on itself.
    """
    from app.models import Link

    waiting = [wait] + list(db.scalars(select(Item).join(Link, Link.a == Item.id).where(
        Link.type == "dependency", Link.b == wait.id)).all())
    out = {wait.filed_by_agent_id} if wait.filed_by_agent_id else set()
    decision = wait.decision if isinstance(wait.decision, dict) else {}
    if decision.get("asked_by"):
        # The agent that filed it (GRPH-3109). A question filed before this is recorded
        # carries none, and keeps the check on the items waiting on it.
        out.add(str(decision["asked_by"]))
    for it in waiting:
        out |= {who for who in (it.claimed_by, it.built_by, it.reviewed_by,
                                it.review_claimed_by) if who}
    return out


def question_open(db: Session, item_id: str | None) -> bool:
    """Is this decision wait still there and unanswered: not `done`, no recorded answer?"""
    question = db.get(Item, item_id) if item_id else None
    if question is None or question.status == "done":
        return False
    decision = question.decision if isinstance(question.decision, dict) else {}
    return not decision.get("answer")


def _question(item: Item) -> tuple[str, list[str]]:
    d = item.decision if isinstance(item.decision, dict) else {}
    return str(d.get("question") or ""), [str(o) for o in (d.get("options") or [])]


def question_version(item: Item) -> str:
    """A digest of the wait's question and options. Same text, same version."""
    question, options = _question(item)
    raw = json.dumps({"question": question, "options": options}, sort_keys=True)
    return hashlib.sha256(raw.encode()).hexdigest()[:16]


def _model_of(db: Session, agent_id: str) -> str:
    agent = db.get(Agent, agent_id) if agent_id else None
    caps = (agent.capabilities or {}) if agent is not None else {}
    return str(caps.get("model") or "")


def to_dict(row: Ruling, current_version: str | None = None) -> dict:
    out = {
        "id": row.id, "kind": row.kind, "question_version": row.question_version,
        "question": row.question, "options": list(row.options or []),
        "option": row.option, "text": row.text, "reason": row.reason,
        "would_change": row.would_change, "sources": list(row.sources or []),
        "nothing_recorded": row.nothing_recorded, "agent_id": row.agent_id,
        "model": row.model,
        "created_at": row.created_at.isoformat() if row.created_at else None,
    }
    if current_version is not None:
        out["out_of_date"] = row.question_version != current_version
    return out


def for_item(db: Session, item: Item) -> list[dict]:
    """Every recommendation on this wait, oldest first, each saying whether it is out of date."""
    rows = db.scalars(select(Ruling).where(Ruling.item_id == item.id)
                      .order_by(Ruling.id)).all()
    current = question_version(item)
    return [to_dict(r, current) for r in rows]


def recommend(db: Session, wait_id: str, *, agent: str, kind: str = "recommend",
              option: str | None = None, text: str | None = None, reason: str | None = None,
              would_change: str | None = None, sources: list | None = None,
              nothing_recorded: bool = False) -> dict:
    """Record a recommendation (or a decline) on the current version of a decision wait.

    Writes one `Ruling` row and nothing else.
    """
    wait = waits_svc._get(db, wait_id)
    if not waits_svc.is_decision_wait(wait):
        raise RulingRefused(f"{wait.key} is not a decision wait")
    decision = wait.decision if isinstance(wait.decision, dict) else {}
    if wait.status == "done" or decision.get("answer"):
        raise RulingRefused(f"{wait.key} is already answered")
    if agent and agent in parties(db, wait):
        raise PartyRefused(
            f"{agent} asked the question on {wait.key}, or built or reviewed the work waiting "
            "on it, and cannot recommend an answer; another agent must")
    kind = (kind or "recommend").strip().lower()
    if kind not in KINDS:
        raise RulingRefused(f"kind is one of {', '.join(KINDS)}")
    option, text = (option or "").strip(), (text or "").strip()
    reason, would_change = (reason or "").strip(), (would_change or "").strip()
    if not reason:
        raise RulingRefused("a recommendation or a decline needs a `reason`")
    question, options = _question(wait)

    resolved: list[dict] = []
    note = ""
    if kind == "decline":
        if option or text:
            raise RulingRefused("a decline recommends nothing: send no `option` or `text`")
    else:
        if not option and not text:
            raise RulingRefused("a recommendation needs an `option` or `text`")
        if option and options and option not in options:
            raise RulingRefused(f"{option!r} is not one of the options: {', '.join(options)}")
    if sources is not None and not isinstance(sources, list):
        raise RulingRefused("`sources` is a list")
    for src in sources or []:
        try:
            resolved.append(waits_svc._resolve_source(db, src))
        except ValueError as e:
            raise SourceRefused(str(e).replace("an agent answer", "a source")) from e
    if kind == "recommend" and not resolved:
        if not nothing_recorded:
            raise SourceRefused(
                "a recommendation with no source must say that nothing recorded decides the "
                "question (`nothing_recorded: true`)")
        note = NOTHING_RECORDED
    elif nothing_recorded and resolved:
        raise RulingRefused("`nothing_recorded` contradicts the sources sent")

    version = question_version(wait)
    existing = db.scalars(select(Ruling).where(
        Ruling.item_id == wait.id, Ruling.question_version == version)).first()
    if existing is not None:
        raise AlreadyRecommended(
            f"{wait.key} already has a {existing.kind} on this version of the question "
            f"(by {existing.agent_id or 'unknown'}); a new one can be made when the question "
            "or its options change")
    row = Ruling(
        project_id=wait.project_id, item_id=wait.id, question_version=version,
        question=question, options=options, kind=kind, option=option, text=text,
        reason=reason, would_change=would_change, sources=resolved, nothing_recorded=note,
        agent_id=agent or "", model=_model_of(db, agent),
    )
    try:
        with db.begin_nested():
            db.add(row)
            db.flush()
    except IntegrityError as e:
        raise AlreadyRecommended(
            f"{wait.key} already has a recommendation on this version of the question") from e
    db.commit()
    return {"wait": wait.key, "ruling": to_dict(row, version), "rulings": for_item(db, wait)}
