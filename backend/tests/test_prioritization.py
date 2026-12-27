"""Feature C: dependency-aware prioritization."""
import json

from app.db import SessionLocal
from app.services import items as items_svc
from app.services import prioritization as prio
from tests import attest


def _mcp(client, key, name, args):
    r = client.post("/api/mcp", json={"jsonrpc": "2.0", "id": 1, "method": "tools/call",
                    "params": {"name": name, "arguments": args}}, headers={"X-API-Key": key})
    return r.json()["result"]


def _mk(db, title, status="next", effort=0, project="prio"):
    return items_svc.create_item(db, title=title, project_id=project, status=status, effort=effort)


def test_dependency_blocks_readiness(client, auth):
    client.post("/api/projects", json={"name": "Prio"}, headers=auth)
    db = SessionLocal()
    dep = _mk(db, "must ship first", status="backlog")
    blocked = _mk(db, "waits on dep")
    from app.services import links as links_svc
    links_svc.create_link(db, a=blocked.id, b=dep.id, type_="dependency", project_id="prio")

    ctx = prio.context(db, "prio")
    assert prio.blocked_by(ctx, blocked) == [dep.id]     # blocked until dep is done
    assert prio.ready(ctx, blocked) is False
    assert prio.ready(ctx, dep) is True
    assert prio.unblocks(ctx, dep) == 1                  # dep unblocks the other item

    # suggest_next / claim never hand out a blocked item.
    assert items_svc.suggest_next(db, project_id="prio").id == dep.id
    claimed = items_svc.claim_next(db, "agent", project_id="prio")
    assert claimed.id == dep.id

    # Finish the dependency → the blocked item becomes ready and claimable.
    attest.complete(db, dep.id)
    assert prio.ready(prio.context(db, "prio"), blocked) is True
    assert items_svc.claim_next(db, "agent2", project_id="prio").id == blocked.id
    db.close()


def test_fanout_and_votes_rank_higher(client, auth):
    client.post("/api/projects", json={"name": "Rank"}, headers=auth)
    db = SessionLocal()
    hub = _mk(db, "unblocks several", status="next", effort=8, project="rank")
    plain = _mk(db, "isolated task", status="next", effort=1, project="rank")
    from app.services import links as links_svc
    for _ in range(3):
        leaf = _mk(db, "leaf", status="backlog", project="rank")
        links_svc.create_link(db, a=leaf.id, b=hub.id, type_="dependency", project_id="rank")

    ctx = prio.context(db, "rank")
    assert prio.score(ctx, hub) > prio.score(ctx, plain)  # fan-out beats low effort
    # The hub sorts first even though it's higher-effort.
    ranked = prio.prioritized(db, "rank", statuses=("next",))
    assert ranked[0]["item"].id == hub.id and ranked[0]["unblocks"] == 3
    db.close()


_OPEN_PR = "https://github.com/asc-me/graphban/pull/3254"
_OPENED = {
    "kind": "url",
    "detail": "draft PR opened by gbfleet for gb/wave-285",
    "url": _OPEN_PR,
}
_MERGED = {
    "kind": "url",
    "commit": "f82023a9abcd",
    "detail": "merged by gbfleet: squash of #3254 landed as f82023a9abcd",
    "url": _OPEN_PR,
}
_OWNER_ON_BASE = {
    "kind": "attestation",
    "adapter": "owner.close",
    "commit": "f82023a9abcd",
    "predicates": [{"name": "on_base", "passed": True}],
}


def _project(client, auth, name):
    got = client.post("/api/projects", json={"name": name}, headers=auth)
    assert got.status_code == 201, got.text
    return got.json()["id"]


def _alex(db):
    from sqlalchemy import select

    from app.models import User

    return db.scalar(select(User.id).where(User.email == "alex@ascme-labs.com"))


def _pair(client, auth, name, *, link=True):
    """A next item in one project that depends on an item in another."""
    from app.services import links as links_svc
    from app.services import project_links

    home = _project(client, auth, f"{name} home")
    other = _project(client, auth, f"{name} other")
    db = SessionLocal()
    dep = _mk(db, "the other project's work", status="next", project=other)
    waiter = _mk(db, "waits on the other project", status="next", project=home)
    links_svc.create_link(db, a=waiter.id, b=dep.id, type_="dependency", project_id=home)
    if link:
        project_links.create(
            db, from_project_id=home, to_project_id=other, user_id=_alex(db))
    db.refresh(dep)
    db.refresh(waiter)
    return db, home, waiter, dep


def _sign_off(db, item, evidence, *, pr=None):
    item.status = "done"
    item.evidence = list(evidence)
    item.pr = pr
    db.commit()
    db.refresh(item)


def test_a_linked_open_pr_is_not_claimable_until_the_work_lands(client, auth):
    """GRPH-2579. Done is the sign-off. A linked project's open pull request keeps
    the dependent out of the drain, and the brief names that other item.

    Sabotage: drop `cross_project_waits` from `delegation.brief`, or skip
    `blocked_by` in `_ready_candidates`. This goes red; a unit test of
    `cross_project_waits` alone stays green.
    """
    from app.services import delegation

    db, home, waiter, dep = _pair(client, auth, "Linked open")
    ctx = prio.context(db, home)
    assert prio.blocked_by(ctx, waiter) == [dep.id]
    assert prio.cross_project_waits(ctx, waiter) == [dep.key]
    assert prio.ready(ctx, waiter) is False
    assert items_svc.claim_next(db, "agent", project_id=home) is None

    _sign_off(db, dep, [_OPENED], pr={"url": _OPEN_PR})
    ctx = prio.context(db, home)
    assert prio.blocked_by(ctx, waiter) == [dep.id]
    assert prio.ready(ctx, waiter) is False
    brief = delegation.brief(db, waiter)
    assert brief["cross_project_waits"] == [dep.key]
    assert "cross_project_waits" not in brief["text"]
    assert items_svc.claim_next(db, "agent", project_id=home) is None

    _sign_off(db, dep, [_OPENED, _MERGED], pr={"url": _OPEN_PR})
    ctx = prio.context(db, home)
    assert prio.blocked_by(ctx, waiter) == []
    assert prio.cross_project_waits(ctx, waiter) == []
    assert prio.ready(ctx, waiter) is True
    assert delegation.brief(db, waiter)["cross_project_waits"] == []
    claimed = items_svc.claim_next(db, "agent", project_id=home)
    assert claimed is not None and claimed.id == waiter.id
    db.close()


def test_an_owner_close_on_the_base_ends_the_linked_wait(client, auth):
    from app.services import delegation

    db, home, waiter, dep = _pair(client, auth, "Owner close")
    _sign_off(db, dep, [_OWNER_ON_BASE], pr={"url": _OPEN_PR})
    ctx = prio.context(db, home)
    assert prio.blocked_by(ctx, waiter) == []
    assert prio.cross_project_waits(ctx, waiter) == []
    assert delegation.brief(db, waiter)["cross_project_waits"] == []
    claimed = items_svc.claim_next(db, "agent", project_id=home)
    assert claimed is not None and claimed.id == waiter.id
    db.close()


def test_a_linked_done_item_with_no_pr_is_landed(client, auth):
    db, home, waiter, dep = _pair(client, auth, "No pr")
    _sign_off(db, dep, [])
    ctx = prio.context(db, home)
    assert prio.blocked_by(ctx, waiter) == []
    assert prio.cross_project_waits(ctx, waiter) == []
    assert prio.ready(ctx, waiter) is True
    db.close()


def test_an_unlinked_done_item_with_an_open_pr_does_not_wait(client, auth):
    """No live link keeps the GRPH-1063 rule: done is finished, even with a PR."""
    from app.services import delegation

    db, home, waiter, dep = _pair(client, auth, "Unlinked", link=False)
    _sign_off(db, dep, [_OPENED], pr={"url": _OPEN_PR})
    ctx = prio.context(db, home)
    assert prio.blocked_by(ctx, waiter) == []
    assert prio.cross_project_waits(ctx, waiter) == []
    assert delegation.brief(db, waiter)["cross_project_waits"] == []
    assert prio.ready(ctx, waiter) is True
    db.close()


def test_a_removed_link_is_not_a_cross_project_wait(client, auth):
    from app.services import project_links

    db, home, waiter, dep = _pair(client, auth, "Removed link")
    other = dep.project_id
    project_links.remove(
        db, from_project_id=home, to_project_id=other, user_id=_alex(db))
    _sign_off(db, dep, [_OPENED], pr={"url": _OPEN_PR})
    ctx = prio.context(db, home)
    assert other not in ctx.linked
    assert prio.blocked_by(ctx, waiter) == []
    assert prio.cross_project_waits(ctx, waiter) == []
    db.close()


def test_a_linked_item_that_is_not_done_is_named_as_a_wait(client, auth):
    db, home, waiter, dep = _pair(client, auth, "Not done")
    ctx = prio.context(db, home)
    assert prio.blocked_by(ctx, waiter) == [dep.id]
    assert prio.cross_project_waits(ctx, waiter) == [dep.key]
    assert items_svc.claim_next(db, "agent", project_id=home) is None
    db.close()


def test_a_same_project_done_item_with_an_open_pr_still_unblocks(client, auth):
    """The merge wait is only for a linked other project. Same-repo done is ready."""
    home = _project(client, auth, "Same open")
    db = SessionLocal()
    dep = _mk(db, "same project dep", status="next", project=home)
    waiter = _mk(db, "same project waiter", status="next", project=home)
    from app.services import links as links_svc
    links_svc.create_link(db, a=waiter.id, b=dep.id, type_="dependency", project_id=home)
    _sign_off(db, dep, [_OPENED], pr={"url": _OPEN_PR})
    ctx = prio.context(db, home)
    assert prio.blocked_by(ctx, waiter) == []
    assert prio.cross_project_waits(ctx, waiter) == []
    assert prio.ready(ctx, waiter) is True
    db.close()


def test_mcp_get_backlog_carries_priority_metadata(client, auth):
    key = client.post("/api/api-keys", json={"name": "planner", "project_id": "core"},
                      headers=auth).json()["plaintext"]
    bl = _mcp(client, key, "get_backlog", {})["structuredContent"]
    assert "total" in bl and bl["results"]
    top = bl["results"][0]
    assert {"ready", "blocked_by", "unblocks", "votes", "score"} <= set(top)


def test_context_takes_the_open_items_the_caller_already_loaded(client, auth):
    """GRPH-3206. `collision_clusters` listed the open items and `context` listed them again.
    Given the list, `context` lists no items of its own and answers the same.

    Sabotage: ignore `items` in `context` (always list); the statement count below fails."""
    import pytest
    from sqlalchemy import event

    from app.services import links as links_svc

    client.post("/api/projects", json={"name": "Prio"}, headers=auth)
    db = SessionLocal()
    try:
        dep = _mk(db, "first", status="backlog")
        blocked = _mk(db, "second")
        links_svc.create_link(db, a=blocked.id, b=dep.id, type_="dependency", project_id="prio")
        given = items_svc.list_items(db, project_id="prio", open_only=True, light=True)
        seen: list[str] = []

        def hit(conn, cursor, statement, *a, **k):
            seen.append(statement)

        event.listen(db.get_bind(), "before_cursor_execute", hit)
        try:
            ctx = prio.context(db, "prio", open_only=True, items=given)
        finally:
            event.remove(db.get_bind(), "before_cursor_execute", hit)
        listed = [s for s in seen if "FROM items" in s and "items.status !=" in s
                  and "items.id IN" not in s]
        assert listed == []
        whole = prio.context(db, "prio", open_only=True)
        assert ctx.items is given and [i.id for i in whole.items] == [i.id for i in given]
        assert prio.blocked_by(ctx, blocked) == prio.blocked_by(whole, blocked) == [dep.id]
        assert prio.ready(ctx, dep) and not prio.ready(ctx, blocked)
        with pytest.raises(ValueError):
            prio.context(db, "prio", items=given)
    finally:
        db.close()
