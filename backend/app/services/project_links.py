"""One-way links between projects on this deployment (GRPH-P130).

The row records the two projects, who created the link and when. Audit is written
at the MCP and REST boundaries, not here: `record` commits, so the caller commits
this row first and then writes one event on each project's ledger. Who may call
those boundaries is decided there too — this module stays principal-free.

Removal sets `removed_at`. That row is still the link: reach ignores it, and a
list returns it with `filing` saying it is gone. No row is a different fact
(`filing_block` says there is no link). A live link's `filing` is `open`.
"""
# area: core
from __future__ import annotations

import uuid
from datetime import datetime, timedelta, timezone

from sqlalchemy import or_, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.errors import NotFound, Validation
from sqlalchemy.orm import object_session

from app.models import Project, ProjectLink
from app.services import negotiations


def _iso(dt: datetime | None) -> str | None:
    if dt is None:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.isoformat()


def _gone(from_project_id: str, to_project_id: str) -> str:
    return f"the link from {from_project_id} to {to_project_id} is gone"


def _absent(from_project_id: str, to_project_id: str) -> str:
    return f"no link from {from_project_id} to {to_project_id}"


REDECIDE_AFTER = timedelta(days=7)


def _waiting(from_project_id: str, to_project_id: str, on: list[str] | None = None) -> str:
    on = on or [to_project_id]
    return (f"the link from {from_project_id} to {to_project_id} is waiting for the "
            f"owner of {' and the owner of '.join(on)}")


def _declined(from_project_id: str, to_project_id: str) -> str:
    return (f"the owner of {to_project_id} declined the link from "
            f"{from_project_id} to {to_project_id}")


def _refuse_if_declined_too_soon(link: ProjectLink) -> None:
    """A declined request, removed or not, cannot be asked again before 7 days."""
    if link.consent != "declined":
        return
    when = _utc(link.decided_at) if link.decided_at else None
    if when is not None and datetime.now(timezone.utc) < when + REDECIDE_AFTER:
        raise Validation(
            _declined(link.from_project_id, link.to_project_id)
            + f"; it can be asked again after {(when + REDECIDE_AFTER).isoformat()}")


def _utc(dt: datetime) -> datetime:
    return dt if dt.tzinfo is not None else dt.replace(tzinfo=timezone.utc)


def filing_state(link: ProjectLink) -> str:
    """`open` while the link can be filed through, or the gone / waiting sentence.

    Never empty. A missing row is not this function's answer — there is no link
    to ask, and `filing_block` is what says so.
    """
    if link.removed_at is not None:
        return _gone(link.from_project_id, link.to_project_id)
    if link.consent == "requested":
        return _waiting(link.from_project_id, link.to_project_id, pending_project_ids(link))
    if link.consent == "declined":
        return _declined(link.from_project_id, link.to_project_id)
    return "open"


def as_dict(link: ProjectLink) -> dict:
    """Every field the MCP output declares, including null creators and empty lists."""
    return {
        "id": link.id,
        "from_project_id": link.from_project_id,
        "to_project_id": link.to_project_id,
        "created_by_agent_id": link.created_by_agent_id,
        "created_by_key_id": link.created_by_key_id,
        "created_by_user_id": link.created_by_user_id,
        "created_at": _iso(link.created_at),
        "removed_at": _iso(link.removed_at),
        "removed_by_agent_id": link.removed_by_agent_id,
        "removed_by_key_id": link.removed_by_key_id,
        "removed_by_user_id": link.removed_by_user_id,
        "rule_spec_ids": list(link.rule_spec_ids or []),
        "contract_spec_ids": list(link.contract_spec_ids or []),
        "filing": filing_state(link),
        "consent": link.consent or "live",
        "made_before_owners_asked": link.made_before_owners_asked,
        "agreed_by_user_id": link.agreed_by_user_id,
        "agreed_at": _iso(link.agreed_at),
        "from_agreed_by_user_id": link.from_agreed_by_user_id,
        "from_agreed_at": _iso(link.from_agreed_at),
        "waiting_for_project_ids": pending_project_ids(link),
        "decided_at": _iso(link.decided_at),
        "decided_by_user_id": link.decided_by_user_id,
        "forward_actions": list(link.forward_actions or []),
        "back_actions": list(link.back_actions or []),
        "back_fixes_only": bool(link.back_fixes_only),
        "agree_contract": bool(link.agree_contract is None or link.agree_contract),
        "turned_off": {"forward": list(link.turned_off_forward or []),
                       "back": list(link.turned_off_back or [])},
    }


def find(db: Session, from_project_id: str, to_project_id: str) -> ProjectLink | None:
    """The row for this direction, removed or not. None means there is no row."""
    return _existing(db, from_project_id, (to_project_id or "").strip())


def _existing(db: Session, from_project_id: str, to_project_id: str) -> ProjectLink | None:
    return db.scalar(
        select(ProjectLink).where(
            ProjectLink.from_project_id == from_project_id,
            ProjectLink.to_project_id == to_project_id,
        )
    )


def assert_ends(db: Session, from_project_id: str, to_project_id: str) -> str:
    """The target id, after the checks that are not about who is calling.

    A self-link and a missing project are refused before a membership check, so
    a caller who cannot write the target still hears `itself` or `not_found`
    rather than a membership they were never going to be asked about.
    """
    to_project_id = (to_project_id or "").strip()
    if not to_project_id:
        raise Validation("to_project_id is required")
    if from_project_id == to_project_id:
        raise Validation("a project cannot link to itself")
    if db.get(Project, from_project_id) is None:
        raise NotFound(f"project {from_project_id!r} not found")
    if db.get(Project, to_project_id) is None:
        raise NotFound(f"project {to_project_id!r} not found")
    _refuse_across_organizations(db, from_project_id, to_project_id)
    return to_project_id


def _refuse_across_organizations(db: Session, from_project_id: str, to_project_id: str) -> None:
    """On a hosted server a link between two organizations is refused (GRPH-P167)."""
    from app.config import settings

    if not settings.hosted_mode:
        return
    a, b = db.get(Project, from_project_id), db.get(Project, to_project_id)
    if a.org_id != b.org_id:
        raise Validation("a link between projects of different organizations is refused")


def _owns(db: Session, user_id: str | None, project_id: str) -> bool:
    """A signed-in person who owns the project. A key or agent never does."""
    if not user_id:
        return False
    from app.security import authz

    return authz.project_role(db, user_id, project_id) == "owner"


def pending_sides(link: ProjectLink) -> list[str]:
    """Which projects' owners still have to agree to a waiting request (GRPH-3740).

    `to` is the linked project, `from` the asking one. Empty for a link that is
    live, declined or removed: a link that was live before owners were asked is
    not asked again here."""
    if link.removed_at is not None or link.consent != "requested":
        return []
    out = []
    if link.agreed_at is None:
        out.append("to")
    if link.from_agreed_at is None:
        out.append("from")
    return out


def pending_project_ids(link: ProjectLink) -> list[str]:
    return [link.to_project_id if s == "to" else link.from_project_id
            for s in pending_sides(link)]


def _ask(db: Session, link: ProjectLink, *, user_id) -> None:
    """Set the consent of a link being asked for now (GRPH-3740).

    Asking counts as agreeing for each project the signed-in asker owns. The link
    is live when that is both projects, else a request that waits on an owner of
    each project that is left. A key or an agent never agrees for anyone."""
    now = datetime.now(timezone.utc)
    link.decided_at = None
    link.decided_by_user_id = None
    own_to = _owns(db, user_id, link.to_project_id)
    own_from = _owns(db, user_id, link.from_project_id)
    link.agreed_by_user_id = user_id if own_to else None
    link.agreed_at = now if own_to else None
    link.from_agreed_by_user_id = user_id if own_from else None
    link.from_agreed_at = now if own_from else None
    link.consent = "live" if own_to and own_from else "requested"


def _set_asked(link: ProjectLink, forward, back, agree_contract) -> None:
    """Store what the asker wants: each direction's list (omitted means all
    eight) and whether the two sides' agents agree a contract (omitted means
    yes). A fresh ask also forgets what an earlier answer turned off."""
    from app.services import link_actions as la

    link.forward_actions = la.normalise(la.default_actions() if forward is None else forward)
    link.back_actions = la.normalise(la.default_actions() if back is None else back)
    link.back_fixes_only = False
    link.agree_contract = True if agree_contract is None else bool(agree_contract)
    link.turned_off_forward = []
    link.turned_off_back = []


def _check_lists(forward, back) -> None:
    from app.services import link_actions as la

    for actions in (forward, back):
        unknown = [a for a in (actions or []) if a not in la.ACTIONS]
        if unknown:
            raise Validation(f"unknown link action: {', '.join(unknown)}")


def _revive(db: Session, link: ProjectLink, *, agent_id, key_id, user_id,
            forward=None, back=None, agree_contract=None) -> ProjectLink:
    """A removed direction can be opened again. The new creator is who opened it.

    Opening it again needs agreement again (GRPH-P167). A decline still inside
    the 7-day wait is refused here: remove() does not clear `consent` or
    `decided_at`, so decline → remove → ask must not skip that wait."""
    _refuse_if_declined_too_soon(link)
    _ask(db, link, user_id=user_id)
    _set_asked(link, forward, back, agree_contract)
    link.removed_at = None
    link.removed_by_agent_id = None
    link.removed_by_key_id = None
    link.removed_by_user_id = None
    link.created_by_agent_id = agent_id
    link.created_by_key_id = key_id
    link.created_by_user_id = user_id
    link.created_at = datetime.now(timezone.utc)
    db.commit()
    db.refresh(link)
    negotiations.check_link(db, link)
    return link


def create(
    db: Session,
    *,
    from_project_id: str,
    to_project_id: str,
    agent_id: str | None = None,
    key_id: str | None = None,
    user_id: str | None = None,
    forward_actions: list[str] | None = None,
    back_actions: list[str] | None = None,
    agree_contract: bool | None = None,
) -> tuple[ProjectLink, bool]:
    """Insert the direction, or return the live row that already has it.

    `forward_actions` / `back_actions` are what each side's agents may do in the
    other project, and `agree_contract` whether the two sides agree a contract
    (GRPH-3667). Leaving any out gives the defaults: all eight, and yes. A repeat
    of a row that already exists keeps its stored choices.

    The bool is whether this call inserted or reopened a removed row. A repeat
    of a live link returns the original creator and does not count as a new
    link, so the caller writes no second audit. Reopening a removed row does:
    the link was gone, and this call is what makes it live again.
    """
    if not (agent_id or key_id or user_id):
        raise Validation("a link records who created it")
    to_project_id = assert_ends(db, from_project_id, to_project_id)
    _check_lists(forward_actions, back_actions)
    found = _existing(db, from_project_id, to_project_id)
    if found is not None and found.removed_at is None:
        if found.consent == "declined":
            _refuse_if_declined_too_soon(found)
            _ask(db, found, user_id=user_id)
            _set_asked(found, forward_actions, back_actions, agree_contract)
            found.created_by_agent_id = agent_id
            found.created_by_key_id = key_id
            found.created_by_user_id = user_id
            found.created_at = datetime.now(timezone.utc)
            db.commit()
            db.refresh(found)
            negotiations.check_link(db, found)
            return found, True
        return found, False
    if found is not None:
        return _revive(db, found, agent_id=agent_id, key_id=key_id, user_id=user_id,
                       forward=forward_actions, back=back_actions,
                       agree_contract=agree_contract), True
    link = ProjectLink(
        id="pjl_" + uuid.uuid4().hex[:12],
        from_project_id=from_project_id,
        to_project_id=to_project_id,
        created_by_agent_id=agent_id,
        created_by_key_id=key_id,
        created_by_user_id=user_id,
        rule_spec_ids=[],
        contract_spec_ids=[],
    )
    _ask(db, link, user_id=user_id)
    _set_asked(link, forward_actions, back_actions, agree_contract)
    db.add(link)
    try:
        db.commit()
    except IntegrityError:
        db.rollback()
        again = _existing(db, from_project_id, to_project_id)
        if again is None:
            raise
        if again.removed_at is None:
            return again, False
        return _revive(db, again, agent_id=agent_id, key_id=key_id, user_id=user_id,
                       forward=forward_actions, back=back_actions,
                       agree_contract=agree_contract), True
    db.refresh(link)
    negotiations.check_link(db, link)
    return link, True


def turned_off_words(link: ProjectLink) -> dict:
    """What the other owner turned off, in words, for the asker's Activity."""
    from app.services import link_actions as la

    return {"forward": [la.words(a) for a in link.turned_off_forward or []],
            "back": [la.words(a) for a in link.turned_off_back or []]}


def _list_widened(before, after) -> bool:
    """True when `after` names an action `before` did not."""
    old = set(before or [])
    return any(a not in old for a in (after or []))


def _lock_fresh(db: Session, link: ProjectLink) -> None:
    """Re-read the link under a row lock so two answers cannot both act on a stale copy.

    The lock is held until the caller's commit (GRPH-3744). SQLite ignores the lock;
    its writes are serialised already."""
    db.execute(
        select(ProjectLink).where(ProjectLink.id == link.id).with_for_update()
        .execution_options(populate_existing=True)
    ).scalar_one()


def _lists(link: ProjectLink) -> tuple[set, set]:
    return set(link.forward_actions or []), set(link.back_actions or [])


def change_request(db: Session, link: ProjectLink, *, user_id: str,
                   forward_actions: list[str] | None = None,
                   back_actions: list[str] | None = None,
                   agree_contract: bool | None = None) -> ProjectLink:
    """The asker changes a request until it is answered (GRPH-3667).

    Only the person who asked, and only while it is still `requested`. A list or
    choice left out stays as it was. Widening a list after an owner of a project
    the asker does not own has agreed clears that agreement, so the owner is
    asked again (GRPH-3740). Raises `PermissionError` for anyone else and
    `ValueError` when the request is not waiting."""
    from app.services import link_actions as la

    _lock_fresh(db, link)
    if link.removed_at is not None or link.consent != "requested":
        state = filing_state(link)
        db.rollback()
        raise ValueError(state)
    if not user_id or link.created_by_user_id != user_id:
        raise PermissionError("only the person who asked can change the request")
    before_forward = list(link.forward_actions or [])
    before_back = list(link.back_actions or [])
    _check_lists(forward_actions, back_actions)
    la.write_lists(link, forward=forward_actions, back=back_actions)
    if agree_contract is not None:
        link.agree_contract = bool(agree_contract)
    if (_list_widened(before_forward, link.forward_actions)
            or _list_widened(before_back, link.back_actions)):
        if not _owns(db, user_id, link.from_project_id):
            link.from_agreed_by_user_id = None
            link.from_agreed_at = None
        if not _owns(db, user_id, link.to_project_id):
            link.agreed_by_user_id = None
            link.agreed_at = None
    db.commit()
    db.refresh(link)
    return link


def decide(db: Session, link: ProjectLink, *, user_id: str, accept: bool,
           forward_actions: list[str] | None = None,
           back_actions: list[str] | None = None,
           sides: tuple[str, ...] = ("to",)) -> bool:
    """An owner answers a request for the projects in `sides`. True when this call decided.

    A link goes live once an owner of each project has agreed (GRPH-3740): an
    accept for one side leaves the request waiting on the other. A decline from
    either owner ends it. On accept the owner may pass a list for either
    direction. It may turn actions off; naming one that was not asked for raises
    `ValueError`. What was turned off is kept, with what the other owner turned off,
    so the asker can be told. A list left out keeps what was asked.

    The caller has checked that `user_id` is a signed-in owner of each project in
    `sides` and that each is still to answer. Anything but a waiting request
    changes nothing and returns False.
    """
    seen = _lists(link)
    _lock_fresh(db, link)
    if link.removed_at is not None:
        db.rollback()
        return False
    legacy = link.made_before_owners_asked and accept
    if link.consent != "requested" and not legacy:
        db.rollback()
        return False
    if accept and link.consent == "requested":
        now_forward, now_back = _lists(link)
        if not (now_forward <= seen[0] and now_back <= seen[1]):
            # The asker widened a list after this owner read it: do not agree to
            # an action they have not seen. They answer again.
            db.rollback()
            return False
    from app.services import link_actions as la

    trimmed = {}
    if accept:
        for direction, given in (("forward", forward_actions), ("back", back_actions)):
            if given is None:
                continue
            asked = list(getattr(link, f"{direction}_actions") or [])
            extra = [a for a in given if a not in asked]
            if extra:
                raise ValueError(
                    f"{', '.join(la.words(a) if a in la.ACTIONS else a for a in extra)} "
                    f"was not asked for in the {direction} direction")
            trimmed[direction] = (asked, la.normalise(given))
    now = datetime.now(timezone.utc)
    for direction, (asked, kept) in trimmed.items():
        setattr(link, f"{direction}_actions", kept)
        before = list(getattr(link, f"turned_off_{direction}") or [])
        setattr(link, f"turned_off_{direction}",
                before + [a for a in asked if a not in kept and a not in before])
    if accept:
        if "to" in sides:
            link.agreed_by_user_id = user_id
            link.agreed_at = now
        if "from" in sides:
            link.from_agreed_by_user_id = user_id
            link.from_agreed_at = now
        if link.consent == "requested" and not pending_sides(link):
            link.consent = "live"
        if link.consent == "live":
            link.decided_at = now
            link.decided_by_user_id = user_id
    else:
        link.decided_at = now
        link.decided_by_user_id = user_id
        link.consent = "declined"
    db.commit()
    db.refresh(link)
    if accept:
        negotiations.check_link(db, link)
    return True


def answering_sides(db: Session, link: ProjectLink, user_id: str | None) -> tuple[str, ...]:
    """The sides of a waiting request this signed-in person may answer: the pending
    ones whose project they own. A link made before owners were asked is answered
    by the owner of the linked project only."""
    if link.made_before_owners_asked and link.removed_at is None:
        return ("to",) if _owns(db, user_id, link.to_project_id) else ()
    return tuple(s for s in pending_sides(link)
                 if _owns(db, user_id, link.to_project_id if s == "to" else link.from_project_id))


def _require_remover(*, agent_id, key_id, user_id) -> None:
    if not (agent_id or key_id or user_id):
        raise Validation("a link records who removed it")


def _mark_removed(link: ProjectLink, *, agent_id, key_id, user_id, defer=None) -> bool:
    """True when this call set `removed_at`. A repeat changes nothing."""
    if link.removed_at is not None:
        return False
    link.removed_at = datetime.now(timezone.utc)
    link.removed_by_agent_id = agent_id
    link.removed_by_key_id = key_id
    link.removed_by_user_id = user_id
    negotiations.stop_for_link(object_session(link), link.id, defer=defer)
    return True


def remove(
    db: Session,
    *,
    from_project_id: str,
    to_project_id: str,
    agent_id: str | None = None,
    key_id: str | None = None,
    user_id: str | None = None,
    defer=None,
) -> tuple[ProjectLink, bool]:
    """Mark this direction removed. The bool is whether this call did it.

    No row raises `not_found` naming the direction. That is not the gone
    sentence: gone means the row is still there with `removed_at` set. A second
    call returns that row and writes nothing further.
    """
    _require_remover(agent_id=agent_id, key_id=key_id, user_id=user_id)
    to_project_id = (to_project_id or "").strip()
    if not to_project_id:
        raise Validation("to_project_id is required")
    if from_project_id == to_project_id:
        raise Validation("a project cannot link to itself")
    found = _existing(db, from_project_id, to_project_id)
    if found is None:
        raise NotFound(_absent(from_project_id, to_project_id))
    changed = _mark_removed(found, agent_id=agent_id, key_id=key_id, user_id=user_id,
                            defer=defer)
    if changed:
        db.commit()
        db.refresh(found)
    return found, changed


def filing_block(db: Session, from_project_id: str, to_project_id: str) -> str | None:
    """Why a new filing through this direction is refused, or None when it is live.

    Two absences stay distinct. No row is `no link from A to B`. A row with
    `removed_at` set is `the link from A to B is gone`. A live link returns
    None — filing is open, which an empty string would not say.
    """
    row = _existing(db, from_project_id, to_project_id)
    if row is None:
        return _absent(from_project_id, to_project_id)
    if row.removed_at is not None:
        return _gone(from_project_id, to_project_id)
    if not row.is_live:
        return filing_state(row)
    return None


def reaches(db: Session, from_project_id: str) -> list[str]:
    """Project ids this one links to directly, ordered. Not what those link to.

    A removed direction is absent here. That is "not linked", not "the link is
    gone" — the row is still listed, and its `filing` says which.
    """
    return list(db.scalars(
        select(ProjectLink.to_project_id)
        .where(
            ProjectLink.from_project_id == from_project_id,
            ProjectLink.removed_at.is_(None),
            ProjectLink.consent == "live",
        )
        .order_by(ProjectLink.to_project_id)
    ).all())


#: The link-rule act that holds each action off (`narrowed` speaks acts).
_RULE_ACT = {
    "read_prds": "read", "read_tickets": "read", "read_specs": "read",
    "open_prds": "file", "open_tickets": "file",
    "wait_on_tickets": "dependency",
    "edit_prds": "edit", "edit_tickets": "edit",
}
DIRECTIONS = ("forward", "back")


def _homes(link: ProjectLink, direction: str) -> tuple[str, str]:
    """(project whose agents act, project they act in) for one direction."""
    if direction == "forward":
        return link.from_project_id, link.to_project_id
    return link.to_project_id, link.from_project_id


def _held_by_rule(db: Session, link: ProjectLink, direction: str, action: str) -> str | None:
    """The adopted `link_reach` rule that holds `action` off, else None. Link
    rules sit on the linking project, so they narrow the forward direction."""
    if direction != "forward":
        return None
    hit = narrowed(db, link, _RULE_ACT[action])
    return hit[0] if hit else None


def action_state(db: Session, link: ProjectLink, user_id: str | None) -> dict:
    """For each direction and action: on or off, whether this person may turn
    it on or off, and the rule that holds it off.

    An action an adopted `link_reach` rule holds off is reported off even when
    it is still in the stored list. It cannot be turned on, and it cannot be
    turned off from the list while the rule holds it: the stored value stays
    until an owner saves a list without it after the rule is gone.
    """
    from app.services import link_actions as la

    out = {}
    for direction in DIRECTIONS:
        agents_in, acts_in = _homes(link, direction)
        owns_target = _owns(db, user_id, acts_in)
        owns_source = _owns(db, user_id, agents_in)
        live = link.removed_at is None
        stored = set(getattr(link, f"{direction}_actions") or [])
        rows = []
        for a in la.ALL_ACTIONS:
            rule = _held_by_rule(db, link, direction, a)
            on = a in stored and rule is None
            rows.append({
                "action": a, "words": la.words(a), "on": on,
                "can_turn_on": bool(live and owns_target and not on and rule is None),
                "can_turn_off": bool(live and (owns_target or owns_source) and on),
                "held_off_by_rule": rule,
            })
        out[direction] = rows
    return out


def change_actions(db: Session, link: ProjectLink, *, user_id: str, direction: str,
                   actions: list[str]) -> tuple[list[str], list[str]]:
    """Save one direction's whole list. Returns (turned_on, turned_off).

    The owner of the project the agents act in may turn anything on or off;
    the owner of the agents' own project may only turn off. Raises
    `PermissionError` for a person who may not, `ValueError` for a bad list or
    an action an adopted link rule holds off. Saving writes the list even when
    it did not change. The legacy fixes-only limit clears only when the caller
    owns the from project: that flag limits what the to project's agents may
    open there, so lifting it is a turn-on only that owner may make.
    """
    from app.services import link_actions as la

    if direction not in DIRECTIONS:
        raise ValueError("direction must be forward or back")
    unknown = [a for a in actions if a not in la.ACTIONS]
    if unknown:
        raise ValueError(f"unknown link action: {', '.join(unknown)}")
    agents_in, acts_in = _homes(link, direction)
    if not (_owns(db, user_id, acts_in) or _owns(db, user_id, agents_in)):
        raise PermissionError("only an owner of either project can change what agents can do")
    old = list(getattr(link, f"{direction}_actions") or [])
    new = la.normalise(actions)
    added = [a for a in new if a not in old]
    removed = [a for a in old if a not in new]
    if added and not _owns(db, user_id, acts_in):
        raise PermissionError(
            f"only an owner of {acts_in} can turn on what agents of {agents_in} do there")
    if removed and not (_owns(db, user_id, acts_in) or _owns(db, user_id, agents_in)):
        raise PermissionError("only an owner of either project can turn actions off")
    for a in added:
        rule = _held_by_rule(db, link, direction, a)
        if rule:
            raise ValueError(f"{rule} holds {la.words(a)} off on this link")
    la.write_lists(link, **{direction: new},
                   clear_fixes_only=_owns(db, user_id, link.from_project_id))
    return added, removed


def list_touching(db: Session, project_id: str, user_id: str | None = None) -> list[dict]:
    """Links this project is an end of, including ones that were removed.

    `direction` is `out` when it is the source. `filing` is `open` or the gone
    sentence — never omitted, so a removed link cannot be read as a live one
    and an empty list cannot be read as "we removed one". An empty list means
    this project has no link rows; the caller has already found the project.
    """
    rows = db.scalars(
        select(ProjectLink)
        .where(or_(
            ProjectLink.from_project_id == project_id,
            ProjectLink.to_project_id == project_id,
        ))
        .order_by(ProjectLink.id)
    ).all()
    out = []
    for row in rows:
        item = as_dict(row)
        item["direction"] = "out" if row.from_project_id == project_id else "in"
        if user_id is not None:
            item["actions"] = action_state(db, row, user_id)
        out.append(item)
    return out


def list_merged(db: Session, project_id: str, user_id: str | None = None) -> list[dict]:
    """One entry for each other project this project is linked with, including
    links that were removed (GRPH-3667).

    Two rows can exist between the same pair (A->B and B->A). They show as one
    entry: the fields are those of the row this project is the source of (else
    the other row), `link_ids` names both rows, `rows` carries each row whole,
    and `mine_in_other` / `other_in_mine` are what this project's agents may do
    in the other project and the reverse, each taken from both rows. `filing`
    is `open` or the gone sentence — never omitted, so a removed link cannot be
    read as a live one and an empty list cannot be read as "we removed one".
    An empty list means this project has no link rows; the caller has already
    found the project.
    """
    rows = db.scalars(
        select(ProjectLink)
        .where(or_(
            ProjectLink.from_project_id == project_id,
            ProjectLink.to_project_id == project_id,
        ))
        .order_by(ProjectLink.id)
    ).all()
    by_other: dict[str, list[ProjectLink]] = {}
    for row in rows:
        other = row.to_project_id if row.from_project_id == project_id else row.from_project_id
        by_other.setdefault(other, []).append(row)
    out = []
    for other, group in by_other.items():
        group.sort(key=lambda r: r.from_project_id != project_id)  # outbound row first
        item = as_dict(group[0])
        item["direction"] = "out" if group[0].from_project_id == project_id else "in"
        if user_id is not None:
            item["actions"] = action_state(db, group[0], user_id)
        item["other_project_id"] = other
        item["link_ids"] = [r.id for r in group]
        item["rows"] = []
        # What this project's agents may do in the other project is the list of its own
        # outbound row (its `forward`); with only the other project's row it is that
        # row's `back`. The reverse likewise. Live rows only; never a union of both.
        live = {("out" if r.from_project_id == project_id else "in"): r
                for r in group if r.is_live}
        mine = live.get("out").forward_actions if "out" in live else (
            live["in"].back_actions if "in" in live else [])
        theirs = live.get("in").forward_actions if "in" in live else (
            live["out"].back_actions if "out" in live else [])
        for r in group:
            d = as_dict(r)
            d["direction"] = "out" if r.from_project_id == project_id else "in"
            item["rows"].append(d)
        item["mine_in_other"] = list(mine or [])
        item["other_in_mine"] = list(theirs or [])
        out.append(item)
    return out


def link_targets(db: Session, project_id: str, user_id: str) -> list[dict]:
    """The projects this person could link `project_id` to, each with what would
    happen (GRPH-3667). Only projects the person can already read are named.

    `standing` is `you_own` (you own both projects: live at once), `owner_asked` (a
    request goes to an owner of each project you do not own) or `cannot` with a `reason`."""
    from app.security import authz

    out = []
    for pid in authz.readable_project_ids(db, user_id):
        if pid == project_id:
            continue
        proj = db.get(Project, pid)
        if proj is None or proj.archived_at is not None:
            continue
        entry = {"project_id": pid, "name": proj.name, "standing": "owner_asked", "reason": None}
        try:
            _refuse_across_organizations(db, project_id, pid)
        except Validation as e:
            entry.update(standing="cannot", reason=str(e))
            out.append(entry)
            continue
        if not authz.can_write(db, user_id, pid):
            entry.update(standing="cannot", reason=f"you have read-only access to {proj.name}")
        else:
            row = _existing(db, project_id, pid)
            if row is not None and row.removed_at is None and row.consent == "requested":
                entry.update(standing="cannot", reason=f"a request to {proj.name} is waiting")
            elif row is not None and row.removed_at is None and row.consent == "live":
                entry.update(standing="cannot", reason=f"already linked to {proj.name}")
            elif row is not None and row.consent == "declined":
                try:
                    _refuse_if_declined_too_soon(row)
                except Validation as e:
                    entry.update(standing="cannot", reason=str(e))
            if entry["standing"] == "owner_asked" and _owns(db, user_id, pid) \
                    and _owns(db, user_id, project_id):
                entry["standing"] = "you_own"
        out.append(entry)
    out.sort(key=lambda e: (e["name"] or "").lower())
    return out


# ---- contracts and link rules (GRPH-2580) ------------------------------------
# A contract is a document owned by the link's `to` project. The linking side
# can read it and can file a change; it cannot write the row. A link rule on
# the linking project narrows the default acts and never widens them.

DEFAULT_ACTS = ("read", "file", "dependency", "edit", "withdraw", "note")
_DEFAULT = frozenset(DEFAULT_ACTS)

_CONTRACT_TOUCH = "backend/app/services/project_links.py"


def _documents():
    from app.services import documents as documents_svc
    return documents_svc


def _is_signed(doc, link) -> bool:
    """True when this version's text is what both owners signed (GRPH-3673). A contract
    written before signing, or by a later edit, reads as not signed."""
    if doc is None or link is None:
        return False
    from sqlalchemy import select
    from sqlalchemy.orm import object_session

    from app.models import ContractNegotiation, ContractSignature

    db = object_session(link)
    if db is None:
        return False
    return db.scalar(select(ContractSignature.id).join(
        ContractNegotiation, ContractNegotiation.id == ContractSignature.negotiation_id
    ).where(
        ContractNegotiation.link_id == link.id, ContractNegotiation.state == "signed",
        ContractSignature.cleared_at.is_(None),
        ContractSignature.contract_hash == doc.content_hash).limit(1)) is not None


def _contract_payload(doc, link, *, attached: bool, reason: str) -> dict:
    """Every key, including the nulls. A missing contract is `attached: false`
    and a reason, never a body that was not looked up."""
    body = None
    if doc is not None:
        body = _documents().body_text(doc)
    return {
        "signed": _is_signed(doc, link),
        "attached": attached,
        "reason": reason,
        "id": doc.id if doc is not None else None,
        "version": doc.version if doc is not None else None,
        "content_hash": doc.content_hash if doc is not None else None,
        "body": body,
        "project_id": link.to_project_id if link is not None else None,
        "link_id": link.id if link is not None else None,
    }


def _empty_contract(reason: str, link=None) -> dict:
    return _contract_payload(None, link, attached=False, reason=reason)


def load_contract(db: Session, link: ProjectLink, *, missing: str = "raise"):
    """The governing contract document, or None when the link carries none.

    `contract_spec_ids` naming a document that is not there is not "no contract".
    `missing="raise"` says which document is gone. `missing="soft"` returns None
    so a hold on every item read does not raise.
    """
    ids = [i for i in (link.contract_spec_ids or []) if isinstance(i, str) and i]
    if not ids:
        return None
    from app.models import Document

    doc = db.get(Document, ids[-1])
    if doc is None or doc.kind != "contract" or not doc.governing:
        if missing == "raise":
            raise NotFound(
                f"contract document {ids[-1]} is not on the link {link.id}")
        return None
    return doc


def resolve_live(db: Session, home: str, other: str, link_id: str | None = None) -> ProjectLink:
    """The one live link between these projects.

    Both directions live is ambiguous until `link_id` names one. A removed row
    is the gone sentence, not a missing link and not an empty contract.
    """
    other = (other or "").strip()
    if not other:
        raise Validation("counterparty_project_id is required")
    if home == other:
        raise Validation("a project cannot contract with itself")
    forward = find(db, home, other)
    backward = find(db, other, home)
    live = [r for r in (forward, backward) if r is not None and r.is_live]
    if link_id:
        match = next((r for r in live if r.id == link_id), None)
        if match is None:
            gone = next((r for r in (forward, backward)
                         if r is not None and r.id == link_id), None)
            if gone is not None:
                raise NotFound(_gone(gone.from_project_id, gone.to_project_id))
            raise NotFound(f"no live link {link_id} between {home} and {other}")
        return match
    if len(live) > 1:
        raise Validation(
            f"both directions between {home} and {other} are live; pass link_id",
            hint="name the link whose contract you mean",
        )
    if len(live) == 1:
        return live[0]
    for row in (forward, backward):
        if row is not None and row.removed_at is not None:
            raise NotFound(_gone(row.from_project_id, row.to_project_id))
    for row in (forward, backward):
        if row is not None:
            raise NotFound(filing_state(row))
    raise NotFound(_absent(home, other))


def contract_between(db: Session, home: str, other: str, link_id: str | None = None) -> dict:
    """The contract either end reads. Same body from both sides.

    The linking side is a read through the link. An adopted rule that drops
    `read` refuses that call and names itself. The owning side is not that read.
    """
    link = resolve_live(db, home, other, link_id)
    if home == link.from_project_id:
        from app.security.authz import refuse_if_narrowed

        refuse_if_narrowed(db, link, "read")
    doc = load_contract(db, link, missing="raise")
    if doc is None:
        return _empty_contract("the link carries no contract", link)
    return _contract_payload(
        doc, link, attached=True,
        reason=f"the contract on the link from {link.from_project_id} to {link.to_project_id}",
    )


def contract_for_filed_item(db: Session, item) -> dict:
    """The contract on the link this item was filed through.

    Always a dict. An ordinary item is not this function's answer — the brief
    omits the key when `filed_from_project_id` is null. A filed item with no
    contract says so; it does not omit the field.
    """
    home = item.filed_from_project_id
    if not home:
        return _empty_contract("no link")
    link = find(db, home, item.project_id)
    if link is None:
        return _empty_contract("no link")
    if link.removed_at is not None:
        return _empty_contract("the link is gone", link)
    doc = load_contract(db, link, missing="soft")
    ids = [i for i in (link.contract_spec_ids or []) if isinstance(i, str) and i]
    if doc is None and ids:
        return _empty_contract(
            f"contract document {ids[-1]} is not on the link {link.id}", link)
    if doc is None:
        return _empty_contract("the link carries no contract", link)
    return _contract_payload(
        doc, link, attached=True,
        reason=f"the contract on the link from {link.from_project_id} to {link.to_project_id}",
    )


def _point_at(link: ProjectLink, doc_id: str) -> None:
    ids = [i for i in (link.contract_spec_ids or []) if isinstance(i, str)]
    if ids == [doc_id]:
        return
    link.contract_spec_ids = [doc_id]


def put_contract(
    db: Session, *, home_project_id: str, counterparty_project_id: str, body: str,
    link_id: str | None = None, agent_id: str | None = None, key_id: str | None = None,
    user_id: str | None = None, reporter: dict | None = None,
) -> dict:
    """Write the contract, or file the change on the project that owns it.

    The `to` side of the link owns the document and stores a new version. The
    `from` side does not write it: the call files a fix there carrying the
    proposed text, unless an adopted rule drops `file`. The same body is not a
    new version and files nothing; that reply is a read, so a rule that drops
    `read` refuses it. An empty body is refused on both sides.
    """
    link = resolve_live(db, home_project_id, counterparty_project_id, link_id)
    if not (body or "").strip():
        raise Validation("body is empty", hint="a contract needs text")
    owner = home_project_id == link.to_project_id
    if owner:
        doc, wrote = _documents().write_contract_version(
            db, project_id=link.to_project_id, set_id=link.id, body=body,
            created_by=(f"user:{user_id}" if user_id else
                        f"agent:{agent_id}" if agent_id else f"key:{key_id or ''}"),
        )
        _point_at(link, doc.id)
        db.commit()
        db.refresh(doc)
        db.refresh(link)
        reason = (
            f"wrote contract version {doc.version}" if wrote else "the contract is unchanged")
        return {
            "edited": wrote,
            "reason": reason,
            "contract": _contract_payload(doc, link, attached=True, reason=reason),
            "filed": None,
            "audit": wrote,
            "audit_action": "put_contract",
            "audit_from": link.from_project_id,
            "audit_to": link.to_project_id,
        }
    from app.hashing import content_hash
    from app.security.authz import refuse_if_narrowed

    current = load_contract(db, link, missing="soft")
    if current is not None and current.content_hash == content_hash(body or ""):
        # Nothing is filed. The reply carries the body, so this is a read.
        refuse_if_narrowed(db, link, "read")
        reason = "the contract is unchanged"
        return {
            "edited": False,
            "reason": reason,
            "contract": _contract_payload(current, link, attached=True, reason=reason),
            "filed": None,
            "audit": False,
            "audit_action": "propose_contract",
            "audit_from": link.from_project_id,
            "audit_to": link.to_project_id,
        }
    refuse_if_narrowed(db, link, "file")
    from app.services import items as items_svc

    proposed = (body or "").strip()
    who = (f"user:{user_id}" if user_id else f"agent:{agent_id}" if agent_id
           else f"key:{key_id or ''}")
    description = (
        f"Proposed contract for the link from {link.from_project_id} "
        f"to {link.to_project_id}.\n\n"
        f"Proposed by: {who}\nThrough link: {link.id}\n\n{proposed}\n\n"
        "## Acceptance\n"
        "- the linked project adopts this contract text, or records why it does not\n"
    )
    item = items_svc.create_item(
        db, title="Proposed contract change", description=description, kind="fix",
        project_id=link.to_project_id, touchpoints=[_CONTRACT_TOUCH],
        agent_create=True, status="backlog",
        through_link={"project_id": link.from_project_id, "agent_id": agent_id, "key_id": key_id},
        reporter=reporter or {"name": "Agent", "handle": "mcp", "avatar": "#a78bfa"},
    )
    reason = (
        f"{'a person' if user_id else 'an agent'} on {link.from_project_id} cannot edit the contract; "
        f"the change was filed on {link.to_project_id}")
    contract = (
        _contract_payload(
            current, link, attached=True,
            reason=f"the contract on the link from {link.from_project_id} "
                   f"to {link.to_project_id}")
        if current is not None else _empty_contract("the link carries no contract", link)
    )
    return {
        "edited": False,
        "reason": reason,
        "contract": contract,
        "filed": {"id": item.key, "project_id": item.project_id, "title": item.title},
        "audit": True,
        "audit_action": "propose_contract",
        "audit_from": link.from_project_id,
        "audit_to": link.to_project_id,
    }


def _live_outbound(db: Session, project_id: str) -> list[ProjectLink]:
    return list(db.scalars(select(ProjectLink).where(
        ProjectLink.from_project_id == project_id,
        ProjectLink.removed_at.is_(None),
        ProjectLink.consent == "live",
    )))


def _stamp_map(db: Session, links: list[ProjectLink]) -> dict:
    out = {}
    for link in links:
        doc = load_contract(db, link, missing="soft")
        if doc is None:
            continue
        out[link.id] = {
            "spec_id": doc.id,
            "version": str(doc.version),
            "content_hash": doc.content_hash,
        }
    return out


def stamp_started(db: Session, item) -> bool:
    """Record the contracts this item is starting against. Once, and not committed.

    A filed item stamps the inbound link it was filed through. Any other item
    stamps the governing contracts of its project's live outbound links. No
    governing contract leaves the column null: a later first version is not a
    hold. Returns whether it wrote.
    """
    if item is None or item.contract_at_start is not None:
        return False
    if item.filed_from_project_id:
        link = find(db, item.filed_from_project_id, item.project_id)
        links = [link] if link is not None and link.removed_at is None else []
    else:
        links = _live_outbound(db, item.project_id)
    stamped = _stamp_map(db, links)
    if not stamped:
        return False
    item.contract_at_start = stamped
    return True


def acknowledge_contracts(db: Session, item) -> None:
    """Mark each stamped live link's current hash as read. Does not commit.

    A contract that is no longer on the link is acknowledged as "" so a missing
    document does not flag again until a new body appears. A removed link is
    skipped: it is not a version change.
    """
    if not item.contract_at_start:
        return
    ack = {}
    for link_id in item.contract_at_start:
        link = db.get(ProjectLink, link_id)
        if link is None or link.removed_at is not None:
            continue
        doc = load_contract(db, link, missing="soft")
        ack[link_id] = doc.content_hash if doc is not None else ""
    item.contract_ack = ack


def contract_holds(db: Session, item) -> list[dict]:
    """Contract versions this in-flight item started against that have since moved.

    Empty when there is no stamp, the item is done, the link was removed, the
    hash is still the one it started against, or the holder has acknowledged
    the current hash. A governing contract that disappeared is a hold until
    acknowledged, and the reason says it is no longer on the link.
    """
    if item is None or item.status == "done" or not item.contract_at_start:
        return []
    ack = item.contract_ack or {}
    out = []
    for link_id, stamp in item.contract_at_start.items():
        if not isinstance(stamp, dict):
            continue
        link = db.get(ProjectLink, link_id)
        if link is None or link.removed_at is not None:
            continue
        doc = load_contract(db, link, missing="soft")
        started = str(stamp.get("version") or "")
        ack_hash = ack.get(link_id)
        if doc is None:
            if ack_hash == "":
                continue
            out.append({
                "link_id": link_id,
                "from_project_id": link.from_project_id,
                "to_project_id": link.to_project_id,
                "started_against": started,
                "version": "",
                "spec_id": stamp.get("spec_id"),
                "content_hash": "",
                "reason": (
                    f"the contract on the link from {link.from_project_id} "
                    f"to {link.to_project_id} is no longer on the link"),
            })
            continue
        if ack_hash == doc.content_hash or stamp.get("content_hash") == doc.content_hash:
            continue
        out.append({
            "link_id": link_id,
            "from_project_id": link.from_project_id,
            "to_project_id": link.to_project_id,
            "started_against": started,
            "version": str(doc.version),
            "spec_id": doc.id,
            "content_hash": doc.content_hash,
            "reason": (
                f"the contract on the link from {link.from_project_id} "
                f"to {link.to_project_id} moved from version {started} to {doc.version}"),
        })
    return out


def validate_link_rule(db: Session, project_id: str, params: dict) -> ProjectLink:
    """A link rule narrows the default acts and names a live outbound link.

    An act outside the default is a widen, refused for a person and an agent.
    An allow list of every default act changes nothing, so it is refused too.
    An empty list is a real narrowing: the link allows nothing.
    """
    if not isinstance(params, dict):
        raise Validation("link_reach params must be an object")
    allow = params.get("allow")
    if not isinstance(allow, list) or any(not isinstance(a, str) or not a for a in allow):
        raise Validation(
            "link_reach allow must be a list of acts",
            hint="name acts from " + ", ".join(DEFAULT_ACTS),
        )
    outside = [a for a in allow if a not in _DEFAULT]
    if outside:
        raise Validation(
            f"a link rule cannot widen reach with {', '.join(outside)}; "
            f"it only narrows {', '.join(DEFAULT_ACTS)}",
            hint="drop the act that is not one of the default link acts",
        )
    if set(allow) >= _DEFAULT:
        raise Validation(
            "a link rule narrows; naming every default act leaves the link unchanged",
            hint="omit at least one of " + ", ".join(DEFAULT_ACTS),
        )
    to = params.get("to_project_id")
    if not isinstance(to, str) or not to.strip():
        raise Validation("link_reach needs to_project_id")
    target = to.strip()
    link = find(db, project_id, target)
    if link is None or link.removed_at is not None:
        raise Validation(
            f"no live link from {project_id} to {target}",
            hint="adopt the link rule on the linking project, against a live link",
        )
    return link


def attach_rule(db: Session, link: ProjectLink, rule_id: str) -> None:
    """Record the rule on the link. A second attach of the same id changes nothing."""
    ids = [i for i in (link.rule_spec_ids or []) if isinstance(i, str)]
    if rule_id in ids:
        return
    link.rule_spec_ids = [*ids, rule_id]


def _active_link_rules(db: Session, link: ProjectLink) -> list[tuple[str, frozenset]]:
    """Active attached `link_reach` rules for this direction, each as (rule id, allow).

    An observing rule does not narrow. A rule that is not on `rule_spec_ids`
    does not narrow. An allow entry outside the default is ignored, so a stored
    list cannot widen what the link already allows.
    """
    ids = {i for i in (link.rule_spec_ids or []) if isinstance(i, str)}
    if not ids:
        return []
    from app.services import custom_rules

    out = []
    for row in custom_rules.rows_for_project(db, link.from_project_id):
        if row.rule_id not in ids or row.primitive != "link_reach" or row.state != "active":
            continue
        params = row.params or {}
        if params.get("to_project_id") != link.to_project_id:
            continue
        allow = params.get("allow")
        if not isinstance(allow, list):
            continue
        out.append((row.rule_id, frozenset(a for a in allow if a in _DEFAULT)))
    return out


def narrowed(db: Session, link: ProjectLink, act: str) -> tuple[str, str] | None:
    """`(rule_id, hint)` when an adopted link rule excludes `act`, else None.

    No attached active rule means the default reach stands. The rule id is the
    first rule whose allow list does not contain the act. The hint names that
    rule and the acts the intersection still allows.
    """
    rules = _active_link_rules(db, link)
    if not rules:
        return None
    effective = set(_DEFAULT)
    for _, allow in rules:
        effective &= allow
    if act in effective:
        return None
    remaining = ", ".join(a for a in DEFAULT_ACTS if a in effective) or "nothing"
    for rule_id, allow in rules:
        if act not in allow:
            return rule_id, (
                f"{rule_id} narrows the link to {remaining}; {act} is outside that allow list")
    rule_id = rules[0][0]
    return rule_id, f"{rule_id} narrows the link to {remaining}; {act} is outside that allow list"
