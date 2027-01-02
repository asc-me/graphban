"""Typed-link service (minimal — the Links graph UI lands in Phase 4)."""
# area: core
from __future__ import annotations

import uuid
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone

from sqlalchemy import Select, delete, or_, select, update
from sqlalchemy.orm import Session

from app.errors import NotFound, Refused
from app.models import Event, Item, Link, Organization, Prd, PrdLink, Project, ProjectLink, utcnow
from app.security.authz import Forbidden
from app.services import events as events_svc
from app.services import keys

LINK_TYPES = ["dependency", "code", "semantic", "tag", "found_during", "fixes"]
DEPENDENCY_CYCLE_RULE = "plan.dependency_links_are_acyclic"

#: GRPH-P121 "Fixes link". `a` fixes `b`: the link runs FROM the fix TO the item it repairs.
#: It is set explicitly — by `link_items` or by the call that files the fix — and never
#: inferred from a commit message, PR body or free text. A fix without one counts nowhere.
FIXES = "fixes"
#: How long after an item's first sign-off (or a fix being done) a later fix still counts
#: against it. Measured by the later fix's `created_at`, not by when the link was added.
FIXES_WINDOW = timedelta(days=30)


def _note_sync(db: Session, ends: list[str], project_id: str | None) -> None:
    """Queue both ends of a changed link for the team sync (GRPH-3444)."""
    from app.services import project_sync_outbox as outbox

    outbox.note_link_change(db, project_id=project_id, ends=ends)


def create_link(
    db: Session, *, a: str, b: str, type_: str = "dependency", reason: str = "",
    confidence: float = 1.0, project_id: str = "core",
) -> Link:
    if type_ not in LINK_TYPES:
        raise ValueError(f"invalid link type: {type_}")
    if type_ == FIXES and a == b:
        raise ValueError("a fixes link joins a fix to a different item; an item cannot fix itself")
    if type_ == "dependency":
        # GRPH-2114. Two dependency links pointing at each other (GRPH-2107 <-> GRPH-2108)
        # leave neither item ever ready, and the drain stalls until a person finds the edge.
        path = dependency_path(db, b, a)
        if path is not None:
            raise Refused(
                409,
                f"{cycle_message(db, path, a, b)}. Nothing was written.",
                rule_id=DEPENDENCY_CYCLE_RULE,
                hint="remove the reversed dependency with unlink_items if it is the wrong one",
            )
    link = Link(project_id=project_id, a=a, b=b, type=type_, reason=reason, confidence=confidence)
    db.add(link)
    _note_sync(db, [a, b], project_id)
    db.commit()
    db.refresh(link)
    if type_ == "dependency":
        _recheck_negotiations(db, a, b)
    return link


def _recheck_negotiations(db: Session, a: str, b: str) -> None:
    """A dependency between items of two projects may be shared work on a link (GRPH-3669)."""
    from app.services import negotiations

    projects = set(db.scalars(select(Item.project_id).where(Item.id.in_((a, b)))))
    if len(projects) == 2:
        for pid in projects:
            negotiations.recheck_project(db, pid)


def _aware(when: datetime) -> datetime:
    return when if when.tzinfo is not None else when.replace(tzinfo=timezone.utc)


def _in_window(filed: datetime | None, anchor: datetime) -> bool:
    """Filed strictly after `anchor` and no more than `FIXES_WINDOW` after it. A fix filed
    before the anchor is not a fix after it; one filed on day 31 is outside the window."""
    if filed is None:
        return False
    filed, anchor = _aware(filed), _aware(anchor)
    return anchor < filed <= anchor + FIXES_WINDOW


def fixes_against(db: Session, targets) -> dict[str, list[tuple[str, datetime]]]:
    """For each target item id, the fixes linked to it by a DIRECT `fixes` link, as
    (fix id, fix created_at). No transitive closure: a fix of a fix is the first fix's, never
    the original target's. A link removed and added again is one fix (the pair is deduped)."""
    targets = list(targets)
    out: dict[str, list[tuple[str, datetime]]] = {t: [] for t in targets}
    if not targets:
        return out
    seen: set[tuple[str, str]] = set()
    rows = db.execute(
        select(Link.b, Link.a, Item.created_at).join(Item, Item.id == Link.a)
        .where(Link.type == FIXES, Link.b.in_(targets))).all()
    for target, fix, created in rows:
        if (target, fix) in seen:
            continue
        seen.add((target, fix))
        out[target].append((fix, created))
    return out


def fixes_after_signoff(db: Session, first_signoffs: dict[str, datetime]) -> dict[str, int]:
    """How many fixes were filed against each signed-off item within `FIXES_WINDOW` of its
    FIRST sign-off. The caller supplies that first sign-off per item; a later sign-off does
    not move it. Only direct `fixes` links count."""
    linked = fixes_against(db, first_signoffs)
    return {item: sum(1 for _, filed in linked[item] if _in_window(filed, at))
            for item, at in first_signoffs.items()}


def fixes_refixed(db: Session, done_fixes: dict[str, datetime]) -> set[str]:
    """The fixes in `done_fixes` (fix id -> its done time) that needed another fix: a later
    fix, filed after the original was done and no more than `FIXES_WINDOW` after it, links
    `fixes` to the original itself or to an item the original fixes. Each link in a chain is
    judged on its own window; the original fix is what is counted, never the later one."""
    if not done_fixes:
        return set()
    # What each original fixes, so a later fix of the same target counts too.
    targets: dict[str, set[str]] = {f: set() for f in done_fixes}
    for fix, target in db.execute(select(Link.a, Link.b).where(
            Link.type == FIXES, Link.a.in_(list(done_fixes)))).all():
        targets[fix].add(target)
    linked = fixes_against(db, set(done_fixes) | {t for ts in targets.values() for t in ts})
    out: set[str] = set()
    for orig, done in done_fixes.items():
        later = linked[orig] + [row for t in targets[orig] for row in linked[t]]
        if any(fix != orig and _in_window(filed, done) for fix, filed in later):
            out.add(orig)
    return out


def dependency_path(db: Session, start: str, target: str) -> list[str] | None:
    """The chain of dependency links from `start` to `target`, both ends included, or None
    when `target` is not reachable. Breadth-first, so the path returned is a shortest one."""
    if start == target:
        return [start]
    parent: dict[str, str] = {start: start}
    frontier = [start]
    while frontier:
        rows = db.execute(select(Link.a, Link.b).where(
            Link.type == "dependency", Link.a.in_(frontier))).all()
        frontier = []
        for src, dst in rows:
            if dst in parent:
                continue
            parent[dst] = src
            if dst == target:
                path = [dst]
                while path[-1] != start:
                    path.append(parent[path[-1]])
                return list(reversed(path))
            frontier.append(dst)
    return None


def _label(db: Session, item_id: str) -> str:
    item = db.get(Item, item_id)
    return item.key if item is not None else item_id


def cycle_message(db: Session, path: list[str], a: str, b: str) -> str:
    """'B → … → A already exists; a dependency A → B would form a cycle', by display key."""
    chain = " → ".join(_label(db, i) for i in path)
    return (f"{chain} already exists; a dependency {_label(db, a)} → {_label(db, b)} "
            "would form a cycle")


def delete_link(
    db: Session, *, a: str, b: str, type_: str | None = None, project_id: str | None = None,
) -> int:
    """Remove the directed (a, b) link(s) — the inverse of create_link. Omit `type_` to
    remove every link type for that pair; scope by `project_id` when given. Idempotent:
    returns the number of links removed (0 if the link never existed)."""
    stmt = delete(Link).where(Link.a == a, Link.b == b)
    if type_ is not None:
        stmt = stmt.where(Link.type == type_)
    if project_id is not None:
        stmt = stmt.where(Link.project_id == project_id)
    removed = db.execute(stmt).rowcount or 0
    if removed:
        _note_sync(db, [a, b], project_id)
    db.commit()
    return removed


def depends_on_keys(db: Session, items: list[Item]) -> dict[str, list[str]]:
    """Rendered keys each item depends on, keyed by stored item id (GRPH-3612).

    A dependency link runs from the dependent (`a`) to the item it needs (`b`). Every
    asked item is in the answer: an empty list means this read looked and found none,
    which is not the same as a payload that never carried the field."""
    out: dict[str, list[str]] = {item.id: [] for item in items}
    if not items:
        return out
    ids = list(out)
    rows = list(db.scalars(select(Link).where(Link.type == "dependency", Link.a.in_(ids))))
    far_ids = {link.b for link in rows}
    # Only the columns the rendered key needs. Loading the far Item would pull evidence
    # onto a one-row search page (test_one_row_costs_one_row).
    far: dict[str, str] = {}
    if far_ids:
        from app.tagging import render
        for item_id, number, tag in db.execute(
                select(Item.id, Item.number, Project.tag)
                .join(Project, Project.id == Item.project_id)
                .where(Item.id.in_(far_ids))):
            far[item_id] = render(tag, "item", number)
    for link in rows:
        out[link.a].append(far.get(link.b, link.b))
    for key in out:
        out[key] = sorted(set(out[key]))
    return out


def list_links(db: Session, project_id: str | None = None) -> list[Link]:
    """Links touching `project_id` — by either ENDPOINT, not by the row's own project, so a
    cross-project edge shows on both sides (GRPH-1063). Request-endpoint links still match on
    the row's project, which is where they were always written."""
    stmt = select(Link)
    if project_id:
        stmt = stmt.where(_touching(project_id))
    return list(db.scalars(stmt.order_by(Link.id)).all())


def _touching(project_id: str):
    mine = select(Item.id).where(Item.project_id == project_id)
    return or_(Link.project_id == project_id, Link.a.in_(mine), Link.b.in_(mine))


class Endpoints:
    """Link endpoints read together, rendered as `items.render_ref` renders one (GRPH-2796).

    `ids` is a collection of stored ids or a one-column select of them. The items and the
    requests are read in one statement each, plus one for their projects, and held here: the
    identity map is weak and would drop a row between two uses. Accepted PRD links are read
    once, and only when an endpoint is outside `readable`. `readable=None` means the caller
    decided the viewer may see everything. `items` is rows the caller already read for `ids`."""

    def __init__(self, db: Session, ids, readable: list[str] | None, *,
                 items: dict[str, Item] | None = None) -> None:
        from sqlalchemy.orm import selectinload

        from app.models import Request

        self._readable = None if readable is None else set(readable)
        self.items: dict[str, Item] = {}
        self.requests: dict[str, Request] = {}
        self._visible_prds: set[str] = set()
        named = not isinstance(ids, Select)
        if named:
            ids = set(ids)
            if not ids:
                return
        self.items = items if items is not None else {i.id: i for i in db.scalars(
            select(Item).options(selectinload(Item.project)).where(Item.id.in_(ids)))}
        wanted = ids - self.items.keys() if named else ids
        if not named or wanted:
            self.requests = {r.id: r for r in db.scalars(
                select(Request).options(selectinload(Request.project))
                .where(Request.id.in_(wanted)))}
        if self._readable is None:
            return
        far = {i.prd_id for i in self.items.values()
               if i.prd_id and i.project_id not in self._readable}
        if far:
            for link in db.scalars(select(PrdLink).where(
                    PrdLink.status == "accepted",
                    or_(PrdLink.prd_a_id.in_(far), PrdLink.prd_b_id.in_(far)))):
                if link.project_b_id in self._readable:
                    self._visible_prds.add(link.prd_a_id)
                if link.project_a_id in self._readable:
                    self._visible_prds.add(link.prd_b_id)

    def _in_scope(self, row) -> bool:
        return self._readable is None or row.project_id in self._readable

    def ref(self, stored_id: str) -> str:
        from app.services import items as items_svc

        row = self.items.get(stored_id) or self.requests.get(stored_id)
        if row is None:
            return stored_id
        if self._in_scope(row) or self.far(stored_id) is not None:
            return row.key
        return items_svc.HIDDEN_REF

    def far(self, stored_id: str) -> Item | None:
        """The item when it is outside `readable` and an accepted PRD link shows its id, title
        and status (GRPH-1993, `prd_link_visible`); else None."""
        item = self.items.get(stored_id)
        if item is None or self._in_scope(item) or item.prd_id not in self._visible_prds:
            return None
        return item

    def status(self, stored_id: str) -> str | None:
        """An item's status when its project is in scope, else None."""
        item = self.items.get(stored_id)
        return item.status if item is not None and self._in_scope(item) else None


def list_links_rendered(db: Session, project_id: str | None, readable: list[str]) -> list[dict]:
    """`list_links` as the Links page renders it: each endpoint under its project's current
    tag, or `items.HIDDEN_REF` outside the viewer's `readable` scope, and `b_status` — the far
    endpoint's status when it is an item the viewer can read (GRPH-1063).

    Batched (GRPH-2212). It rendered each endpoint with `items.render_ref`, a `db.get` per
    endpoint plus a lazy load of its project, and a third read for `b_status`: 5,004
    statements for 1,000 links, 15.8 s on the box. `Endpoints` reads them together."""
    rows = list_links(db, project_id)
    if not rows:
        return []
    ends = select(Link.a).union(select(Link.b))
    if project_id:
        ends = select(Link.a).where(_touching(project_id)).union(
            select(Link.b).where(_touching(project_id)))
    ends = ends.subquery()
    seen = Endpoints(db, select(ends.c[0]), readable)
    return [
        {"id": l.id, "a": seen.ref(l.a), "b": seen.ref(l.b), "type": l.type,
         "confidence": l.confidence, "reason": l.reason, "b_status": seen.status(l.b)}
        for l in rows
    ]


def link_endpoints(
    db: Session, a: str, b: str, *, readable: list[str], writable: list[str],
) -> tuple[Item, Item]:
    """The scope rule for writing or removing an item link (GRPH-1063). Returns both items.

    A link joins two items the caller can READ, in projects of ONE organization; the source
    `a` (the dependent, for a dependency) must also be writable, since the link is stored in
    its project. Projects with no org (self-host, unlinked) are one org of their own, so any
    two readable ones may link. A linked box never reaches here: `link_items`/`unlink_items`
    are proxied to the cloud, which applies this same rule inside the org.

    Cross-org is REFUSED, not filtered, and the refusal is identical whether the far item is in
    another org, unreadable, or does not exist — anything else tells a caller which ids are
    real in a tenant they are not in. That is also why a missing id is not a `not_found` here.
    """
    pair = (a, b)
    found = [db.get(Item, keys.resolve_item(db, ref) or ref) for ref in pair]
    for ref, item in zip(pair, found):
        if item is None or item.project_id not in readable:
            # GRPH-1993: an accepted PRD link makes the far PRD's items linkable by metadata.
            if (item is not None and ref == b and found[0] is not None
                    and found[0].project_id in readable
                    and prd_link_grants(db, found[0], item)):
                continue
            raise _refused(a, b, ref)
    ia, ib = found
    if _org_of(db, ia.project_id) != _org_of(db, ib.project_id):
        raise _refused(a, b, b)
    if ia.project_id not in writable:
        raise Forbidden(
            f"item {a!r} is outside this key's write scope; a link is stored with its source",
            hint="link from an item you can write, or use a key with write access to it",
        )
    return ia, ib


def prd_link_grants(db: Session, near: Item, far: Item) -> bool:
    """True when `near` and `far` sit on the two PRDs of one ACCEPTED PRD link (GRPH-P104 S4).
    The grant is metadata-only: it never widens read access to bodies, evidence or comments."""
    if not near.prd_id or not far.prd_id or near.prd_id == far.prd_id:
        return False
    link = _pair_link(db, near.prd_id, far.prd_id)
    return link is not None and link.status == "accepted"


def accepted_prd_link_with(db: Session, prd_id: str, project_id: str) -> PrdLink | None:
    """An ACCEPTED PRD link joining `prd_id` to a PRD of `project_id`, or None (GRPH-3115).

    A pending, declined or unlinked link is not one. Lets that project edit `prd_id` across
    a live project link until it is approved (`authz.linked_prd_write`)."""
    return db.scalar(select(PrdLink).where(
        PrdLink.status == "accepted",
        or_((PrdLink.prd_a_id == prd_id) & (PrdLink.project_b_id == project_id),
            (PrdLink.prd_b_id == prd_id) & (PrdLink.project_a_id == project_id)),
    ).order_by(PrdLink.created_at, PrdLink.id).limit(1))


def prd_link_visible(db: Session, far: Item, readable: list[str]) -> bool:
    """True when `far` (outside `readable`) is on a PRD joined by an accepted PRD link to a PRD
    in a project the viewer reads — its id, title and status may then be shown."""
    if not far.prd_id:
        return False
    for link in db.scalars(select(PrdLink).where(
            PrdLink.status == "accepted",
            or_(PrdLink.prd_a_id == far.prd_id, PrdLink.prd_b_id == far.prd_id))):
        other = link.project_b_id if link.prd_a_id == far.prd_id else link.project_a_id
        if other in readable:
            return True
    return False


def _org_of(db: Session, project_id: str) -> str | None:
    return db.scalar(select(Project.org_id).where(Project.id == project_id))


def _refused(a: str, b: str, ref: str) -> Forbidden:
    return Forbidden(
        f"cannot link {a!r} and {b!r}: an item link joins two items you can read, inside one "
        f"organization, and {ref!r} is not one — it does not exist, you cannot read it, or it is "
        "in another organization (cross-org links are always refused)",
        hint="use search_items to find an item you can read in this organization",
    )


# ---- PRD links (GRPH-P104 S1) -------------------------------------------------------------
# Two PRDs in different projects of one org, joined by request and accept. The link's messages
# are the pair's one thread (services/threads.py).

PRD_LINK_STATUSES = ("pending", "accepted", "declined", "unlinked")


@dataclass
class Caller:
    """Who is acting, as the boundary resolved it. Services stay principal-free, so the router
    or MCP handler builds this from the key: its readable/writable projects, whether it is an
    agent, and the `label` / `owner` a message is signed with (never an email or seat id)."""
    readable: list[str] = field(default_factory=list)
    writable: list[str] = field(default_factory=list)
    is_agent: bool = False
    label: str = ""
    owner: str = ""

    @property
    def who(self) -> str:
        return f"{self.label} ({self.owner})" if self.is_agent and self.owner else (self.label or self.owner)


#: Rules a PRD-link refusal names (services/rules.py registers each).
PRD_LINK_ORG_RULE = "prd_links.one_org"
PRD_LINK_WRITE_RULE = "prd_links.write_access"
PRD_LINK_PERSON_RULE = "prd_links.person_decides"
NEEDS_PERSON = "needs_person"


def already_decided(detail: str) -> Refused:
    """The first decision wins; a later or concurrent one changes nothing."""
    return Refused(409, f"already_decided: {detail}", rule_id=PRD_LINK_PERSON_RULE,
                   hint="already_decided")


def _needs_person(message: str) -> None:
    """An agent tried an act the org reserves for a person. The hint is `needs_person`."""
    raise Refused(403, f"needs_person: {message}", rule_id=PRD_LINK_PERSON_RULE, hint=NEEDS_PERSON)


def _refuse_prd(a: str, b: str) -> None:
    # One message for a PRD in another org, one the caller cannot read, and one that does not
    # exist — anything else tells a caller which ids are real in a tenant they are not in.
    raise Refused(
        403,
        f"cannot link {a!r} and {b!r}: a PRD link joins two PRDs inside one organization, and "
        "one of them is not that — it does not exist, you cannot read it, or it is in another "
        "organization (cross-org links are always refused)",
        rule_id=PRD_LINK_ORG_RULE, hint="use a PRD id from another project of this organization")


def _no_link(link_id: str) -> NotFound:
    # A link the caller cannot see answers exactly as a missing one.
    return NotFound(f"no PRD link {link_id!r} that you can see",
                    hint="list the links on your PRD to find its id")


def _get_prd(db: Session, ref: str) -> Prd | None:
    return db.get(Prd, keys.resolve_prd(db, ref) or ref)


def get_prd_link(db: Session, link_id: str) -> PrdLink | None:
    return db.get(PrdLink, link_id)


def _pair_link(db: Session, x: str, y: str) -> PrdLink | None:
    return db.scalar(select(PrdLink).where(
        or_((PrdLink.prd_a_id == x) & (PrdLink.prd_b_id == y),
            (PrdLink.prd_a_id == y) & (PrdLink.prd_b_id == x))))


#: `decided_by` on a link a project link accepted (GRPH-2805); the id follows the prefix.
PROJECT_LINK_DECIDER = "project link "


def open_project_link(db: Session, x: str, y: str) -> ProjectLink | None:
    """The open project link between projects `x` and `y`, in either direction (GRPH-2805).

    Both sides agreed when the projects were first linked, so while that link is open a PRD
    link between them needs no second decision. A removed link (`removed_at` set) does not
    count. The oldest open direction is the one named."""
    return db.scalar(select(ProjectLink).where(
        ProjectLink.removed_at.is_(None), ProjectLink.consent == "live",
        or_((ProjectLink.from_project_id == x) & (ProjectLink.to_project_id == y),
            (ProjectLink.from_project_id == y) & (ProjectLink.to_project_id == x)),
    ).order_by(ProjectLink.created_at, ProjectLink.id).limit(1))


def _was_refused(db: Session, link: PrdLink) -> bool:
    """True when this pair was ever declined or unlinked (GRPH-2805).

    A re-request reopens the row as pending and clears its decision, so the row alone forgets.
    The audit ledger does not: the pair keeps one link id for life. Both projects are named
    because a re-request from the other side swaps which one is `project_b`, the ledger's."""
    if link.status in ("declined", "unlinked"):
        return True
    return db.scalar(select(Event.id).where(
        Event.project_id.in_((link.project_a_id, link.project_b_id)),
        Event.target_type == "prd_link", Event.target_id == link.id,
        Event.action.in_(("prd_link_decline", "prd_link_unlink"))).limit(1)) is not None


def _deciding_project_link(db: Session, link: PrdLink) -> ProjectLink | None:
    """The open project link that may stand in for a person's decision on `link`, or None.
    It never overrides a decline or an unlink: that pair waits for a person again."""
    pjl = open_project_link(db, link.project_a_id, link.project_b_id)
    return None if pjl is None or _was_refused(db, link) else pjl


def accepted_by_project_link(link: PrdLink) -> str | None:
    """The project link id that accepted `link` automatically, or None."""
    if link.status == "accepted" and (link.decided_by or "").startswith(PROJECT_LINK_DECIDER):
        return link.decided_by[len(PROJECT_LINK_DECIDER):]
    return None


def _accept_by_project_link(db: Session, link: PrdLink, pjl: ProjectLink) -> None:
    """Accept a pending `link` because `pjl` joins its two projects. Same first-decision-wins
    write as a person's accept; a link someone decided meanwhile is left as they decided it."""
    try:
        _decide_once(db, link, status="accepted", decided_by=PROJECT_LINK_DECIDER + pjl.id,
                     decision_reason=f"accepted automatically: project link {pjl.id} "
                     f"({pjl.from_project_id} to {pjl.to_project_id}) is open")
    except Refused:
        return
    # The project link decided, not the requester: audited as a system act naming it.
    events_svc.record_prd_link(db, None, action="prd_link_accept", link=link,
                               meta={"project_link": pjl.id, "automatic": True})
    from app.services import oversight
    oversight._clear_for_links(db, [link.id])


def request_prd_link(db: Session, caller: Caller, a: str, b: str, *, reason: str) -> PrdLink:
    """Request a link from PRD `a` (the caller's, writable) to PRD `b` (another project, same
    org, readable or not — a missing, unreadable or cross-org `b` all get the one refusal).

    One link per pair: a pending or accepted pair returns the existing link. A declined or
    unlinked one is reopened as pending under the same id, so its thread stays the pair's one
    thread.

    GRPH-2805: when the two projects have an open project link (either direction), the link
    comes back already accepted, naming that project link — nobody on the receiving side has
    to decide again. A still-pending pair is accepted the same way on a re-request. A pair that
    was ever declined or unlinked is not: its re-request waits for a person."""
    reason = (reason or "").strip()
    if not reason:
        raise ValueError("a link request needs a one-line reason")
    pa, pb = _get_prd(db, a), _get_prd(db, b)
    if pa is None or pb is None or pa.project_id not in caller.readable:
        _refuse_prd(a, b)
    if _org_of(db, pa.project_id) != _org_of(db, pb.project_id):
        _refuse_prd(a, b)
    # `b` is named by id, not read: the link shows its id/title/status to the pair only, and
    # the project must exist inside this org — which the org check above already settled.
    if pa.project_id == pb.project_id:
        raise ValueError("a PRD link joins PRDs in different projects")
    if pa.project_id not in caller.writable:
        raise Refused(
            403, f"PRD {a!r} is outside this key's write scope; a link is requested from a PRD "
            "you can write", rule_id=PRD_LINK_WRITE_RULE,
            hint="request the link from a PRD in a project you can write")
    existing = _pair_link(db, pa.id, pb.id)
    if existing is not None and existing.status in ("pending", "accepted"):
        pjl = _deciding_project_link(db, existing) if existing.status == "pending" else None
        if pjl is not None:
            _accept_by_project_link(db, existing, pjl)
        return existing
    # Read before the reopen below clears the decision from the row.
    pjl = (open_project_link(db, pa.project_id, pb.project_id) if existing is None
           else _deciding_project_link(db, existing))
    if existing is not None:
        existing.prd_a_id, existing.prd_b_id = pa.id, pb.id
        existing.project_a_id, existing.project_b_id = pa.project_id, pb.project_id
        existing.status, existing.reason = "pending", reason
        existing.decision_reason, existing.decided_by, existing.decided_at = "", "", None
        existing.requested_by = caller.who
        link = existing
    else:
        link = PrdLink(
            id="plk_" + uuid.uuid4().hex[:12], prd_a_id=pa.id, prd_b_id=pb.id,
            project_a_id=pa.project_id, project_b_id=pb.project_id, status="pending",
            reason=reason, requested_by=caller.who)
        db.add(link)
    db.commit()
    db.refresh(link)
    events_svc.record_prd_link(db, caller, action="prd_link_request", link=link,
                               meta={"reason": reason})
    if pjl is not None:
        _accept_by_project_link(db, link, pjl)
        return link
    # GRPH-2668: the receiving project hears about the request now — its Triage reads the
    # pending link directly, and its recipients get a bell notice before the stale sweep.
    from app.services import oversight
    oversight.raise_request_alerts(db, link)
    return link


def _pending_for_decision(db: Session, caller: Caller, link_id: str) -> PrdLink:
    link = db.get(PrdLink, link_id)
    # B's side only: anyone else (including A's side) gets the same answer as a missing link.
    if link is None or link.project_b_id not in caller.readable:
        raise _no_link(link_id)
    if link.status != "pending":
        raise already_decided(f"link {link_id} is {link.status}, not pending")
    if link.project_b_id not in caller.writable:
        raise Refused(403, "deciding a link needs write access to the receiving project",
                      rule_id=PRD_LINK_WRITE_RULE)
    return link


def _decide_once(db: Session, link: PrdLink, **values) -> None:
    """First decision wins (GRPH-P104 S2): the write is conditional on the link still being
    pending, so a concurrent second decision changes nothing and gets `already_decided`."""
    won = db.execute(update(PrdLink).where(PrdLink.id == link.id, PrdLink.status == "pending")
                     .values(decided_at=utcnow(), **values)).rowcount
    if not won:
        db.rollback()
        db.refresh(link)
        raise already_decided(f"link {link.id} is {link.status}, not pending")
    db.commit()
    db.refresh(link)
    if values.get("status") == "accepted":
        from app.services import negotiations
        for pid in {link.project_a_id, link.project_b_id}:
            negotiations.recheck_project(db, pid)


def accept_prd_link(db: Session, caller: Caller, link_id: str) -> PrdLink:
    """Accept on B's side. By default only a person may; the org setting
    `prd_link_accept_agents` lets a receiving agent too, and so does an open project link
    between the two projects (GRPH-2805: both sides agreed when they linked), unless the pair was
    ever declined or unlinked. An agent refused
    here gets `needs_person` and the link stays pending for a person."""
    link = _pending_for_decision(db, caller, link_id)
    pjl = None
    if caller.is_agent:
        allowed = db.scalar(select(Organization.prd_link_accept_agents).where(
            Organization.id == _org_of(db, link.project_b_id)))
        if not allowed:
            pjl = _deciding_project_link(db, link)
        if not allowed and pjl is None:
            _needs_person(f"link {link_id} is waiting for a person with write access to the "
                          "receiving project; this organization does not let an agent accept "
                          "and no open project link between the two projects decides it (there "
                          "is none, or this pair was declined or unlinked before)")
    _decide_once(db, link, status="accepted", decided_by=caller.who,
                 **({"decision_reason": f"accepted under open project link {pjl.id}"}
                    if pjl is not None else {}))
    events_svc.record_prd_link(db, caller, action="prd_link_accept", link=link,
                               meta={"project_link": pjl.id} if pjl is not None else None)
    from app.services import oversight
    oversight._clear_for_links(db, [link.id])
    return link


def decline_prd_link(db: Session, caller: Caller, link_id: str, *, reason: str) -> PrdLink:
    """Decline on B's side, with a reason. Same authority as accept."""
    reason = (reason or "").strip()
    if not reason:
        raise ValueError("a decline needs a reason")
    link = _pending_for_decision(db, caller, link_id)
    if caller.is_agent and not db.scalar(select(Organization.prd_link_accept_agents).where(
            Organization.id == _org_of(db, link.project_b_id))):
        _needs_person(f"link {link_id} is decided by a person in this organization")
    _decide_once(db, link, status="declined", decided_by=caller.who, decision_reason=reason)
    events_svc.record_prd_link(db, caller, action="prd_link_decline", link=link,
                               meta={"reason": reason})
    from app.services import oversight
    oversight._clear_for_links(db, [link.id])
    return link


def unlink_prd_link(db: Session, caller: Caller, link_id: str) -> PrdLink:
    """A person with write access on either side unlinks. The thread becomes read-only and is
    kept. Idempotent on an already-unlinked link."""
    link = db.get(PrdLink, link_id)
    if link is None or not ({link.project_a_id, link.project_b_id} & set(caller.readable)):
        raise _no_link(link_id)
    if caller.is_agent:
        _needs_person("unlinking is a person's act")
    if not ({link.project_a_id, link.project_b_id} & set(caller.writable)):
        raise Refused(403, "unlinking needs write access to either side's project",
                      rule_id=PRD_LINK_WRITE_RULE)
    if link.status != "unlinked":
        link.status, link.decided_by, link.decided_at = "unlinked", caller.who, utcnow()
        db.commit()
        db.refresh(link)
        events_svc.record_prd_link(db, caller, action="prd_link_unlink", link=link)
        from app.services import oversight
        oversight.withdraw_undecided(db, link)
        oversight._clear_for_links(db, [link.id])
    return link


def list_prd_links(db: Session, caller: Caller, prd: str | None = None) -> list[PrdLink]:
    """Links with at least one side in a project the caller reads, optionally for one PRD."""
    stmt = select(PrdLink).where(or_(PrdLink.project_a_id.in_(caller.readable),
                                     PrdLink.project_b_id.in_(caller.readable)))
    if prd:
        pid = keys.resolve_prd(db, prd) or prd
        stmt = stmt.where(or_(PrdLink.prd_a_id == pid, PrdLink.prd_b_id == pid))
    return list(db.scalars(stmt.order_by(PrdLink.created_at)).all())


def render_prd_link(db: Session, caller: Caller, link: PrdLink) -> dict:
    """The link as the caller sees it — never a body. A side the caller can read shows its id,
    title and status. The far side of an ACCEPTED link shows the same (the accepted link is the
    visibility grant, PRD S4); on a pending, declined or unlinked link it shows its id only, so
    requesting a link never reveals a PRD nobody on that side has agreed to share, and unlinking
    hides it again."""
    granted = link.status == "accepted"

    def side(prd_id: str, project_id: str) -> dict:
        p = db.get(Prd, prd_id)
        if p is None:
            return {"id": prd_id}
        if granted or project_id in caller.readable:
            return {"id": p.key, "title": p.title, "status": p.status}
        return {"id": p.key}
    return {"id": link.id, "status": link.status, "reason": link.reason,
            "decision_reason": link.decision_reason, "requested_by": link.requested_by,
            "decided_by": link.decided_by,
            "accepted_by_project_link": accepted_by_project_link(link),
            "from": side(link.prd_a_id, link.project_a_id),
            "to": side(link.prd_b_id, link.project_b_id),
            "created_at": link.created_at.isoformat() if link.created_at else None,
            "decided_at": link.decided_at.isoformat() if link.decided_at else None}
