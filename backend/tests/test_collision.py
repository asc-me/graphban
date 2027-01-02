"""AL-192: collision-aware clustering — actual/predicted touch-areas, non-colliding clusters."""
import types

import pytest

from app.db import SessionLocal
from app.services import code_graph, collision
from app.services import items as items_svc
from app.services import links as links_svc


@pytest.fixture()
def db(client):
    s = SessionLocal()
    try:
        yield s
    finally:
        s.close()


def _item(db, title, touchpoints=None, desc=""):
    return items_svc.create_item(db, title=title, description=desc, project_id="core",
                                 touchpoints=touchpoints or [])


def _no_code_hits(monkeypatch):
    monkeypatch.setattr(code_graph, "search_code", lambda db, q, pid, top_k=5: [])


def test_touch_areas_prefers_actual_touchpoints(db):
    it = _item(db, "Widget", touchpoints=["backend/app/widget.py"])
    areas, src = collision.touch_areas(db, it, "core")
    assert areas == ["backend/app/widget.py"] and src == "actual"


def test_predict_uses_code_map_inference_above_threshold(db, monkeypatch):
    monkeypatch.setattr(code_graph, "search_code", lambda db, q, pid, top_k=5: [
        (types.SimpleNamespace(path="backend/app/sync.py"), 0.9),
        (types.SimpleNamespace(path="backend/app/weak.py"), 0.05)])  # below min-sim
    it = _item(db, "Fix the sync engine")
    areas, src = collision.touch_areas(db, it, "core")
    assert src == "predicted"
    assert "backend/app/sync.py" in areas and "backend/app/weak.py" not in areas


def test_predict_uses_linked_item_touchpoints_as_learned_signal(db, monkeypatch):
    _no_code_hits(monkeypatch)  # learned signal only
    known = _item(db, "Known area", touchpoints=["backend/app/auth.py"])
    fresh = _item(db, "Fresh ticket")  # no touchpoints
    links_svc.create_link(db, a=fresh.id, b=known.id, type_="dependency", project_id="core")
    areas, src = collision.touch_areas(db, fresh, "core")
    assert src == "predicted" and "backend/app/auth.py" in areas


def test_clusters_group_overlapping_and_split_independent(db, monkeypatch):
    _no_code_hits(monkeypatch)
    a = _item(db, "A", touchpoints=["backend/app/pay.py"])
    b = _item(db, "B", touchpoints=["backend/app/pay.py"])   # collides with A
    c = _item(db, "C", touchpoints=["web/src/cart.tsx"])     # independent
    clusters = collision.collision_clusters(db, [a, b, c], "core")

    ab = next(cl for cl in clusters if a.id in cl["items"])
    assert set(ab["items"]) == {a.id, b.id} and ab["collides"] is True and ab["predicted"] is False
    solo = next(cl for cl in clusters if c.id in cl["items"])
    assert solo["items"] == [c.id] and solo["collides"] is False
    assert clusters[0]["items"] == ab["items"]  # largest cluster first


def test_glob_or_directory_overlap_counts_as_collision(db, monkeypatch):
    _no_code_hits(monkeypatch)
    a = _item(db, "A", touchpoints=["backend/app/routers/items.py"])
    b = _item(db, "B", touchpoints=["backend/app/routers/*.py"])  # glob covers A
    clusters = collision.collision_clusters(db, [a, b], "core")
    assert len(clusters) == 1 and set(clusters[0]["items"]) == {a.id, b.id}


def test_predicted_cluster_is_flagged(db, monkeypatch):
    # both items lack touchpoints; a shared inferred path groups them, flagged predicted
    monkeypatch.setattr(code_graph, "search_code",
                        lambda db, q, pid, top_k=5: [(types.SimpleNamespace(path="backend/app/x.py"), 0.8)])
    a = _item(db, "infer A")
    b = _item(db, "infer B")
    clusters = collision.collision_clusters(db, [a, b], "core")
    assert len(clusters) == 1 and clusters[0]["collides"] and clusters[0]["predicted"] is True


def test_endpoint_returns_clusters_and_requires_auth(client, auth, monkeypatch):
    from app.services import code_graph as cg
    monkeypatch.setattr(cg, "search_code", lambda db, q, pid, top_k=5: [])

    a = client.post("/api/items", json={"title": "Pay A", "project_id": "core",
                    "touchpoints": ["backend/app/billing.py"]}, headers=auth).json()
    b = client.post("/api/items", json={"title": "Pay B", "project_id": "core",
                    "touchpoints": ["backend/app/billing.py"]}, headers=auth).json()

    assert client.get("/api/items/collision-clusters?project_id=core").status_code == 401
    r = client.get("/api/items/collision-clusters?project_id=core", headers=auth)
    assert r.status_code == 200
    pay = next(cl for cl in r.json()["clusters"] if a["id"] in cl["items"])
    assert {a["id"], b["id"]} <= set(pay["items"]) and pay["collides"] is True


def test_clusters_for_project_withholds_items_with_unmet_dependencies(db, monkeypatch):
    """GRPH-885: items whose blocked_by dependencies are unfinished are withheld from the
    partition. A cluster that includes a blocked item is a promise the divvy cannot keep."""
    _no_code_hits(monkeypatch)
    root = _item(db, "Root", touchpoints=["backend/app/spanner.py"])
    child = _item(db, "Child", touchpoints=["backend/app/spanner.py"])
    # child depends on root
    links_svc.create_link(db, a=child.id, b=root.id, type_="dependency", project_id="core")

    clusters = collision.clusters_for_project(db, "core")
    # Both items share touchpoints, so they would normally cluster together.
    # But child is blocked by root (not done), so only root should appear.
    all_items = [it for cl in clusters for it in cl["items"]]
    assert root.id in all_items
    assert child.id not in all_items


def test_clusters_for_project_withholds_items_with_manual_blocker(db, monkeypatch):
    """GRPH-885: items with a manual blocker field are also withheld."""
    _no_code_hits(monkeypatch)
    blocked = _item(db, "Blocked", touchpoints=["backend/app/x.py"])
    items_svc.update_item(db, blocked.id, blocker="Waiting on external API")

    clusters = collision.clusters_for_project(db, "core")
    all_items = [it for cl in clusters for it in cl["items"]]
    assert blocked.id not in all_items


def test_review_occupies_the_glob_after_its_reservation_drops(db, monkeypatch):
    """GRPH-886 CALL. Move the seed to review and drop its reservation. The sibling
    that shares a path git cannot merge must not be startable: not in an unheld cluster,
    and not a member `claim_cluster` can take. (Any other shared file is an overlap since
    GRPH-2841, so the shared path here is a migration.)

    Sabotage: delete the `_occupy_review_globs` call in `clusters_for_project`. This
    fails — the sibling is back in a free cluster and until would seed it.
    """
    from datetime import timedelta

    from app.models import Agent
    from app.services import fleet as fleet_svc

    _no_code_hits(monkeypatch)
    path = "backend/alembic/versions/0886_spanner.py"
    review_item = _item(db, "In Review", touchpoints=[path])
    sibling = _item(db, "Sibling", touchpoints=[path])
    _item(db, "Elsewhere", touchpoints=["backend/app/elsewhere886.py"])
    items_svc.update_item(db, review_item.id, status="review")
    from app.models import Item
    row = db.get(Item, review_item.id)
    row.review_claimed_by = "CORE-A886R"
    row.review_claimed_at = items_svc.utcnow()
    db.commit()

    agent = Agent(id="CORE-A886", project_id="core", number=1886, label="886",
                  active_role="worker")
    db.add(agent)
    db.commit()
    fleet_svc.reserve_areas(
        db, agent_id=agent.id, item_id=review_item.id,
        areas=[path],
        expires_at=items_svc.utcnow() + timedelta(seconds=600),
        predicted=False,
    )
    db.commit()
    fleet_svc.release_reservations(db, item_id=review_item.id)

    clusters = collision.clusters_for_project(db, "core")
    seedable = [it for cl in clusters if not cl.get("held_by") for it in cl["items"]]
    members = [it for cl in clusters for it in cl["items"]]
    assert sibling.id not in seedable
    assert sibling.id not in members, "a stripped sibling must not be claimable"
    assert review_item.id not in seedable, "the review id itself is not a seed"
    assert seedable, "work outside the review glob stays startable"
    review_cluster = next(cl for cl in clusters if review_item.id in cl["items"])
    assert "review" in (review_cluster.get("held_by") or [])


def test_prediction_survives_an_embedding_failure(db, monkeypatch):
    """`propose_allocation` predicts areas for every ready item without touchpoints. On
    2026-09-23 one such item's text overflowed the embedder, the provider raised out of
    `search_code`, and every planner call was a 500 for as long as the item stayed open — no
    spawn possible. Inference is one of two signals; losing it is logged, not fatal."""
    import httpx

    def boom(db_, q, pid, top_k=5):
        raise httpx.HTTPStatusError("500 input too large", request=None, response=None)

    monkeypatch.setattr(code_graph, "search_code", boom)
    it = _item(db, "No touchpoints, long text", desc="context " * 1200)
    areas, src = collision.touch_areas(db, it, "core")
    assert src == "predicted" and areas == []
    clusters = collision.collision_clusters(db, [it], "core")
    assert [c["items"] for c in clusters] == [[it.id]]


# ---- GRPH-1399: a test-folder glob does not reserve one named test file ---------------------

def test_a_test_folder_glob_and_a_named_test_file_are_test_glob_and_do_not_collide():
    from app.services import clustering
    from app.services import fleet as fleet_svc

    for glob, path in [("backend/tests/*", "backend/tests/test_b.py"),
                       ("web/src/__tests__/*", "web/src/__tests__/updates-settings.test.tsx"),
                       ("backend/tests/**", "backend/tests/sub/test_x.py"),
                       ("pkg/test/*", "pkg/test/thing_test.go")]:
        assert clustering.why_match(glob, path) == "test-glob", (glob, path)
        assert clustering.why_match(path, glob) == "test-glob", (path, glob)
        assert not clustering._match(glob, path)
        assert fleet_svc.areas_collide([glob], [path]) == []
        assert fleet_svc.areas_collide([path], [glob]) == []
    # Still collide: shared test files, a glob outside a test folder, two globs, one file.
    for x, y in [("backend/tests/*", "backend/tests/conftest.py"),
                 ("backend/tests/*", "backend/tests/fixtures/data.json"),
                 ("backend/app/services/*", "backend/app/services/fleet.py"),
                 ("backend/tests/*", "backend/tests/*"),
                 ("backend/tests/test_b.py", "backend/tests/test_b.py")]:
        assert fleet_svc.areas_collide([x], [y]) == [x], (x, y)
    # The clustering view names no reason for a pair it let through.
    assert collision._reasons(["backend/tests/*"], ["backend/tests/test_b.py"]) == []


@pytest.fixture()
def held_tests(client, auth, db, monkeypatch):
    """A fresh project whose holder is building an item declared `backend/tests/*` and holds
    that reservation, plus a second agent and a planner to claim or delegate after it."""
    from datetime import timedelta

    from app.models import Agent
    from app.services import fleet as fleet_svc

    _no_code_hits(monkeypatch)
    pid = client.post("/api/projects", json={"name": "TestGlob1399"}, headers=auth).json()["id"]
    agents = {}
    for n, name in enumerate(("holder", "other", "planner"), start=1):
        agents[name] = Agent(id=f"TG-A{n}", project_id=pid, number=9300 + n, label=name,
                             active_role="worker")
        db.add(agents[name])
    db.commit()

    def hold(areas):
        it = items_svc.create_item(db, title="holder build", project_id=pid,
                                   touchpoints=areas, status="next")
        assert items_svc.claim_item(db, it.id, agents["holder"].id, lease_seconds=600)
        fleet_svc.reserve_areas(db, agent_id=agents["holder"].id, item_id=it.id, areas=areas,
                                expires_at=items_svc.utcnow() + timedelta(seconds=600),
                                predicted=False)
        db.commit()
        return it

    def want(areas):
        return items_svc.create_item(db, title="adds one test", project_id=pid,
                                     touchpoints=areas, status="next")

    return types.SimpleNamespace(pid=pid, agents=agents, hold=hold, want=want)


def test_THE_CALL_a_held_test_glob_leaves_a_named_test_file_claimable_and_delegable(db, held_tests):
    """Sabotage: make `_match` ignore NON_COLLIDING (or drop the `test-glob` branch in
    `why_match`) and both the claim and the seat are refused again."""
    from app.services import delegation as dsvc
    from app.services import fleet as fleet_svc

    t = held_tests
    t.hold(["backend/tests/*", "backend/app/services/tour.py"])
    second = t.want(["backend/tests/test_b.py"])
    # A bound seat for it is not refused …
    dsvc.refuse_bound_collision(db, agent=t.agents["planner"], item=second)
    # … and the divvy hands it out.
    got = fleet_svc.claim_cluster(db, agent_id=t.agents["other"].id, project_id=t.pid)
    assert got["claimed"], got
    assert [i["stored_id"] for i in got["items"]] == [second.id]


def test_an_exact_hard_area_collision_still_blocks_and_names_both_areas(
        db, held_tests, monkeypatch):
    """On a HARD area (GRPH-1389): an ordinary file overlap is a soft lease and blocks nobody."""
    from app.services import delegation as dsvc
    from app.services import fleet as fleet_svc

    monkeypatch.setattr(fleet_svc, "HARD_AREAS", ("backend/alembic/versions",))

    t = held_tests
    t.hold(["backend/alembic/versions/0190_b.py"])
    second = t.want(["backend/alembic/versions/0190_b.py"])
    with pytest.raises(dsvc.DelegationRefused) as e:
        dsvc.refuse_bound_collision(db, agent=t.agents["planner"], item=second)
    assert "TG-A1" in str(e.value)
    assert "backend/alembic/versions/0190_b.py vs backend/alembic/versions/0190_b.py" in str(e.value)
    got = fleet_svc.claim_cluster(db, agent_id=t.agents["other"].id, project_id=t.pid)
    assert not got["claimed"]
    assert "backend/alembic/versions/0190_b.py vs backend/alembic/versions/0190_b.py" in got["reason"], got["reason"]


def test_a_glob_refusal_names_the_holders_glob_and_the_file_it_covers(
        db, held_tests, monkeypatch):
    """The 2026-11-07 refusal said only `reserved by GRPH-A14717`. It names the pair now."""
    from app.services import delegation as dsvc
    from app.services import fleet as fleet_svc

    monkeypatch.setattr(fleet_svc, "HARD_AREAS", ("backend/alembic/versions",))

    t = held_tests
    t.hold(["backend/alembic/versions/*"])
    second = t.want(["backend/alembic/versions/0190_b.py"])
    with pytest.raises(dsvc.DelegationRefused) as e:
        dsvc.refuse_bound_collision(db, agent=t.agents["planner"], item=second)
    assert "reserved by TG-A1 (backend/alembic/versions/* vs backend/alembic/versions/0190_b.py)" in str(e.value)
    assert e.value.detail["areas"] == "backend/alembic/versions/* vs backend/alembic/versions/0190_b.py"
    got = fleet_svc.claim_cluster(db, agent_id=t.agents["other"].id, project_id=t.pid)
    assert "backend/alembic/versions/* vs backend/alembic/versions/0190_b.py" in got["reason"], got["reason"]


# ---- GRPH-2609: function-level overlap -------------------------------------------------------


_AGENT_N = 98000


def _symbol_project(client, auth, db, name):
    """A fresh project and two unbound workers. The code map is this project's, not core's."""
    global _AGENT_N
    from app.models import Agent

    pid = client.post("/api/projects", json={"name": name}, headers=auth).json()["id"]
    agents = []
    for n in (1, 2):
        _AGENT_N += 1
        agent = Agent(id=f"{name}-A{n}", project_id=pid, number=_AGENT_N,
                      label=f"w{n}", active_role="worker")
        db.add(agent)
        agents.append(agent)
    db.commit()
    return pid, agents


def _place_symbols(db, pid, *, stale=()):
    """File nodes plus the public names the code map places on them."""
    nodes = [
        {"path": "pkg/a.py", "kind": "file"},
        {"path": "pkg/a.py::foo", "kind": "symbol", "name": "foo"},
        {"path": "pkg/a.py::bar", "kind": "symbol", "name": "bar"},
        {"path": "pkg/b.py", "kind": "file"},
        {"path": "pkg/b.py::only", "kind": "symbol", "name": "only"},
        {"path": "pkg/c.py", "kind": "file"},
        {"path": "pkg/c.py::left", "kind": "symbol", "name": "left"},
        {"path": "pkg/c.py::right", "kind": "symbol", "name": "right"},
    ]
    edges = [
        {"src": "pkg/a.py", "dst": "pkg/a.py::foo", "type": "owns"},
        {"src": "pkg/a.py", "dst": "pkg/a.py::bar", "type": "owns"},
        {"src": "pkg/b.py", "dst": "pkg/b.py::only", "type": "owns"},
        {"src": "pkg/c.py", "dst": "pkg/c.py::left", "type": "owns"},
        {"src": "pkg/c.py", "dst": "pkg/c.py::right", "type": "owns"},
    ]
    code_graph.describe_code(db, project_id=pid, nodes=nodes, edges=edges, prune=False)
    if stale:
        # A second call: this session does not autoflush, so `stale=` in the same call as
        # the insert does not see the new row. The map marks a path stale after it exists.
        code_graph.describe_code(db, project_id=pid, stale=list(stale))


def _next(db, pid, title, areas):
    return items_svc.create_item(db, title=title, project_id=pid, status="next",
                                 touchpoints=areas)


def _cluster_sets(db, pid):
    return {frozenset(c["items"]) for c in collision.clusters_for_project(db, pid)}


def test_symbol_rules_name_the_same_symbol_and_the_whole_file_and_leave_test_globs():
    """The string rule, before any graph. A test-folder glob over a named test symbol stays
    `test-glob`: `::` must not put GRPH-1399 back."""
    from app.services import clustering
    from app.services import fleet as fleet_svc

    assert clustering.why_match("pkg/a.py::foo", "pkg/a.py::bar") == ""
    assert clustering.why_match("pkg/a.py::Foo", "pkg/a.py::foo") == "exact"
    assert clustering.why_match("pkg/a.py", "pkg/a.py::foo") == "symbol-file"
    assert clustering.why_match("pkg/a.py::foo", "pkg/a.py/") == "symbol-file"
    assert clustering.why_match("Makefile::build", "Makefile::clean") == ""
    assert fleet_svc.areas_collide(["pkg/a.py::foo"], ["pkg/a.py::bar"]) == []
    assert fleet_svc.areas_collide(["pkg/a.py"], ["pkg/a.py::foo"]) == ["pkg/a.py"]
    assert clustering.why_match("backend/tests/*", "backend/tests/test_b.py::foo") == "test-glob"
    assert fleet_svc.areas_collide(
        ["backend/tests/*"], ["backend/tests/test_b.py::foo"]) == []
    # A glob is matched against the symbol's file. `*.py` does not fnmatch
    # `file.py::name`, and that miss used to split a whole-file name from the
    # function inside it. A pattern that does not name the file still does not.
    assert clustering.why_match("pkg/*.py", "pkg/a.py::foo") == "glob"
    assert clustering.why_match("pkg/a.py::foo", "pkg/*.py") == "glob"
    assert clustering.why_match("pkg/a.*", "pkg/a.py::foo") == "glob"
    assert clustering.why_match(
        "backend/app/services/*.py",
        "backend/app/services/fleet.py::areas_collide") == "glob"
    assert clustering.why_match("pkg/b*.py", "pkg/a.py::foo") == ""
    assert clustering.why_match("pkg/*.py", "other/a.py::foo") == ""
    assert fleet_svc.areas_collide(["pkg/*.py"], ["pkg/a.py::foo"]) == ["pkg/*.py"]
    assert fleet_svc.areas_collide(["pkg/a.py::foo"], ["pkg/*.py"]) == ["pkg/a.py::foo"]
    assert fleet_svc.areas_collide(
        ["backend/app/services/*.py"],
        ["backend/app/services/fleet.py::areas_collide"],
    ) == ["backend/app/services/*.py"]
    assert fleet_svc.areas_collide(["pkg/b*.py"], ["pkg/a.py::foo"]) == []
    # A filename pattern over a test file still collides. Only the folder glob
    # (`backend/tests/*`) is the non-colliding test-glob.
    assert clustering.why_match(
        "backend/tests/*.py", "backend/tests/test_b.py::foo") == "glob"
    assert fleet_svc.areas_collide(
        ["backend/tests/*.py"], ["backend/tests/test_b.py::foo"],
    ) == ["backend/tests/*.py"]


def test_disjoint_symbols_of_one_file_are_different_clusters_and_seat_together(
        client, auth, db, monkeypatch):
    """Two items naming different functions of one file are seated at the same time.

    Sabotage of the seating is the unplaced test below: this pair already did not collide
    before the symbol rule, so dropping the caller leaves this one green.
    """
    from app.services import fleet as fleet_svc

    _no_code_hits(monkeypatch)
    pid, agents = _symbol_project(client, auth, db, "SymSeat")
    _place_symbols(db, pid)
    foo = _next(db, pid, "edit foo", ["pkg/a.py::foo"])
    bar = _next(db, pid, "edit bar", ["pkg/a.py::bar"])
    assert _cluster_sets(db, pid) == {frozenset([foo.id]), frozenset([bar.id])}

    first = fleet_svc.claim_cluster(db, agent_id=agents[0].id, project_id=pid)
    second = fleet_svc.claim_cluster(db, agent_id=agents[1].id, project_id=pid)
    assert first["claimed"] and second["claimed"], (first, second)
    assert len(first["items"]) == 1 and len(second["items"]) == 1
    seated = {first["items"][0]["stored_id"], second["items"][0]["stored_id"]}
    assert seated == {foo.id, bar.id}


def test_two_private_functions_of_one_file_are_two_clusters(client, auth, db, monkeypatch):
    """GRPH-2817. `gban codemap` lists a private function as an `owns` edge and no node
    (cli/tests/test_codemap.py pins that shape), and that alone places `path::_name`.

    Without the edges, the map GRPH-2796 was seated on, both read as the whole file.
    """
    _no_code_hits(monkeypatch)
    path = "backend/app/services/links.py"
    names = ("_far_meta", "_touching")
    for title, edges, apart in (
        ("PrivOwned", [{"src": path, "dst": f"{path}::{n}", "type": "owns"} for n in names], True),
        ("PrivUnlisted", [], False),
    ):
        pid, _agents = _symbol_project(client, auth, db, title)
        code_graph.describe_code(db, project_id=pid, nodes=[{"path": path, "kind": "file"}],
                                 edges=edges, prune=False)
        far, touching = (_next(db, pid, f"edit {n}", [f"{path}::{n}"]) for n in names)
        want = ({frozenset([far.id]), frozenset([touching.id])} if apart
                else {frozenset([far.id, touching.id])})
        assert _cluster_sets(db, pid) == want, title


def test_the_same_symbol_or_the_whole_file_stays_one_cluster(client, auth, db, monkeypatch):
    """Same function, case aside, or one side naming the file: one cluster, one seat."""
    from app.services import fleet as fleet_svc

    _no_code_hits(monkeypatch)
    pid, agents = _symbol_project(client, auth, db, "SymSame")
    _place_symbols(db, pid)
    left = _next(db, pid, "foo lower", ["pkg/a.py::foo"])
    right = _next(db, pid, "foo upper", ["pkg/a.py::Foo"])
    assert _cluster_sets(db, pid) == {frozenset([left.id, right.id])}
    got = fleet_svc.claim_cluster(db, agent_id=agents[0].id, project_id=pid)
    assert {i["stored_id"] for i in got["items"]} == {left.id, right.id}

    pid2, agents2 = _symbol_project(client, auth, db, "SymFile")
    _place_symbols(db, pid2)
    whole = _next(db, pid2, "the file", ["pkg/a.py"])
    symbol = _next(db, pid2, "one function", ["pkg/a.py::foo"])
    assert _cluster_sets(db, pid2) == {frozenset([whole.id, symbol.id])}
    got = fleet_svc.claim_cluster(db, agent_id=agents2[0].id, project_id=pid2)
    assert {i["stored_id"] for i in got["items"]} == {whole.id, symbol.id}


def test_a_glob_covering_a_file_stays_one_cluster_with_a_symbol_in_it(
        client, auth, db, monkeypatch):
    """`pkg/*.py` names the file `pkg/a.py::foo` lives in, so they are one cluster.

    A symbol in a file the glob does not match stays out. Sabotage: compare the
    glob to the raw `file::name` again (drop the file-part branch in `why_match`).
    This cluster splits. The disjoint-symbols test stays green.
    """
    from app.services import fleet as fleet_svc

    _no_code_hits(monkeypatch)
    pid, agents = _symbol_project(client, auth, db, "SymGlob")
    _place_symbols(db, pid)
    wide = _next(db, pid, "every module", ["pkg/*.py"])
    foo = _next(db, pid, "one function", ["pkg/a.py::foo"])
    only = _next(db, pid, "the other file", ["pkg/b.py::only"])
    outside = _next(db, pid, "another tree", ["web/App.tsx::View"])
    assert _cluster_sets(db, pid) == {
        frozenset([wide.id, foo.id, only.id]),
        frozenset([outside.id]),
    }
    got = fleet_svc.claim_cluster(db, agent_id=agents[0].id, project_id=pid)
    assert {i["stored_id"] for i in got["items"]} == {wide.id, foo.id, only.id}

    pid2, _agents2 = _symbol_project(client, auth, db, "SymGlobMiss")
    _place_symbols(db, pid2)
    narrow = _next(db, pid2, "only b", ["pkg/b*.py"])
    other = _next(db, pid2, "function a", ["pkg/a.py::foo"])
    assert _cluster_sets(db, pid2) == {frozenset([narrow.id]), frozenset([other.id])}


def test_an_unplaced_symbol_reserves_the_file_and_only_that_file(client, auth, db, monkeypatch):
    """A name the map cannot place collides like the whole file.

    The pair that proves placement is an unplaced symbol against a *different* placed
    symbol of the same file. Unplaced against the bare file already collides by
    `symbol-file` with no rewrite, so that pair does not prove the caller.

    Sabotage: skip `resolve_symbol_areas` inside `touch_areas`. This test's unplaced-vs-foo
    pair becomes two clusters and both agents seat. The disjoint-symbols test above stays
    green — that is the hole of testing only the string rule.
    """
    from app.services import fleet as fleet_svc

    _no_code_hits(monkeypatch)
    pid, agents = _symbol_project(client, auth, db, "SymMiss")
    _place_symbols(db, pid)
    missing = _next(db, pid, "not in the map", ["pkg/a.py::missing"])
    placed = _next(db, pid, "a placed neighbour", ["pkg/a.py::foo"])
    areas, _src = collision.touch_areas(db, missing, pid)
    assert areas == ["pkg/a.py"]
    assert _cluster_sets(db, pid) == {frozenset([missing.id, placed.id])}
    got = fleet_svc.claim_cluster(db, agent_id=agents[0].id, project_id=pid)
    assert {i["stored_id"] for i in got["items"]} == {missing.id, placed.id}

    # A fallback on a.py does not chain a second file's disjoint symbols into the cluster.
    other_a = _next(db, pid, "missing plus left", ["pkg/a.py::missing", "pkg/c.py::left"])
    other_b = _next(db, pid, "only plus right", ["pkg/b.py::only", "pkg/c.py::right"])
    # `missing` and `placed` are claimed, so they are out of the claimable pool only while
    # the lease holds. Partition the four by the service the divvy uses, over the items
    # still next: the two new ones.
    assert _cluster_sets(db, pid) == {
        frozenset([other_a.id]), frozenset([other_b.id]),
    }

    # A fresh file the map parsed into no names places nothing: every symbol is the file.
    bare = client.post("/api/projects", json={"name": "SymEmptyFile"}, headers=auth).json()["id"]
    code_graph.describe_code(db, project_id=bare, prune=False, nodes=[
        {"path": "pkg/a.py", "kind": "file"},
        {"path": "pkg/b.py", "kind": "file"},
        {"path": "pkg/b.py::only", "kind": "symbol", "name": "only"},
    ], edges=[{"src": "pkg/b.py", "dst": "pkg/b.py::only", "type": "owns"}])
    a_foo = _next(db, bare, "unparsed foo", ["pkg/a.py::foo"])
    a_bar = _next(db, bare, "unparsed bar", ["pkg/a.py::bar"])
    b_only = _next(db, bare, "parsed only", ["pkg/b.py::only"])
    assert _cluster_sets(db, bare) == {
        frozenset([a_foo.id, a_bar.id]), frozenset([b_only.id]),
    }

    # A stale file places nothing, even while a fresh symbol node is still on the graph.
    stale_pid, _stale_agents = _symbol_project(client, auth, db, "SymStale")
    _place_symbols(db, stale_pid, stale=["pkg/a.py"])
    s_foo = _next(db, stale_pid, "stale foo", ["pkg/a.py::foo"])
    s_bar = _next(db, stale_pid, "stale bar", ["pkg/a.py::bar"])
    assert collision.touch_areas(db, s_foo, stale_pid)[0] == ["pkg/a.py"]
    assert _cluster_sets(db, stale_pid) == {frozenset([s_foo.id, s_bar.id])}

    # No graph at all: every symbol is unplaced. Unknown must not read as no collision.
    none_pid, _none_agents = _symbol_project(client, auth, db, "SymNone")
    n_foo = _next(db, none_pid, "no map foo", ["pkg/a.py::foo"])
    n_bar = _next(db, none_pid, "no map bar", ["pkg/a.py::bar"])
    n_other = _next(db, none_pid, "no map other file", ["pkg/b.py::only"])
    assert _cluster_sets(db, none_pid) == {
        frozenset([n_foo.id, n_bar.id]), frozenset([n_other.id]),
    }


def test_tsx_symbols_from_the_code_map_producer_split_a_file(client, auth, db, monkeypatch):
    """GRPH-2923. `gban code map`'s own edges for a `.tsx` file place its functions, so two
    items on two components are two clusters. A file it cannot parse still reserves whole."""
    import importlib
    from pathlib import Path

    src = Path(__file__).resolve().parents[2] / "cli" / "src"
    if not src.exists():
        pytest.skip("the CLI source is not in this checkout")
    monkeypatch.syspath_prepend(str(src))
    codemap = importlib.import_module("gban.codemap")
    good = ("import x from 'x'\nexport function Foo() {\n  return <p>Don't</p>\n}\n"
            "function Bar() {}\nexport const useBaz = () => 1\n")
    texts = {"a.tsx": good, "bad.tsx": good.replace("</p>", "</q>")}
    edges = [e for path, text in texts.items() for e in codemap.symbol_edges(path, text)]

    _no_code_hits(monkeypatch)
    pid, _agents = _symbol_project(client, auth, db, "SymTsx")
    code_graph.describe_code(db, project_id=pid, prune=False, edges=edges,
                             nodes=[{"path": p, "kind": "file"} for p in texts])
    index = code_graph.symbol_index(db, pid)
    for name in ("Foo", "Bar", "useBaz"):
        assert code_graph.resolve_symbol_areas([f"a.tsx::{name}"], index) == [f"a.tsx::{name}"]
    assert code_graph.resolve_symbol_areas(["bad.tsx::Foo"], index) == ["bad.tsx"]
    foo = _next(db, pid, "foo", ["a.tsx::Foo"])
    bar = _next(db, pid, "bar", ["a.tsx::Bar"])
    bad_foo = _next(db, pid, "bad foo", ["bad.tsx::Foo"])
    bad_bar = _next(db, pid, "bad bar", ["bad.tsx::Bar"])
    assert _cluster_sets(db, pid) == {
        frozenset([foo.id]), frozenset([bar.id]), frozenset([bad_foo.id, bad_bar.id])}


def test_a_symbol_touchpoint_warns_as_its_file():
    """The warning compares file paths. `path::name` is asked as `path`."""
    from app.routers.items import _warning_areas

    assert _warning_areas(["pkg/a.py::foo", "pkg/b.py", "web/src/*", "pkg/a.py::foo::bar"]) == [
        "pkg/a.py", "pkg/b.py", "web/src/*", "pkg/a.py::foo::bar"]


# ---- GRPH-3206: one load of the open items, without their bodies ------------------------------

def _statements(db):
    """`with _statements(db) as seen:` collects every statement the engine runs in the block."""
    from contextlib import contextmanager

    from sqlalchemy import event

    @contextmanager
    def _collect():
        seen: list[str] = []

        def hit(conn, cursor, statement, *a, **k):
            seen.append(" ".join(statement.split()))

        event.listen(db.get_bind(), "before_cursor_execute", hit)
        try:
            yield seen
        finally:
            event.remove(db.get_bind(), "before_cursor_execute", hit)
    return _collect()


def _open_item_loads(seen: list[str]) -> list[str]:
    """Statements that list the project's open items: `FROM items` filtered `status != done`."""
    import re

    return [s for s in seen if re.search(r"\bFROM items\b", s)
            and re.search(r"items\.status != ", s) and "items.id IN" not in s]


_AGENT_NUMBERS = __import__("itertools").count()


def _mixed_project(db, n: int, tag: str):
    """`n` ready items of every shape `clusters_for_project` treats apart: PRD items, a line
    fix, an item in review, a held reservation, a blocked dependent, a done blocker."""
    from datetime import timedelta

    from app.models import Agent, Item
    from app.services import fleet as fleet_svc
    from app.services import lines as lines_svc
    from app.services import prds as prds_svc

    prd = prds_svc.create_prd(db, title=f"P {tag}", project_id="core")
    try:
        line_id = lines_svc.create_line(db, "core").id
    except Exception:  # noqa: BLE001 — the project's one line already exists
        from app.models import Line
        line_id = db.query(Line).filter(Line.project_id == "core").first().id
    made = []
    for i in range(n):
        tp = [f"backend/app/m{tag}_{i % 7}.py"] if i % 5 else []
        made.append(_item(db, f"{tag} item {i}", touchpoints=tp, desc="body " * 400))
    for i, it in enumerate(made):
        row = db.get(Item, it.id)
        row.evidence = [{"kind": "note", "detail": "x" * 2000}]
        if i % 3 == 0:
            row.prd_id = prd.id
        elif i % 3 == 1 and i % 2:
            row.kind, row.line_id = "fix", line_id
    db.commit()
    reviews = made[1::10]  # one in ten is in review, so held reviews grow with the project
    for it in reviews:
        items_svc.update_item(db, it.id, status="review")
    links_svc.create_link(db, a=made[2].id, b=made[3].id, type_="dependency", project_id="core")
    done = _item(db, f"{tag} done blocker", touchpoints=["backend/app/done.py"])
    db.get(Item, done.id).status = "done"  # the row, not the attested path to done
    db.commit()
    links_svc.create_link(db, a=made[4].id, b=done.id, type_="dependency", project_id="core")
    # One number per tag: (project, number) is unique, and Postgres enforces it.
    agent = Agent(id=f"CORE-A{tag}", project_id="core", number=32060 + next(_AGENT_NUMBERS),
                  label=tag, active_role="worker")
    db.add(agent)
    db.commit()
    # Each review is held by its own live reviewer: a hold read asks for the holder's row.
    for it in reviews:
        reviewer = Agent(id=f"CORE-R{tag}{it.number}", project_id="core",
                         number=32060 + next(_AGENT_NUMBERS), label="reviewer",
                         active_role="worker", last_seen_at=items_svc.utcnow())
        db.add(reviewer)
        row = db.get(Item, it.id)
        row.review_claimed_by, row.review_claimed_at = reviewer.id, items_svc.utcnow()
    db.commit()
    fleet_svc.reserve_areas(db, agent_id=agent.id, item_id=made[6].id,
                            areas=list(made[6].touchpoints or ["backend/app/held.py"]),
                            expires_at=items_svc.utcnow() + timedelta(seconds=600),
                            predicted=False)
    db.commit()
    return prd.id, line_id, made


def test_clusters_load_the_open_items_once_and_without_their_bodies(db, monkeypatch):
    """GRPH-3206. `collision_clusters` listed the open items, then `prio.context` listed them
    again, both with every description and evidence: 20% of a box's API time.

    Sabotage: pass no `items=` to `prio.context` in `clusters_for_project` (two loads), or
    drop `light=True` there (the bodies come back)."""
    _no_code_hits(monkeypatch)
    _mixed_project(db, 12, "once")
    db.expunge_all()
    with _statements(db) as seen:
        collision.clusters_for_project(db, "core")
    loads = _open_item_loads(seen)
    assert len(loads) == 1, loads
    assert "items.evidence" not in loads[0] and "items.description" not in loads[0]


@pytest.mark.parametrize("kw", [{}, {"repo": "github.com/acme/app"}, {"status": ""}])
def test_clusters_query_count_does_not_grow_with_open_items(db, monkeypatch, kw):
    """GRPH-3206. Deferring the bodies must not turn one slow select into one per row: the
    touch-area prediction reads a description, and so does nothing else. Nor does a held
    review read its reviewer's row, or `repo=` the project's row, once per item.

    Sabotage: delete the `load_whole` call in `_areas_for`; the count grows with the items
    that have no touchpoints. Drop `holders=` at `_occupy_review_globs`; it grows with the
    held reviews. Call `builds_in` without the repos; the `repo` case grows with the items.

    A blank status lists every item, done ones too, in a second light load: it is bounded
    here as well, and `many > few > 0` fails if it answers an empty board."""
    _no_code_hits(monkeypatch)
    _, _, made = _mixed_project(db, 10, "small")
    _other_repo(db, made)
    db.expunge_all()
    with _statements(db) as small:
        few = collision.clusters_for_project(db, "core", **kw)
    _, _, made = _mixed_project(db, 40, "large")
    _other_repo(db, made)
    db.expunge_all()
    with _statements(db) as large:
        many = collision.clusters_for_project(db, "core", **kw)
    assert sum(len(c["items"]) for c in many) > sum(len(c["items"]) for c in few) > 0
    assert len(large) == len(small), (len(small), len(large))


def test_clusters_answer_is_unchanged_by_the_single_light_load(db, monkeypatch):
    """GRPH-3206. Same answer as the two whole loads it replaces, for every scope a drain asks.

    Sabotage: filter the pool with `status == "next"` instead of keeping every open item; the
    review member and the backlog items drop out of the new answer."""
    from app.services import prioritization as prio

    _no_code_hits(monkeypatch)
    from app.services import fleet as fleet_svc

    prd_id, line_id, made = _mixed_project(db, 18, "same")
    _other_repo(db, made)
    # One clock for both runs: a live review hold answers `lapses_in` in whole seconds.
    at = items_svc.utcnow()
    real_read = fleet_svc.review_hold_read
    monkeypatch.setattr(fleet_svc, "review_hold_read",
                        lambda item, **k: real_read(item, **{"now": at, **k}))

    def answers():
        out = []
        for kw in ({}, {"prd_id": prd_id}, {"line_id": line_id}, {"status": "backlog"},
                   {"repo": _REPO}, {"repo": "github.com/acme/elsewhere"}):
            db.expunge_all()
            out.append(collision.clusters_for_project(db, "core", **kw))
        return out

    new = answers()
    real_list, real_ctx = items_svc.list_items, prio.context
    monkeypatch.setattr(items_svc, "list_items",
                        lambda *a, light=False, **k: real_list(*a, **k))
    monkeypatch.setattr(prio, "context",
                        lambda db_, pid, *, open_only=False, items=None:
                        real_ctx(db_, pid, open_only=open_only))
    # The base's readers: one project row per item for `repo=`, one agent row per hold read.
    monkeypatch.setattr(items_svc, "project_repos", lambda db_, items: None)
    monkeypatch.setattr(fleet_svc, "review_holder_agents", lambda db_, items: None)
    old = answers()
    assert new == old
    assert new[4] != new[0] and new[5] != new[4], "`repo=` filters the fixture"
    assert any(c.get("held_by") for c in new[0]), "the fixture holds a reservation"
    assert any(len(c["items"]) for c in new[1]) and any(len(c["items"]) for c in new[2])


def test_clusters_read_only_the_reviewers_a_hold_read_consults(db, monkeypatch):
    """GRPH-3206. The reviewers are read once, and only the ones `review_claim_lapse` asks
    for: a hold with no claim time, or one past the ceiling, is settled by the clock, and the
    one read must not build that agent — a roster of long-gone reviewers is what
    `propose_allocation` is bounded against (GRPH-2319, test_fleet_roster_bound).

    Sabotage: drop the claim-time filter in `fleet.review_holder_agents` (every holder is
    built)."""
    from datetime import timedelta

    from sqlalchemy import event

    from app.models import Agent, Item
    from app.services import fleet as fleet_svc

    _no_code_hits(monkeypatch)
    _, _, made = _mixed_project(db, 40, "held")
    held = [it.id for it in made[1::10]]
    assert len(held) == 4
    untimed, aged, live = held[0], held[1], set(held[2:])
    db.get(Item, untimed).review_claimed_at = None
    db.get(Item, aged).review_claimed_at = items_svc.utcnow() - timedelta(
        seconds=fleet_svc.review_hold_ceiling_seconds() + 60)
    db.commit()
    holder_of = {i: db.get(Item, i).review_claimed_by for i in held}
    at = items_svc.utcnow()
    real_read = fleet_svc.review_hold_read
    monkeypatch.setattr(fleet_svc, "review_hold_read",
                        lambda item, **k: real_read(item, **{"now": at, **k}))

    def run():
        db.expunge_all()
        built: set[str] = set()

        def _load(target, context):
            built.add(target.id)

        event.listen(Agent, "load", _load)
        try:
            with _statements(db) as seen:
                out = collision.clusters_for_project(db, "core")
        finally:
            event.remove(Agent, "load", _load)
        return built, [s for s in seen if "FROM agents" in s], out

    built, reads, new = run()
    reviewers = set(holder_of.values())  # the fixture's reservation holder is another read
    assert built & reviewers == {holder_of[i] for i in live}, "only the holders consulted"
    # Two agent statements whatever the number of holds: the reviewers, and the holder of
    # the fixture's reservation.
    assert len(reads) == 2, reads
    # The same answer as one agent read per hold, lapsed holds included.
    monkeypatch.setattr(fleet_svc, "review_holder_agents", lambda db_, items: None)
    _, _, old = run()
    assert new == old


# ---- GRPH-3206: the same bounds at the `collision_clusters` CALL, not only at the service ----

_REPO = "github.com/acme/app"


def _tool_key(client, auth) -> str:
    return client.post("/api/api-keys", json={"name": "clusters", "project_id": "core",
                                              "scopes": ["read", "write"]},
                       headers=auth).json()["plaintext"]


def _tool(client, key, args=None):
    r = client.post("/api/mcp", json={"jsonrpc": "2.0", "id": 1, "method": "tools/call",
                                      "params": {"name": "collision_clusters",
                                                 "arguments": args or {}}},
                    headers={"X-API-Key": key})
    assert r.status_code == 200, r.text
    res = r.json()["result"]
    assert not res.get("isError"), res
    return res["structuredContent"]


def _other_repo(db, made):
    """Every fourth item names a repository other than the project's, so `repo=` filters."""
    from app.models import Item, Project

    db.get(Project, "core").repo_url = _REPO
    for it in made[::4]:
        db.get(Item, it.id).repo = "github.com/acme/elsewhere"
    db.commit()


def _body_reads(seen: list[str]) -> list[str]:
    """Statements that read an item's description or evidence and are not the one batched
    fill for the named consumers (`load_whole`: `WHERE items.id IN (...)`)."""
    return [s for s in seen if ("items.evidence" in s or "items.description" in s)
            and s.startswith("SELECT") and "items.id IN" not in s]


def _without_key_stamp(seen: list[str]) -> list[str]:
    """GRPH-3321: the auth layer's throttled `last_used` stamp is not the tool's work. It
    fires at most once a minute per key (`apikey._touch_last_used`), so a host that leaves a
    minute between the two measured calls adds one to the second. It is counted out by name,
    not by loosening the comparison to "at most one more" — that would hide a real extra query."""
    return [s for s in seen if not s.startswith("UPDATE api_keys SET last_used")]


@pytest.mark.parametrize("args", [{}, {"repo": _REPO}, {"holds": True}])
def test_the_tool_call_query_count_does_not_grow_with_open_items(client, auth, db, monkeypatch,
                                                                 args):
    """GRPH-3206, at the MCP call. The service was bounded and the tool was not: it rendered
    each member's key with `db.get(Item, i).key`, a whole-row select per item with its
    description and evidence, and `repo=` read the project row once per item.

    GRPH-3321: the throttle's clock is moved past its 60 s window just before the second
    measured call, so every run exercises the re-stamp a slow host causes between the calls;
    the stamp is counted out by name (`_without_key_stamp`) and the comparison stays exact.

    Sabotage: render the keys with `db.get(Item, i).key` again in `tool_collision_clusters`
    (every case fails), or call `builds_in` without the repos read once (`repo` case fails)."""
    from app.models import TouchPrediction
    from app.security import apikey

    _no_code_hits(monkeypatch)
    key = _tool_key(client, auth)
    _, _, made = _mixed_project(db, 10, "tsmall")
    _other_repo(db, made)
    db.close()
    _tool(client, key, args)  # the key's first call writes its first use
    # GRPH-3219: both measured calls store every prediction, so the store is counted too.
    db.query(TouchPrediction).delete()
    db.commit()
    with _statements(db) as small:
        few = _tool(client, key, args)
    _, _, made = _mixed_project(db, 50, "tlarge")
    _other_repo(db, made)
    db.query(TouchPrediction).delete()
    db.commit()
    db.close()
    real_monotonic = apikey.time.monotonic
    monkeypatch.setattr(apikey, "time", types.SimpleNamespace(
        monotonic=lambda: real_monotonic() + apikey.LAST_USED_THROTTLE_SECONDS + 49))
    with _statements(db) as large:
        many = _tool(client, key, args)
    small, large = _without_key_stamp(small), _without_key_stamp(large)
    n_few = sum(len(c["items"]) for c in few["clusters"])
    assert sum(len(c["items"]) for c in many["clusters"]) > n_few > 0
    assert len(large) == len(small), (len(small), len(large))
    assert _body_reads(small) == [] and _body_reads(large) == []
    assert not [s for s in large if "FROM items" in s and "WHERE items.id = " in s]


def test_the_tool_call_renders_the_same_keys(client, auth, db, monkeypatch):
    """GRPH-3206. The batched key read answers what `db.get(Item, i).key` answered: every
    member's key, in the service's order, for every scope.

    Sabotage: return the stored id instead of the rendered key in `rendered_keys`."""
    from app.models import Item

    _no_code_hits(monkeypatch)
    key = _tool_key(client, auth)
    prd_id, line_id, made = _mixed_project(db, 18, "tkeys")
    _other_repo(db, made)
    for args, kw in (({}, {}), ({"repo": _REPO}, {"repo": _REPO}),
                     ({"status": "backlog"}, {"status": "backlog"})):
        db.expunge_all()
        want = collision.clusters_for_project(db, "core", **kw)
        want = [[db.get(Item, i).key for i in c["items"]] for c in want]
        got = [c["items"] for c in _tool(client, key, args)["clusters"]]
        assert got == want and any(got), args
        assert all(k.split("-")[-1].isdigit() for ks in got for k in ks)


@pytest.mark.parametrize("status", ["backlog", "next", "review", "in_progress", "done", ""])
def test_a_status_scope_keeps_that_status_and_a_blank_one_keeps_every_item(
        client, auth, db, monkeypatch, status):
    """GRPH-3206. The status filter moved from the query into Python with the single load, and
    no test read a member's status: the same-answer test above runs the same filter on both
    of its sides. So the members are checked here against the rows themselves, at the service,
    at the MCP tool and at the REST route. A blank status is no filter, as it is to
    `list_items`: every item, done ones included. Compared to each row it answered nothing.

    Sabotage: `pool = list(open_items)` for a named status (every open item comes back), or
    drop `status and` from that branch (a blank status answers an empty board)."""
    from app.models import Item

    _no_code_hits(monkeypatch)
    key = _tool_key(client, auth)
    _, _, made = _mixed_project(db, 20, "status")
    for it in made[5:9]:
        db.get(Item, it.id).status = "next"
    db.get(Item, made[9].id).status = "in_progress"
    db.commit()
    rows = db.query(Item).filter(Item.project_id == "core").all()
    assert {"backlog", "next", "review", "in_progress", "done"} <= {r.status for r in rows}
    at, keys = {r.id: r.status for r in rows}, {r.id: r.key for r in rows}
    # The fixture's own rows are all startable but made[2], which waits on made[3]. The
    # seeded rows beside them carry blockers of their own, so they are held to their status.
    mine = {it.id for it in made} | {r.id for r in rows if r.title == "status done blocker"}
    want = {i for i in mine if (not status or at[i] == status) and i != made[2].id}
    assert want and (status or len(want) == len(mine) - 1)

    def check(members, name=lambda i: i):
        assert len(members) == len(set(members)), (status, members)
        assert {m for m in members if m in {name(i) for i in mine}} == {name(i) for i in want}
        said = {name(i): at[i] for i in at}
        if status:
            assert {said[m] for m in members} == {status}, "a member of another status"
        else:
            assert {said[m] for m in members} >= {"backlog", "next", "review", "in_progress",
                                                  "done"}, "a blank status is no filter"

    db.expunge_all()
    check([i for c in collision.clusters_for_project(db, "core", status=status)
           for i in c["items"]])
    db.close()
    check([k for c in _tool(client, key, {"status": status})["clusters"] for k in c["items"]],
          name=keys.get)
    r = client.get(f"/api/items/collision-clusters?project_id=core&status={status}",
                   headers=auth)
    assert r.status_code == 200, r.text
    check([i for c in r.json()["clusters"] for i in c["items"]])


# ---- An open update maintenance ticket holds back other tickets over its files (GRPH-3563) ----

def test_conflicts_keep_literal_filenames_through_reports_and_holds(db, monkeypatch):
    from app.models import Item
    from app.services import contributions as contrib
    from app.services import lines as lines_svc

    _no_code_hits(monkeypatch)
    repo, target = "github.com/acme/app", "github.com/upstream/project"
    if lines_svc.get_line(db, "core") is None:
        lines_svc.create_line(db, "core", "Maintenance")
    contrib.set_contribution(
        db, "core", repo, method="fork", target_repo=target, target_branch="trunk")
    earlier = _item(db, "Edited the space file", touchpoints=[" "])
    earlier.status = "done"
    db.commit()
    files = ["shared.py", " ", " leading.py", "trailing.py "]
    result = contrib.file_update_problem(
        db, "core", repo, target_repo=target, target_branch="trunk",
        target_commit="a" * 40, conflict_files=files,
    )
    ticket = db.get(Item, result["id"])
    assert ticket.touchpoints == files
    assert earlier.key in ticket.description
    for path in files:
        assert contrib._code_span(path) in ticket.description

    items_svc.update_item(db, ticket.id, touchpoints=["builder.py"])
    assert ticket.touchpoints == files + ["builder.py"]
    siblings = [_item(db, f"Sibling {i}", touchpoints=[path]) for i, path in enumerate(files)]
    separate = _item(db, "Different filename", touchpoints=["leading.py"])
    wildcard = _item(db, "Wildcard", touchpoints=["*"])
    holds = collision.update_ticket_holds(db, "core")
    assert holds[0]["files"] == files + ["builder.py"]
    for sibling in siblings:
        assert collision.item_held_by_update_ticket(sibling, holds, repo=repo) == ticket.key
    assert collision.item_held_by_update_ticket(separate, holds, repo=repo) == ""
    assert collision.item_held_by_update_ticket(wildcard, holds, repo=repo) == ticket.key
    clusters = collision.clusters_for_project(db, "core")
    members = {i for cluster in clusters for i in cluster["items"]}
    assert ticket.id in members
    assert members.isdisjoint(sibling.id for sibling in siblings)

    changed = ["shared.py", "trailing.py ", " new.py "]
    second = contrib.file_update_problem(
        db, "core", repo, target_repo=target, target_branch="trunk",
        target_commit="b" * 40, conflict_files=changed,
    )
    assert second["id"] == ticket.id
    holds = collision.update_ticket_holds(db, "core")
    assert set(holds[0]["files"]) == {*changed, "builder.py"}
    assert collision.item_held_by_update_ticket(siblings[1], holds, repo=repo) == ""


def test_an_open_maintenance_ticket_holds_back_every_ticket_over_its_files(db, monkeypatch):
    """A ticket that would edit a conflicting file is not handed out until the ticket is done."""
    from app.models import Item, Project
    from app.services import contributions as contrib
    from app.services import lines as lines_svc

    _no_code_hits(monkeypatch)
    repo, target = "github.com/acme/app", "github.com/upstream/project"
    db.get(Project, "core").repo_url = repo
    db.commit()
    if lines_svc.get_line(db, "core") is None:
        lines_svc.create_line(db, "core", "Maintenance")
    contrib.set_contribution(
        db, "core", repo, method="fork", target_repo=target, target_branch="trunk")
    problem = contrib.file_update_problem(
        db, "core", repo, target_repo=target, target_branch="trunk",
        target_commit="a" * 40, conflict_files=["backend/app/shared.py"],
    )
    ticket = db.get(Item, problem["id"])
    sibling = _item(db, "Sibling over conflict", touchpoints=["backend/app/shared.py"])
    another_repo = items_svc.create_item(
        db, title="Another repository's ticket", project_id="core",
        touchpoints=["backend/app/shared.py"], repo="github.com/acme/other")
    elsewhere = _item(db, "Elsewhere", touchpoints=["backend/app/other.py"])

    clusters = collision.clusters_for_project(db, "core")
    members = [i for cl in clusters for i in cl["items"]]
    assert ticket.id in members
    assert sibling.id not in members, "a held sibling must not be handed out"
    assert another_repo.id in members, "a hold is per repository"
    assert elsewhere.id in members
    ticket_cluster = next(cl for cl in clusters if ticket.id in cl["items"])
    assert not ticket_cluster.get("held_by"), "the maintenance ticket itself stays claimable"
    row = next(r for r in ticket_cluster["held_because"]
               if r.get("reserved") == "maintenance")
    assert row["by"] == ticket.key
    assert sibling.key in row["held"]
    assert "backend/app/shared.py" in row["holds"]
    holds = collision.update_ticket_holds(db, "core")
    assert collision.item_held_by_update_ticket(sibling, holds, repo=repo) == ticket.key
    assert collision.item_held_by_update_ticket(ticket, holds, repo=repo) == ""

    # Done: the sibling is handed out again.
    ticket.status = "done"
    db.commit()
    clusters = collision.clusters_for_project(db, "core")
    members = [i for cl in clusters for i in cl["items"]]
    assert sibling.id in members
    assert collision.update_ticket_holds(db, "core") == []


def test_a_maintenance_hold_follows_the_project_first_repository_and_holds_unknown(
        db, monkeypatch):
    """An item with no repository builds in its project's first repository; when that is
    unknown too it is held conservatively, because it could be the ticket's repository."""
    from app.models import Item, Project
    from app.services import contributions as contrib
    from app.services import lines as lines_svc

    _no_code_hits(monkeypatch)
    repo, target = "github.com/acme/app", "github.com/upstream/project"
    if lines_svc.get_line(db, "core") is None:
        lines_svc.create_line(db, "core", "Maintenance")
    contrib.set_contribution(
        db, "core", repo, method="fork", target_repo=target, target_branch="trunk")
    problem = contrib.file_update_problem(
        db, "core", repo, target_repo=target, target_branch="trunk",
        target_commit="a" * 40, conflict_files=["backend/app/shared.py"],
    )
    ticket = db.get(Item, problem["id"])
    no_repo = _item(db, "No explicit repository", touchpoints=["backend/app/shared.py"])
    holds = collision.update_ticket_holds(db, "core")

    # No project default: the item's repository is unknown, so it is held.
    db.get(Project, "core").repo_url = None
    db.commit()
    assert collision.item_held_by_update_ticket(no_repo, holds, repo=None) == ticket.key
    clusters = collision.clusters_for_project(db, "core")
    assert no_repo.id not in [i for cl in clusters for i in cl["items"]]

    # Project default is another repository: the no-repo item is not held.
    db.get(Project, "core").repo_url = "github.com/acme/other"
    db.commit()
    clusters = collision.clusters_for_project(db, "core")
    assert no_repo.id in [i for cl in clusters for i in cl["items"]]
