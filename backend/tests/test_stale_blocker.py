"""A blocker that names a dependency clears when that dependency is done (GRPH-1530).

A free-text blocker used to gate readiness forever, including after the item it
named reached done. The drain then sat idle. A person or a decision is not that
case, and a claim does not hand out an item whose dependency is still open.
"""
import ast
import inspect
from datetime import timedelta

import pytest

from app.db import SessionLocal
from app.models import Agent, Item, Link, utcnow
from app.services import fleet as fleet_svc
from app.services import items as items_svc
from tests import attest


def _project(client, auth, name: str) -> str:
    created = client.post("/api/projects", json={"name": name}, headers=auth)
    assert created.status_code == 201, created.text
    return created.json()["id"]


def _item(db, project, title, **fields):
    return items_svc.create_item(db, title=title, project_id=project, **fields)


def test_a_blocker_clears_when_its_named_dependency_is_done(client, auth):
    """Dropping release_when_named_blockers_done leaves this item blocked."""
    project = _project(client, auth, "Stall 1530")
    with SessionLocal() as db:
        dep = _item(db, project, "device code")
        waiting = _item(db, project, "uses the token", status="blocked")
        items_svc.update_item(db, waiting.id, blocker=f"needs {dep.key}")
        db.refresh(waiting)
        assert dep.key in (waiting.blocker or "")
        link = db.query(Link).filter(
            Link.a == waiting.id, Link.b == dep.id, Link.type == "dependency").one()
        assert link.reason == items_svc.BLOCKER_DEP_REASON

        attest.complete(db, dep.id)
        db.refresh(waiting)
        assert waiting.status == "next"
        assert waiting.blocker == ""
        assert any(
            (e.get("detail") or "").startswith(f"blocker cleared: {dep.key} done")
            for e in (waiting.evidence or [])
        )


def test_a_blocker_stays_until_every_named_item_is_done(client, auth):
    project = _project(client, auth, "Stall 1530 two")
    with SessionLocal() as db:
        first = _item(db, project, "first")
        second = _item(db, project, "second")
        waiting = _item(db, project, "waits on both", status="next")
        items_svc.update_item(
            db, waiting.id, blocker=f"needs {first.key} and {second.key}")
        attest.complete(db, first.id)
        db.refresh(waiting)
        assert waiting.blocker
        assert first.key in waiting.blocker
        attest.complete(db, second.id)
        db.refresh(waiting)
        assert waiting.status == "next"
        assert waiting.blocker == ""


def test_a_person_or_a_decision_is_not_auto_cleared(client, auth):
    project = _project(client, auth, "Stall 1530 human")
    with SessionLocal() as db:
        person_dep = _item(db, project, "unrelated")
        person = _item(db, project, "asks a person", status="blocked")
        items_svc.update_item(
            db, person.id, blocker=f"needs a person to look at {person_dep.key}")
        from app.services import links as links_svc
        links_svc.create_link(
            db, a=person.id, b=person_dep.id, type_="dependency",
            project_id=project, reason="see also")

        decision_dep = _item(db, project, "the option")
        decision = _item(db, project, "asks a decision", status="blocked",
                         tags=["wait:decision"])
        items_svc.update_item(db, decision.id, blocker=f"needs {decision_dep.key}")

        attest.complete(db, person_dep.id)
        attest.complete(db, decision_dep.id)
        db.refresh(person)
        db.refresh(decision)
        assert person.status == "blocked"
        assert person.blocker == f"needs a person to look at {person_dep.key}"
        assert decision.status == "blocked"
        assert decision_dep.key in (decision.blocker or "")


def test_claim_refuses_an_item_while_its_dependency_is_open(client, auth):
    """claim_next filters the sweep. A stale in_progress row stays in the cluster
    pool, so claim_item — the write claim_cluster uses — refuses that reclaim."""
    project = _project(client, auth, "Stall 1530 claim")
    with SessionLocal() as db:
        dep = _item(db, project, "still open", status="backlog")
        waiting = _item(db, project, "not yet", status="next")
        from app.services import links as links_svc
        links_svc.create_link(
            db, a=waiting.id, b=dep.id, type_="dependency", project_id=project)

        claimed = items_svc.claim_next(db, "stall-agent", project_id=project)
        assert claimed is not None and claimed.id == dep.id
        # A second sweep still does not hand the dependent out.
        other = items_svc.claim_next(db, "stall-agent-2", project_id=project)
        assert other is None or other.id != waiting.id

        # A stale in_progress row is in the cluster pool even when its dependency
        # is open. claim_item has to refuse it or claim_cluster hands it out.
        held = _item(db, project, "held open", status="blocked")
        items_svc.update_item(db, held.id, blocker="needs a person")
        stale = _item(db, project, "abandoned mid-build", status="in_progress")
        stale.claimed_by = "gone"
        stale.claimed_at = utcnow() - timedelta(seconds=10_000)
        db.commit()
        links_svc.create_link(
            db, a=stale.id, b=held.id, type_="dependency", project_id=project)
        db.add(Agent(
            id="stall-cluster", project_id=project, number=1, label="w",
            active_role="worker"))
        db.commit()

        assert items_svc.claim_item(db, stale.id, "stall-cluster") is None
        # The backlog dep above is already claimed. Nothing else is ready: the
        # stale row's dependency is still blocked.
        again = items_svc.claim_next(db, "stall-other", project_id=project)
        assert again is None or again.id != stale.id
        got = fleet_svc.claim_cluster(db, agent_id="stall-cluster", project_id=project)
        claimed_ids = {row["stored_id"] for row in got["items"]}
        assert stale.id not in claimed_ids
        assert got["claimed"] is False


def test_next_cluster_skips_a_neighbour_with_an_open_dependency(client, auth):
    """next_cluster claims neighbours through claim_item. A fresh row is not a
    stale reclaim, so dropping the skip here hands the neighbour out."""
    project = _project(client, auth, "Stall 1530 neighbour")
    with SessionLocal() as db:
        dep = _item(db, project, "still open", status="backlog")
        seed = _item(
            db, project, "the seed", status="next",
            touchpoints=["backend/app/services/items.py"])
        neighbour = _item(
            db, project, "rides along", status="next",
            touchpoints=["backend/app/services/items.py"])
        from app.services import clustering as cluster_svc
        from app.services import links as links_svc
        links_svc.create_link(
            db, a=neighbour.id, b=dep.id, type_="dependency", project_id=project)
        batch = cluster_svc.next_cluster(
            db, "stall-neighbour", project_id=project, max_items=3)
        ids = {row["item"].id for row in batch}
        assert seed.id in ids
        assert neighbour.id not in ids


def test_sign_off_calls_the_same_release():
    """sign_off writes done itself. Dropping this call leaves the blocker set."""
    tree = ast.parse(inspect.getsource(fleet_svc.sign_off))
    found = False
    for node in ast.walk(tree):
        if not isinstance(node, ast.Call):
            continue
        fn = node.func
        name = fn.attr if isinstance(fn, ast.Attribute) else (
            fn.id if isinstance(fn, ast.Name) else "")
        if name == "release_when_named_blockers_done":
            found = True
    assert found


def _dep(db, a, b):
    return db.query(Link).filter(
        Link.a == a.id, Link.b == b.id, Link.type == "dependency").one_or_none()


def test_clearing_a_blocker_drops_its_links_but_keeps_hand_made_ones(client, auth):
    project = _project(client, auth, "Stale 1867 clear")
    with SessionLocal() as db:
        x = _item(db, project, "x")
        y = _item(db, project, "y")
        a = _item(db, project, "a", status="next")
        db.add(Link(project_id=project, a=a.id, b=y.id, type="dependency",
                    reason="manual", confidence=1.0))
        db.commit()
        items_svc.update_item(db, a.id, blocker=f"needs {x.key} and {y.key}")
        assert _dep(db, a, x).reason == items_svc.BLOCKER_DEP_REASON
        items_svc.update_item(db, a.id, blocker="")
        assert _dep(db, a, x) is None
        assert _dep(db, a, y).reason == "manual"


def test_replacing_a_blocker_swaps_the_links(client, auth):
    project = _project(client, auth, "Stale 1867 swap")
    with SessionLocal() as db:
        x = _item(db, project, "x")
        y = _item(db, project, "y")
        a = _item(db, project, "a", status="next")
        items_svc.update_item(db, a.id, blocker=f"needs {x.key}")
        items_svc.update_item(db, a.id, blocker=f"needs {y.key}")
        assert _dep(db, a, x) is None
        assert _dep(db, a, y) is not None


# ---- an open PR is not the base (GRPH-2574) ---------------------------------------

HEAD = "a" * 40
BASE = "b" * 40
MERGE = "c" * 40
PR_URL = "https://github.com/asc-me/graphban/pull/2574"


def _open_pr(db, project, title, *, how="receipt"):
    """A review row whose PR is open: a gbfleet receipt, or only a stored PR url.

    CI has attested the head, so sign_off is not waiting on the cooldown. Nothing
    has recorded a merge.
    """
    dep = _item(db, project, title)
    dep.status = "review"
    dep.built_by = "builder-agent"
    rows = [{
        "kind": "note",
        "detail": f"{items_svc.CUT_FROM_MARKER}{BASE} (`gb/dep`)",
    }, {
        "kind": "attestation", "adapter": "github-actions", "commit": HEAD,
        "predicates": [{"name": "suite_green", "passed": True, "detail": "ok"}],
    }]
    if how == "receipt":
        rows.append({
            "kind": "url", "url": PR_URL,
            "detail": "draft PR opened by gbfleet for gb/dep",
        })
    else:
        dep.github_url = PR_URL
    dep.evidence = items_svc.append_evidence(dep.evidence, rows)
    db.commit()
    db.refresh(dep)
    return dep


def _waiting(db, project, dep):
    waiting = _item(db, project, "the dependent", status="blocked")
    items_svc.update_item(db, waiting.id, blocker=f"needs {dep.key}")
    db.refresh(waiting)
    assert dep.key in (waiting.blocker or "")
    return waiting


def _still_blocked(waiting, dep):
    assert waiting.status == "blocked"
    assert dep.key in (waiting.blocker or "")
    assert not any(
        (e.get("detail") or "").startswith("blocker cleared:")
        for e in (waiting.evidence or [])
    )


@pytest.mark.parametrize("how", ["receipt", "github_url"])
def test_sign_off_of_an_unmerged_pr_leaves_the_blocker(client, auth, how):
    """THE CALL. sign_off writes done and then releases. Dropping the work_on_base
    read inside that release clears this dependent while the PR is still open."""
    from app.services import fleet as fleet_svc

    project = _project(client, auth, f"Stall 2574 {how}")
    with SessionLocal() as db:
        dep = _open_pr(db, project, "the dependency", how=how)
        waiting = _waiting(db, project, dep)
        out = fleet_svc.sign_off(db, item_id=dep.id, agent_id="reviewer-1", commit=HEAD)
        assert out.status == "done"
        assert fleet_svc.merge_landed(out) is False
        db.refresh(waiting)
        _still_blocked(waiting, dep)

        # A landing line with no commit is not a receipt. The dependent stays blocked.
        items_svc.update_item(db, dep.id, evidence=[{
            "kind": "url", "url": PR_URL,
            "detail": "merged by gbfleet: squash of #2574 landed as (no commit)",
        }])
        db.refresh(waiting)
        _still_blocked(waiting, dep)

        items_svc.update_item(db, dep.id, evidence=[{
            "kind": "url", "url": PR_URL, "commit": MERGE,
            "detail": f"merged by gbfleet: squash of #2574 landed as {MERGE[:12]}",
        }])
        db.refresh(waiting)
        assert waiting.status == "next"
        assert waiting.blocker == ""
        assert any(
            (e.get("detail") or "").startswith(f"blocker cleared: {dep.key} done")
            for e in (waiting.evidence or [])
        )


def test_moving_to_next_refuses_while_the_named_pr_is_open(client, auth):
    """THE CALL that leaves `blocked`. PATCH to next reads `blocker_open_waits`.

    sign_off has written done and left the dependent blocked. A later move to
    next, with the blocker untouched, is the other door out. Reading
    `_delivered` there treats the open PR as landed and lets the dependent go
    to next.
    """
    project = _project(client, auth, "Stall 2574 patch")
    with SessionLocal() as db:
        dep = _open_pr(db, project, "signed off, PR open", how="github_url")
        waiting = _waiting(db, project, dep)
        signed = fleet_svc.sign_off(db, item_id=dep.id, agent_id="reviewer-1", commit=HEAD)
        assert signed.status == "done"
        db.refresh(waiting)
        _still_blocked(waiting, dep)
        waiting_id, dep_key = waiting.id, dep.key

    moved = client.patch(
        f"/api/items/{waiting_id}", json={"status": "next"}, headers=auth)
    assert moved.status_code == 422, moved.text
    assert dep_key in moved.text
    assert "no merge recorded for its pull request" in moved.text
    assert "the Merger records it" in moved.text

    with SessionLocal() as db:
        waiting = db.get(Item, waiting_id)
        assert waiting.status == "blocked"
        assert dep_key in (waiting.blocker or "")
        assert not any(
            (e.get("detail") or "").startswith("blocker cleared:")
            for e in (waiting.evidence or [])
        )


def test_an_owner_close_on_base_clears_the_blocker_an_open_pr_held(client, auth):
    """The other receipt `merge_landed` reads: an owner close with on_base."""
    project = _project(client, auth, "Stall 2574 owner")
    with SessionLocal() as db:
        dep = _open_pr(db, project, "merged by hand")
        waiting = _waiting(db, project, dep)
        out = items_svc.owner_close(
            db, dep.id, closer={"id": "u1", "handle": "ada"}, commit=MERGE,
            pr_url=PR_URL)
        assert out.status == "done"
        db.refresh(waiting)
        assert waiting.status == "next"
        assert waiting.blocker == ""


@pytest.mark.parametrize("how", ["receipt", "github_url"])
def test_an_owner_records_the_merge_after_sign_off(client, auth, how):
    """THE CALL, in the order it happens: sign_off first, then the owner's receipt.

    sign_off writes `done` while the PR is open. A PR merged by hand, or in a project
    with no Merger, gets no gbfleet receipt, and owner close used to refuse a done
    item, so nothing could ever say the work was on the base. Refusing a done item
    here leaves this dependent blocked for good.
    """
    project = _project(client, auth, f"Stall 2574 after {how}")
    with SessionLocal() as db:
        dep = _open_pr(db, project, "signed off, merged by hand", how=how)
        waiting = _waiting(db, project, dep)
        signed = fleet_svc.sign_off(db, item_id=dep.id, agent_id="reviewer-1", commit=HEAD)
        assert signed.status == "done"
        db.refresh(waiting)
        _still_blocked(waiting, dep)

        out = items_svc.owner_close(
            db, dep.id, closer={"id": "u1", "handle": "ada"}, commit=MERGE,
            pr_url=PR_URL)

        assert out.status == "done"
        assert out.reviewed_by == "reviewer-1", "recording a merge dropped the sign-off"
        assert fleet_svc.merge_landed(out) is True
        receipts = [a for a in items_svc.valid_attestations(out.evidence)
                    if items_svc.is_owner_close_merge(a)]
        assert len(receipts) == 1 and receipts[0]["commit"] == MERGE
        db.refresh(waiting)
        assert waiting.status == "next"
        assert waiting.blocker == ""
        assert any(
            (e.get("detail") or "").startswith(f"blocker cleared: {dep.key} done")
            for e in (waiting.evidence or [])
        )

        # The merge is on the record now. A second receipt is refused.
        with pytest.raises(ValueError, match="merge is recorded"):
            items_svc.owner_close(
                db, dep.id, closer={"id": "u1", "handle": "ada"}, commit=MERGE)


def test_the_owner_close_route_records_a_merge_on_a_signed_off_item(client, auth):
    """The owner's only way in is the REST route. It reaches the done item too."""
    project = _project(client, auth, "Stall 2574 route")
    with SessionLocal() as db:
        dep = _open_pr(db, project, "signed off, merged by hand", how="github_url")
        waiting = _waiting(db, project, dep)
        fleet_svc.sign_off(db, item_id=dep.id, agent_id="reviewer-1", commit=HEAD)
        dep_id, dep_key, waiting_id = dep.id, dep.key, waiting.id

    r = client.post(f"/api/items/{dep_id}/owner-close",
                    json={"commit": MERGE, "pr_url": PR_URL}, headers=auth)
    assert r.status_code == 200, r.text
    assert r.json()["status"] == "done"
    assert r.json()["reviewed_by"] == "reviewer-1"

    with SessionLocal() as db:
        waiting = db.get(Item, waiting_id)
        assert waiting.status == "next"
        assert waiting.blocker == ""

    again = client.post(f"/api/items/{dep_id}/owner-close",
                        json={"commit": MERGE}, headers=auth)
    assert again.status_code == 422
    assert dep_key in again.text and "merge is recorded" in again.text


def test_a_done_item_takes_only_the_receipt_it_is_missing(client, auth):
    """Owner close on a done item records an unrecorded merge and nothing else."""
    project = _project(client, auth, "Stall 2574 refusals")
    closer = {"id": "u1", "handle": "ada"}
    with SessionLocal() as db:
        dep = _open_pr(db, project, "signed off, PR open")
        waiting = _waiting(db, project, dep)
        fleet_svc.sign_off(db, item_id=dep.id, agent_id="reviewer-1", commit=HEAD)

        # A verified close says nothing about the base, so it is not the missing receipt.
        with pytest.raises(ValueError, match="only a merged close"):
            items_svc.owner_close(db, dep.id, closer=closer, commit=MERGE,
                                  kind="verified", note="walked on staging")
        # The commit rules are the same as for an open item.
        with pytest.raises(ValueError, match="cut from"):
            items_svc.owner_close(db, dep.id, closer=closer, commit=BASE)
        with pytest.raises(ValueError, match="merge commit"):
            items_svc.owner_close(db, dep.id, closer=closer, commit="main")
        db.refresh(dep)
        assert fleet_svc.merge_landed(dep) is False
        db.refresh(waiting)
        _still_blocked(waiting, dep)

        # Done with no pull request: the work is on the base already, nothing waits.
        plain = _item(db, project, "done, no pull request")
        plain.status = "done"
        db.commit()
        with pytest.raises(ValueError, match="records no pull request"):
            items_svc.owner_close(db, plain.id, closer=closer, commit=MERGE)

        # A resolution close delivered nothing, so there is no merge to record.
        dup = _item(db, project, "closed as a duplicate")
        dup.github_url = PR_URL
        db.commit()
        items_svc.resolve_item(
            db, dup.id, kind="duplicate", of=plain.key, reason="same work", actor="planner")
        db.refresh(dup)
        assert dup.status == "done" and not dup.delivered
        with pytest.raises(ValueError, match="already done"):
            items_svc.owner_close(db, dup.id, closer=closer, commit=MERGE)
        db.refresh(dup)
        assert fleet_svc.merge_landed(dup) is False


def test_sign_off_with_no_pr_still_clears_the_blocker(client, auth):
    """A done, delivered item with no PR is on the base, as before."""
    from app.services import fleet as fleet_svc

    project = _project(client, auth, "Stall 2574 no pr")
    with SessionLocal() as db:
        dep = _item(db, project, "no pull request")
        dep.status = "review"
        dep.built_by = "builder-agent"
        db.commit()
        waiting = _waiting(db, project, dep)
        out = fleet_svc.sign_off(db, item_id=dep.id, agent_id="reviewer-1")
        assert out.status == "done"
        db.refresh(waiting)
        assert waiting.status == "next"
        assert waiting.blocker == ""


def test_a_blocker_that_would_close_a_cycle_adds_no_link(client, auth):
    project = _project(client, auth, "Stale 1867 cycle")
    with SessionLocal() as db:
        a = _item(db, project, "a", status="next")
        b = _item(db, project, "b")
        db.add(Link(project_id=project, a=b.id, b=a.id, type="dependency",
                    reason="manual", confidence=1.0))
        db.commit()
        items_svc.update_item(db, a.id, blocker=f"waiting on {b.key}'s rework")
        db.refresh(a)
        assert b.key in a.blocker
        assert _dep(db, a, b) is None


# ---- blocked on dependency links alone (GRPH-3552) ---------------------------------------


def _blocked_on(db, project, *deps, reasons=("see also", ""), **fields):
    """A `blocked` row with no blocker text, held by hand-made dependency links."""
    waiting = _item(db, project, "links only", status="blocked", **fields)
    from app.services import links as links_svc
    for dep, reason in zip(deps, reasons):
        links_svc.create_link(
            db, a=waiting.id, b=dep.id, type_="dependency",
            project_id=project, reason=reason)
    return waiting


def test_an_empty_blocker_releases_when_the_last_dependency_lands(client, auth):
    project = _project(client, auth, "Stall 3552")
    with SessionLocal() as db:
        first = _item(db, project, "first")
        second = _item(db, project, "second")
        waiting = _blocked_on(db, project, first, second)
        attest.complete(db, first.id)
        db.refresh(waiting)
        assert waiting.status == "blocked"
        attest.complete(db, second.id)
        db.refresh(waiting)
        assert waiting.status == "next"
        assert any(
            e.get("detail") == f"unblocked: every dependency done ({first.key}, {second.key})"
            for e in (waiting.evidence or [])
        )


def test_an_empty_blocker_waits_for_an_open_pr_to_land(client, auth):
    project = _project(client, auth, "Stall 3552 pr")
    with SessionLocal() as db:
        dep = _open_pr(db, project, "open pr")
        other = _item(db, project, "no pr")
        waiting = _blocked_on(db, project, dep, other)
        fleet_svc.sign_off(db, item_id=dep.id, agent_id="reviewer-1", commit=HEAD)
        attest.complete(db, other.id)
        db.refresh(waiting)
        assert waiting.status == "blocked"
        items_svc.update_item(db, dep.id, evidence=[{
            "kind": "url", "url": PR_URL, "commit": MERGE,
            "detail": f"merged by gbfleet: squash of #2574 landed as {MERGE[:12]}"}])
        db.refresh(waiting)
        assert waiting.status == "next"


@pytest.mark.parametrize("kind", ["superseded", "duplicate"])
def test_an_empty_blocker_stays_when_a_dependency_closed_without_delivering(
        client, auth, kind):
    project = _project(client, auth, f"Stall 3552 {kind}")
    with SessionLocal() as db:
        closed = _item(db, project, "closed")
        replacement = _item(db, project, "replacement")
        attest.complete(db, replacement.id)
        other = _item(db, project, "delivered")
        waiting = _blocked_on(db, project, closed, other)
        items_svc.resolve_item(
            db, closed.id, kind=kind, of=replacement.key, reason="replaced", actor="owner")
        attest.complete(db, other.id)
        db.refresh(closed)
        db.refresh(waiting)
        assert closed.status == "done"
        assert waiting.status == "blocked"


def test_an_empty_blocker_with_no_dependency_link_stays(client, auth):
    """Only a mention or a link reaches the release, so call it directly."""
    project = _project(client, auth, "Stall 3552 none")
    with SessionLocal() as db:
        waiting = _item(db, project, "nothing linked", status="blocked")
        assert items_svc.release_dependency_only_block(db, waiting) is False
        assert waiting.status == "blocked"


@pytest.mark.parametrize("fields", [
    {"tags": ["wait:decision"]},
    {"blocker": "needs a person to approve it"},
    {"blocker": "planner decision: which option"},
])
def test_links_do_not_release_a_typed_wait_or_a_named_person(client, auth, fields):
    project = _project(client, auth, "Stall 3552 human")
    with SessionLocal() as db:
        dep = _item(db, project, "dep")
        waiting = _blocked_on(db, project, dep, tags=fields.get("tags"))
        if "blocker" in fields:
            waiting.blocker = fields["blocker"]
            db.commit()
        attest.complete(db, dep.id)
        db.refresh(waiting)
        assert waiting.status == "blocked"
