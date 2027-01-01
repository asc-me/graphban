"""Where a ticket sits between spec and learning (GRPH-P144, "Live data read").

Stage is DERIVED for display from fields the tracker already stores. It is never stored
and never written: the tracker's six statuses stay the only state. One function decides
it (`derive_stage`); the board and the Stage Strip both read it, and the frontend never
derives a stage of its own.

Seven stages. No item is placed at Release: tracked projects have no release record, so
the stage exists for the strip to show empty, and nothing here can return it.
"""
# area: fleet
from __future__ import annotations

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.models import Agent, Delegation, Item, MemoryShard, Prd
from app.services import delegation as delegation_svc
from app.services import fleet as fleet_svc
from app.services import items as items_svc

STAGES = ("spec", "plan", "build", "review", "merge", "release", "learn")
#: An agent that declared no vendor or model says so; an empty string would read as a value.
UNDECLARED = "undeclared"

_STATUS_STAGE = {"backlog": "plan", "next": "plan", "in_progress": "build", "review": "review"}
_TIER_RANK = {t: i for i, t in enumerate(delegation_svc.TIERS)}


def _verified(item: Item) -> bool:
    """An owner's Verified close (`walk_verified`): checked somewhere other than the base."""
    return any(
        isinstance(q, dict) and q.get("name") == "walk_verified" and q.get("passed") is True
        for a in items_svc.valid_attestations(item.evidence or [])
        for q in (a.get("predicates") or []))


def _blocked_at(item: Item) -> str:
    """The stage a `blocked` item was blocked at, read from what it still holds.

    The status column is overwritten by `blocked`, so the stage comes from the leases the
    block leaves behind: a review claim is Review, a build claim is Build, neither is Plan.
    """
    if item.review_claimed_by:
        return "review"
    if item.claimed_by:
        return "build"
    return "plan"


def derive_stage(item: Item, *, prd: Prd | None, has_lesson: bool) -> dict:
    """`{stage, blocked}` for one item. The ONE place a stage is decided.

    - Spec: the item's PRD is not approved (and not closed).
    - Plan: `backlog` or `next`. Build: `in_progress`. Review: `review`.
    - Merge: `done` with a PR and no merged or verified evidence.
    - Learn: a `done` item whose PRD is closed, or that a published lesson points at.
    - A blocked item keeps the stage it was blocked at and carries `blocked: true` —
      either status `blocked`, or any status with a `blocker` recorded on it.
    - A `done` item with none of the above is past Merge and before nothing we record:
      `stage: null`, never Release.
    """
    status = item.status or "backlog"
    blocked = status == "blocked" or bool((item.blocker or "").strip())
    if prd is not None and prd.close_record is None and prd.status != "approved":
        return {"stage": "spec", "blocked": blocked}
    if status == "done":
        if (prd is not None and prd.close_record is not None) or has_lesson:
            return {"stage": "learn", "blocked": blocked}
        if (fleet_svc.pr_recorded(item) and not fleet_svc.merge_landed(item)
                and not _verified(item)):
            return {"stage": "merge", "blocked": blocked}
        return {"stage": None, "blocked": blocked}
    if status == "blocked":
        return {"stage": _blocked_at(item), "blocked": True}
    return {"stage": _STATUS_STAGE.get(status, "plan"), "blocked": blocked}


def attempts_summary(rows: list[Delegation]) -> dict:
    """`{bounces, escalated}` from one item's delegations, oldest first.

    `bounces` counts delegations whose stored outcome is `bounced`. `escalated` is true
    when the LAST delegation asked for a higher tier than the one before it; one
    delegation (or none) is never escalated.
    """
    bounces = sum(1 for r in rows if r.outcome == "bounced")
    escalated = False
    if len(rows) >= 2:
        last = _TIER_RANK.get(rows[-1].requested_tier)
        prev = _TIER_RANK.get(rows[-2].requested_tier)
        escalated = last is not None and prev is not None and last > prev
    return {"bounces": bounces, "escalated": escalated}


def for_items(db: Session, items: list[Item]) -> dict[str, dict]:
    """`{item_id: {stage, blocked, bounces, escalated}}` in four statements for the set."""
    if not items:
        return {}
    ids = [it.id for it in items]
    prd_keys = {(it.project_id, it.prd_id) for it in items if it.prd_id}
    prds: dict[tuple[str, str], Prd] = {}
    if prd_keys:
        pids = {p for p, _ in prd_keys}
        rids = {r for _, r in prd_keys}
        for p in db.scalars(select(Prd).where(Prd.project_id.in_(pids), Prd.id.in_(rids))):
            prds[(p.project_id, p.id)] = p
    lessons = set(db.scalars(
        select(MemoryShard.item_id).where(
            MemoryShard.item_id.in_(ids), MemoryShard.status == "published",
            MemoryShard.retired_at.is_(None))).all())
    by_item: dict[str, list[Delegation]] = {}
    for d in db.scalars(select(Delegation).where(Delegation.item_id.in_(ids))
                        .order_by(Delegation.created_at, Delegation.id)):
        by_item.setdefault(d.item_id, []).append(d)
    out: dict[str, dict] = {}
    for it in items:
        prd = prds.get((it.project_id, it.prd_id)) if it.prd_id else None
        out[it.id] = {**derive_stage(it, prd=prd, has_lesson=it.id in lessons),
                      **attempts_summary(by_item.get(it.id, []))}
    return out


def agent_identity(row: Agent | None) -> dict:
    """`{vendor, model}` from `Agent.capabilities`; an unset one is `undeclared`."""
    caps = (row.capabilities if row is not None else None) or {}
    if not isinstance(caps, dict):
        caps = {}

    def _word(v) -> str:
        return v.strip() if isinstance(v, str) and v.strip() else UNDECLARED
    return {"vendor": _word(caps.get("vendor")), "model": _word(caps.get("model"))}


def stage_counts(agent_stages: dict[str, set[str]]) -> list[dict]:
    """Every stage in order with how many agents work at it now. Release is always 0."""
    counts = {s: 0 for s in STAGES}
    for stages in agent_stages.values():
        for s in stages:
            if s in counts:
                counts[s] += 1
    return [{"stage": s, "agents": counts[s]} for s in STAGES]


def project_stage_counts(db: Session, project_id: str) -> dict:
    """The Dashboard's Stage Strip for one project: agents working at each stage now.

    Composes the Live board's own roster (online agents only) rather than a second
    definition of who is working. Like every Live read it is the state as of that read and
    carries the time it was taken (`served_at`, the board's own); the strip and the Live
    rooms may differ by one poll and neither is corrected to match the other.

    `online_agents` is the board's own count of who is on — NOT the sum of `stages`: one agent
    holding tickets at two stages counts at both stages, and an online agent holding nothing
    counts at none (GRPH-2936).
    """
    from app.services import live as live_svc
    payload = live_svc.board(db, project_id)
    return {"served_at": payload["served_at"], "project_id": project_id,
            "online_agents": payload["online_agents"], "stages": payload["stages"]}
