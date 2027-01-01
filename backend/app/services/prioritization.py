"""Dependency-aware prioritization (feature C).

Readiness comes from the structured dependency graph (an item is blocked until every
item it depends on is done), not just the free-text `blocker`. Ready items are ranked by
a composite score: status, dependency fan-out (unblocks-many first), demand (request
votes rolled onto the linked item), effort, and staleness.
"""
# area: core
from __future__ import annotations

from dataclasses import dataclass, field
from datetime import timezone

from sqlalchemy import or_, select
from sqlalchemy.orm import Session, selectinload

from app.models import Item, Link, Request, utcnow
from app.services import items as items_svc


@dataclass
class Context:
    items: list[Item]
    by_id: dict[str, Item]
    deps: dict[str, list[str]] = field(default_factory=dict)        # id -> items it depends on
    dependents: dict[str, list[str]] = field(default_factory=dict)  # id -> items that depend on it
    votes: dict[str, int] = field(default_factory=dict)             # id -> summed linked-request votes
    # Blockers that live in ANOTHER project (GRPH-1063), loaded for their status only. Kept out
    # of `by_id` so nothing iterating this project's items starts walking someone else's.
    external: dict[str, Item] = field(default_factory=dict)
    # Live `project_links` from this project (GRPH-2579). A removed link is absent.
    # Empty means this project links to nobody, which is not "links were not read":
    # `context` always asks. An unlinked far dependency stays the GRPH-1063 rule
    # (status != done), not a wait for the other project's merge.
    linked: set[str] = field(default_factory=set)
    now: object = None

    def item(self, item_id: str) -> Item | None:
        """This project's item, or a cross-project blocker of one of them."""
        return self.by_id.get(item_id) or self.external.get(item_id)


def context(db: Session, project_id: str | None, *, open_only: bool = False,
            items: list[Item] | None = None, light: bool = False) -> Context:
    """`open_only` builds no finished item of this project (GRPH-2970), for a caller that asks
    only about open ones. `blocked_by`, `ready` and `cross_project_waits` answer the
    same for those: a finished same-project blocker blocks nothing, and is absent here instead
    of present and `done`. `dependents` then names only open items, so `unblocks`
    and `score` can be lower.

    `items` is that open list when the caller has already loaded it (GRPH-3206): with
    `open_only`, every open item of the project, in `list_items` order. `collision_clusters`
    loaded the open items and then loaded them again here, bodies and all, on every call.
    Nothing here reads a same-project item's body; a linked project's blocker is loaded
    whole below.

    `light` (without `open_only`) leaves the open items' bodies unloaded too (GRPH-3630), for
    a caller that will `load_whole` the rows whose bodies it reads."""
    if items is not None and not open_only:
        raise ValueError("context(items=...) is the open list: pass open_only=True")
    if items is None:
        if open_only:
            items = items_svc.list_items(db, project_id=project_id, open_only=True)
        elif light:
            items = items_svc.list_items(db, project_id=project_id, light=True)
        else:
            items = items_svc.list_items_done_light(db, project_id)
    by_id = {it.id: it for it in items}
    ctx = Context(items=items, by_id=by_id, now=utcnow())

    # Scope link/request scans to the project (tenant isolation + efficiency, AL-70). Links are
    # scoped by ENDPOINT, not by `Link.project_id` (GRPH-1063): a cross-project edge is stored
    # in one project, and a blocker in another repo's project must still block here. Filtering
    # on the row's project silently dropped it, and a dropped blocker reads as "ready".
    link_q = select(Link).where(Link.type == "dependency")
    req_q = select(Request).where(Request.linked_to.is_not(None))
    if project_id:
        mine = select(Item.id).where(Item.project_id == project_id)
        link_q = link_q.where(or_(Link.a.in_(mine), Link.b.in_(mine)))
        req_q = req_q.where(Request.project_id == project_id)

    far: set[str] = set()
    for lk in db.scalars(link_q).all():
        # a depends on b
        if lk.a not in by_id:
            continue
        if lk.b not in by_id:
            far.add(lk.b)
        ctx.deps.setdefault(lk.a, []).append(lk.b)
        ctx.dependents.setdefault(lk.b, []).append(lk.a)
    if far:
        # Loaded whatever the caller can read: readiness is not a read of the blocker, and a
        # blocker the caller cannot see must not read as "unblocked". An id that is no item at
        # all (a deleted row, a request) stays out, exactly as it did when both were local.
        far_q = select(Item).where(Item.id.in_(far))
        if open_only:
            # `far` also holds this project's finished blockers now. A finished item of another
            # project stays: in a linked project, done is not yet landed (GRPH-2579).
            unfinished = Item.status != "done"
            far_q = far_q.where(or_(unfinished, Item.project_id != project_id)
                                if project_id else unfinished)
        ctx.external = {it.id: it for it in db.scalars(far_q)}
    if project_id:
        from app.services import project_links as project_links_svc
        ctx.linked = set(project_links_svc.reaches(db, project_id))

    for req in db.scalars(req_q).all():
        if req.linked_to in by_id:
            ctx.votes[req.linked_to] = ctx.votes.get(req.linked_to, 0) + (req.votes or 0)
    return ctx


def context_for_item(db: Session, item: Item) -> Context:
    """`context` narrowed to what answers `blocked_by`, `cross_project_waits` and `ready` for
    ONE item (GRPH-2796). `context` loads every item of the project, bodies and evidence
    included, which was most of what a brief cost on a project with thousands of them.

    `items` holds only this item, and `dependents` and `votes` are not read: do not `score` or
    count `unblocks` from it, an empty map there means nobody looked."""
    ctx = Context(items=[item], by_id={item.id: item}, now=utcnow())
    deps = list(db.scalars(select(Link.b).where(
        Link.type == "dependency", Link.a == item.id).order_by(Link.id)))
    if not deps:
        return ctx
    ctx.deps[item.id] = deps
    ctx.external = {it.id: it for it in db.scalars(
        select(Item).options(selectinload(Item.project)).where(Item.id.in_(set(deps))))
        if it.id != item.id}
    from app.services import project_links as project_links_svc
    ctx.linked = set(project_links_svc.reaches(db, item.project_id))
    return ctx


def _names_open_pr(item: Item) -> bool:
    """A pull or merge request is recorded on the item. A landed merge is the caller's."""
    from app.services.items import is_pr_url

    urls: list[str] = []
    pr = item.pr
    if isinstance(pr, dict):
        urls.append(str(pr.get("url") or ""))
    elif pr:
        urls.append(str(pr))
    if item.github_url:
        urls.append(item.github_url)
    for entry in item.evidence or []:
        if isinstance(entry, dict) and entry.get("kind") == "url":
            urls.append(str(entry.get("url") or ""))
    return any(is_pr_url(url) for url in urls)


def work_landed(item: Item) -> bool:
    """Whether a done item's work is on its base (GRPH-2572).

    `done` is the sign-off. A drain writes it while the pull request is still
    open, and treating that as finished lets the linking project delegate an
    item whose dependency is not in the other project's base. Landed means a
    merge receipt, an owner close that records `on_base`, or no pull request
    at all. An open pull request with neither receipt is not landed.
    """
    from app.services.fleet import merge_landed

    if merge_landed(item):
        return True
    return not _names_open_pr(item)


def _linked_unlanded(ctx: Context, item: Item, dep: Item) -> bool:
    """A dependency in a project this one live-links to, whose work is not on that base."""
    return (dep.project_id != item.project_id
            and dep.project_id in ctx.linked
            and (dep.status != "done" or not work_landed(dep)))


def blocked_by(ctx: Context, item: Item) -> list[str]:
    """Dependency ids that are not finished for this item.

    Same-project, and a far item this project does not link to, block until
    `done` (GRPH-1063). A dependency in a linked project keeps blocking until
    that work has landed, not merely been signed off (GRPH-2579). A dependency
    this context could not load is not listed: the caller must not read a
    missing row as unblocked, and `ready` stays false when `blocker` is set.
    An id that is no item at all stays out, as it did when both were local.
    """
    out: list[str] = []
    for d in ctx.deps.get(item.id, []):
        dep = ctx.item(d)
        if dep is None:
            continue
        if dep.status != "done" or _linked_unlanded(ctx, item, dep):
            out.append(d)
    return out


def cross_project_waits(ctx: Context, item: Item) -> list[str]:
    """Keys of linked-project dependencies whose work is not on their base.

    Empty when this item has none: the links were read. Same-project dependencies
    and far items this project does not link to are not this wait. The key is
    the name a drain can put on its status without reading the other item's body.
    """
    out: list[str] = []
    for d in ctx.deps.get(item.id, []):
        dep = ctx.item(d)
        if dep is None or not _linked_unlanded(ctx, item, dep):
            continue
        out.append(dep.key)
    return out


def unblocks(ctx: Context, item: Item) -> int:
    return len(ctx.dependents.get(item.id, []))


def ready(ctx: Context, item: Item) -> bool:
    """Startable now: no manual blocker and no unfinished dependency."""
    return not item.blocker and not blocked_by(ctx, item)


def _age_days(ctx: Context, item: Item) -> float:
    if item.created_at is None:
        return 0.0
    created = item.created_at if item.created_at.tzinfo else item.created_at.replace(tzinfo=timezone.utc)
    return max(0.0, (ctx.now - created).total_seconds() / 86400.0)


def score(ctx: Context, item: Item) -> float:
    """Higher = do sooner. Ready-first is enforced by the caller; this ranks within."""
    status_weight = {"next": 3.0, "in_progress": 2.0, "backlog": 0.0}.get(item.status, 0.0)
    return (
        status_weight
        + 2.0 * unblocks(ctx, item)           # unblocking many is high-leverage
        + 0.5 * ctx.votes.get(item.id, 0)     # demand from linked requests
        - 0.1 * (item.effort or 0)            # small nudge toward smaller items
        + 0.02 * min(_age_days(ctx, item), 60)  # keep old work from rotting
    )


def prioritized(
    db: Session,
    project_id: str | None,
    statuses: tuple[str, ...] = ("backlog", "next"),
    include_blocked: bool = True,
    line_id: str | None = None,
    light: bool = False,
) -> list[dict]:
    """Backlog/next items with priority metadata, ready-first then by score.

    `line_id`, when set, is the line's frozen id. Rows on any other line, and rows
    on no line, are left out — an omitted filter is the whole project, and a filter
    that did not match must not look like that (GRPH-1799). The caller resolves a
    key to the frozen id; this compares the column, so a rendering passed through
    cannot match by accident and report an empty line that is not empty.

    `light` is `context`'s: the rows come without their bodies.
    """
    ctx = context(db, project_id, light=light)
    out = []
    for it in ctx.items:
        if it.status not in statuses:
            continue
        if line_id is not None and it.line_id != line_id:
            continue
        blk = blocked_by(ctx, it)
        is_ready = not it.blocker and not blk
        if not is_ready and not include_blocked:
            continue
        out.append({
            "item": it,
            "ready": is_ready,
            "blocked_by": blk,
            # GRPH-1958. The blocker text is the reason when no dependency is open: a row
            # with `ready: false` and an empty `blocked_by` read as unready for nothing.
            "blocker": it.blocker or "",
            "unblocks": unblocks(ctx, it),
            "votes": ctx.votes.get(it.id, 0),
            "score": round(score(ctx, it), 3),
        })
    out.sort(key=lambda r: (not r["ready"], -r["score"], r["item"].sort_order))
    return out
