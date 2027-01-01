"""The pieces of a block, as child items of it (GRPH-2840, P141 "Ledger and telemetry").

What a block's pieces ARE is the block record in its description (`blocks.record`). What
HAPPENED to each one is a `BlockPiece` row, written from what the drain reports:

* `report` takes the attempts the drain read in the block's worktree. An attempt is one
  subagent run of one piece, or the block parent's own commit for it.
* `on_block_outcome` ends them. The pieces close when the block's review signs off, and the
  attempt that finished each piece is only then a signed-off one.

An attempt is one dict in `BlockPiece.attempts`, oldest first:

    {"id", "by": "subagent"|"parent", "tier", "vendor", "model", "adapter",
     "state": "running"|"done"|"returned", "reason", "commit", "tokens_in", "tokens_out",
     "seconds", "attributed": bool, "outcome": None|"signed_off"|"bounced"|"released",
     "telemetry": its AttemptTelemetry id once it ended, "cut_off": the server ended it}

A finished attempt writes one `AttemptTelemetry` row, so the measured cells come from pieces:

* `signed_off`: it finished the piece and the block was signed off.
* `bounced`: it came back to the parent, or it finished the piece and a review sent that piece
  back or a later attempt had to finish it again.
* `released`: it came back for a reason that is not about its model (its parent stopped, or a
  file nobody can pin on one of several subagents changed). Kept for its tokens, in no cell.

A number nobody reported stays null. A parent's own piece has no token count: its tokens are
on the block's attempt, and no record splits them between its pieces.
"""
# area: core
from __future__ import annotations

import logging
import uuid
from datetime import datetime, timezone
from types import SimpleNamespace

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.models import Agent, AttemptTelemetry, BlockPiece, Item
from app.services import blocks

logger = logging.getLogger(__name__)

WAITING, RUNNING, DONE, RETURNED = "waiting", "running", "done", "returned"
#: The states of a piece, in the order a reader lists them.
STATES = (DONE, RUNNING, WAITING)
ATTEMPT_STATES = (RUNNING, DONE, RETURNED)
TIERS = ("cheap", "frontier", "s")
#: The most attempts one report may carry, and the longest reason kept.
REPORT_MAX = 200
REASON_MAX = 500


class PieceError(ValueError):
    """A report that cannot be recorded. The route answers 422 with the message."""


def _text(value, limit: int) -> str | None:
    return value.strip()[:limit] or None if isinstance(value, str) else None


def _count(value) -> int | None:
    return value if isinstance(value, int) and not isinstance(value, bool) and value >= 0 else None


def _rows(db: Session, item: Item) -> list[BlockPiece]:
    return list(db.scalars(select(BlockPiece).where(BlockPiece.item_id == item.id)
                           .order_by(BlockPiece.position, BlockPiece.piece)))


def ensure(db: Session, item: Item) -> dict[str, BlockPiece]:
    """The rows for every piece the block record names, made where missing. Flushes.

    A piece the record no longer names keeps its row when something was attempted on it.
    """
    rows = {r.piece: r for r in _rows(db, item)}
    named = blocks.recorded_pieces(item.description or "")
    for at, piece in enumerate(named):
        row = rows.get(piece["id"])
        if row is None:
            row = rows[piece["id"]] = BlockPiece(
                id=f"pc_{uuid.uuid4().hex[:12]}", project_id=item.project_id, item_id=item.id,
                piece=piece["id"], state=WAITING, attempts=[])
            db.add(row)
        row.position, row.job = at, piece["job"]
        row.touchpoints = piece["touchpoints"]
    if named:
        for pid in [p for p in rows if p not in {n["id"] for n in named}]:
            if not rows[pid].attempts:
                db.delete(rows.pop(pid))
    db.flush()
    return rows


def _parent_facts(db: Session, item: Item) -> dict:
    """The tier, vendor and model the block's builder declared."""
    agent = db.get(Agent, item.built_by) if item.built_by else None
    said = (agent.capabilities or {}) if agent is not None else {}
    return {"tier": _text(said.get("tier"), 16), "vendor": _text(said.get("vendor"), 32),
            "model": _text(said.get("model"), 64)}


def _clean(raw: dict) -> dict:
    """One reported attempt, with only the keys this module keeps."""
    aid, pid = _text(raw.get("id"), 64), _text(raw.get("piece"), 64)
    if not aid or not pid:
        raise PieceError("a piece attempt names its `id` and its `piece`")
    state = raw.get("state")
    if state not in ATTEMPT_STATES:
        raise PieceError(f"{pid}: state is one of {', '.join(ATTEMPT_STATES)}")
    by = raw.get("by") or "subagent"
    if by not in ("subagent", "parent"):
        raise PieceError(f"{pid}: by is `subagent` or `parent`")
    tier = _text(raw.get("tier"), 16)
    if tier is not None and tier not in TIERS:
        raise PieceError(f"{pid}: tier is one of {', '.join(TIERS)}")
    return {
        "piece": pid, "id": aid, "by": by, "tier": tier, "state": state,
        "vendor": _text(raw.get("vendor"), 32), "model": _text(raw.get("model"), 64),
        "adapter": _text(raw.get("adapter"), 32), "reason": _text(raw.get("reason"), REASON_MAX),
        "commit": _text(raw.get("commit"), 64), "tokens_in": _count(raw.get("tokens_in")),
        "tokens_out": _count(raw.get("tokens_out")), "seconds": _count(raw.get("seconds")),
        "attributed": raw.get("attributed") is not False,
    }


def report(db: Session, item: Item, reported: list[dict]) -> dict:
    """Record what the drain read of this block's pieces. Flushes.

    Idempotent by attempt id: the drain posts the same attempts again as they change, and a
    null never overwrites a value. An attempt that has ended is not reopened. A piece the
    block does not have is named in `unknown`, not recorded and not an error for the rest.
    """
    if not isinstance(reported, list) or len(reported) > REPORT_MAX:
        raise PieceError(f"a report is a list of at most {REPORT_MAX} attempts")
    if not blocks.is_block(item.description or ""):
        raise PieceError(f"{item.key} carries no block record, so it has no pieces")
    cleaned = [_clean(r if isinstance(r, dict) else {}) for r in reported]
    rows = ensure(db, item)
    unknown: list[str] = []
    changed: list[str] = []
    for got in cleaned:
        pid = got.pop("piece")
        row = rows.get(pid)
        if row is None:
            unknown.append(pid)
            continue
        if _merge(db, item, row, got):
            changed.append(pid)
    db.flush()
    return {"unknown": sorted(set(unknown)), "changed": sorted(set(changed)),
            "counts": counts([_view(item, r) for r in rows.values()])}


def _merge(db: Session, item: Item, row: BlockPiece, got: dict) -> bool:
    attempts = [dict(a) for a in row.attempts or []]
    held = next((a for a in attempts if a["id"] == got["id"]), None)
    if got["by"] == "parent":
        got = {**got, **{k: got[k] or v for k, v in _parent_facts(db, item).items()}}
    # Signed off already: a late report completes the record and reopens nothing.
    closed = row.outcome is not None and item.status == "done"
    if held is None and got["commit"] and any(a.get("commit") == got["commit"] for a in attempts):
        return False  # the same commit, read from the branch by another checkout
    if held is None:
        # The attempt before this one did not settle the piece: somebody is at it again.
        for earlier in attempts:
            if earlier["state"] == DONE and earlier.get("outcome") is None:
                _end(db, item, row, earlier, attempts.index(earlier) + 1, "bounced",
                     f"built again by {'the block parent' if got['by'] == 'parent' else 'a later subagent'}")
        held = {**got, "outcome": None}
        attempts.append(held)
    else:
        before = dict(held)
        ended = held["state"] != RUNNING
        for key, value in got.items():
            if value is None or (ended and key in ("state", "attributed", "reason")):
                continue
            held[key] = value
        if held.get("cut_off") and got["state"] == DONE:
            # The server ended it when the parent's claim lapsed, and it finished after all.
            held.update(state=DONE, outcome=None, reason=None, attributed=True)
            del held["cut_off"]
        if held == before:
            return False
    if held["state"] == RETURNED and held.get("outcome") is None:
        _end(db, item, row, held, attempts.index(held) + 1,
             "bounced" if held["attributed"] else "released", held.get("reason"))
    if closed:
        if held["state"] == DONE and held.get("outcome") is None:
            _end(db, item, row, held, attempts.index(held) + 1, "signed_off")
        row.attempts = attempts
        return True
    row.attempts = attempts
    last = attempts[-1]
    reopened = last["state"] == DONE and last.get("outcome") == "bounced"
    row.state = last["state"] if last["state"] in (RUNNING, DONE) and not reopened else WAITING
    row.tier, row.vendor, row.model = last.get("tier"), last.get("vendor"), last.get("model")
    # A block that was signed off and came back is open again, and so is its piece.
    row.outcome = row.closed_at = None
    return True


def _as_item(item: Item, row: BlockPiece) -> SimpleNamespace:
    """The piece in the shape the capability and size readers take an item in."""
    return SimpleNamespace(
        touchpoints=list(row.touchpoints or []), description=row.job, title=row.job,
        kind=item.kind, tags=list(item.tags or []), prd_id=item.prd_id,
        prd_section=item.prd_section, project_id=item.project_id, evidence=[], branch=item.branch)


def _end(db: Session, item: Item, row: BlockPiece, attempt: dict, number: int, outcome: str,
         reason: str | None = None) -> None:
    """Settle one attempt and write its telemetry row. The one place a piece is measured."""
    from app.services import delegation as delegation_svc
    from app.services import harness

    attempt["outcome"] = outcome
    piece = _as_item(item, row)
    category = harness.bounce_category(reason) if outcome == "bounced" else None
    # An attempt has one row. A second ending rewrites it, so its tokens are counted once.
    held = attempt.setdefault("telemetry", f"at_{uuid.uuid4().hex[:12]}")
    tel = db.get(AttemptTelemetry, held) or AttemptTelemetry(id=held)
    facts = dict(
        project_id=item.project_id, item_id=item.id, piece_id=row.id,
        grain=harness.GRAIN_UNATTRIBUTED if outcome == "released" else harness.GRAIN_PIECE,
        vendor=attempt.get("vendor") or delegation_svc.UNDECLARED,
        model=attempt.get("model") or "", adapter_launched=attempt.get("adapter"),
        tier_requested=attempt.get("tier"),
        lane=delegation_svc.lane_for(piece.touchpoints)["value"],
        task_class=harness.task_class(piece, db), size_band=harness.size_band(piece),
        attempt_no=number, outcome=outcome, bounce_category=category,
        capabilities=harness.capabilities(
            piece, None, {"outcome": outcome, "bounce_category": category}),
        claim_to_finish_s=attempt.get("seconds"), wall_seconds=attempt.get("seconds"),
        tokens_in=attempt.get("tokens_in"), tokens_out=attempt.get("tokens_out"),
        # No launch post says how a subagent's model was chosen, and `unknown` is that answer.
        sampled="unknown", derived_at=datetime.now(timezone.utc))
    for key, value in facts.items():
        setattr(tel, key, value)
    db.add(tel)


def on_block_outcome(db: Session, item: Item, outcome: str, *, reason: str = "") -> None:
    """The block's attempt ended. Flushes; the caller's transaction commits.

    `signed_off` closes every piece with it. Any other ending leaves finished pieces done and
    ends an attempt still marked running: its subagent died with the block parent. A bounce
    whose `reason` names pieces (GRPH-2839) takes those back to waiting, as the branch does.
    Swallows: a piece record must never fail the transition it describes.
    """
    try:
        if not blocks.is_block(item.description or ""):
            return
        sent_back = blocks.bounced_pieces(item.description or "", reason)
        with db.begin_nested():
            for row in ensure(db, item).values():
                attempts = [dict(a) for a in row.attempts or []]
                for number, one in enumerate(attempts, 1):
                    if one["state"] == RUNNING:
                        one.update(state=RETURNED, attributed=False, cut_off=True,
                                   reason="its block parent stopped")
                        _end(db, item, row, one, number, "released")
                        row.state = WAITING
                    elif (outcome == "signed_off" and one["state"] == DONE
                          and one.get("outcome") is None):
                        _end(db, item, row, one, number, "signed_off")
                    elif (row.piece in sent_back and one["state"] == DONE
                          and one.get("outcome") is None):
                        _end(db, item, row, one, number, "bounced", reason)
                if row.piece in sent_back:
                    row.state, row.outcome, row.closed_at = WAITING, None, None
                if attempts:
                    row.attempts = attempts
                if outcome == "signed_off":
                    row.state, row.outcome = DONE, "signed_off"
                    row.closed_at = datetime.now(timezone.utc)
    except Exception:  # noqa: BLE001 — never fail the transition
        logger.exception("pieces: on_block_outcome(%s) failed for %s", outcome, item.id)


# ---- reading -------------------------------------------------------------------------------

def _sum(attempts: list[dict], key: str) -> int | None:
    said = [a[key] for a in attempts if a.get(key) is not None]
    return sum(said) if said else None


def _view(item: Item, row: BlockPiece) -> dict:
    attempts = [dict(a) for a in row.attempts or []]
    last = attempts[-1] if attempts else {}
    return {
        "id": row.piece, "key": f"{item.key}/{row.piece}", "job": row.job,
        "touchpoints": list(row.touchpoints or []), "state": row.state,
        "tier": row.tier, "vendor": row.vendor, "model": row.model, "by": last.get("by"),
        "attempts": len(attempts),
        "tokens_in": _sum(attempts, "tokens_in"), "tokens_out": _sum(attempts, "tokens_out"),
        # How many attempts those sums cover, so a partial sum does not read as the whole.
        "tokens_reported": sum(1 for a in attempts if a.get("tokens_in") is not None
                               or a.get("tokens_out") is not None),
        "commits": [a["commit"] for a in attempts if a.get("commit")],
        # Why it last came back. Only while that is still where it stands.
        "returned": last.get("reason") if last.get("state") == RETURNED else None,
        "outcome": row.outcome,
        "history": [{k: v for k, v in a.items() if k not in ("telemetry", "cut_off")}
                    for a in attempts],
    }


def for_item(db: Session, item: Item) -> list[dict] | None:
    """The block's pieces in order, or None when the item is not a block. Writes nothing.

    A piece the drain has reported nothing about is `waiting` with every measured field null.
    Empty is a block whose record cannot be read.
    """
    if not blocks.is_block(item.description or ""):
        return None
    named = blocks.recorded_pieces(item.description or "")
    rows = {r.piece: r for r in _rows(db, item)}
    ids = [p["id"] for p in named]
    out = []
    for piece in named:
        row = rows.get(piece["id"]) or BlockPiece(
            piece=piece["id"], job=piece["job"], touchpoints=piece["touchpoints"],
            state=WAITING, attempts=[])
        out.append(_view(item, row))
    return out + [_view(item, r) for r in rows.values() if r.piece not in ids]


def counts(views: list[dict]) -> dict[str, int]:
    return {state: sum(1 for v in views if v["state"] == state) for state in STATES}
