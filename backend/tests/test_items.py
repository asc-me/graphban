"""Effort field validation — negative effort must be refused on both write paths.

**Found by doing it.** `create_item` coaxed effort through `int(effort or 0)` and
`update_item` wrote it raw via `setattr`, so an agent could ships `effort=-5` and
the item would carry it. That value falls below `ADVERSARIAL_EFFORT_THRESHOLD`,
so the adversarial-evidence gate never fires and the item signs off without a
required sabotage receipt. A field that decides whether a gate should fire
must not accept a value with no meaning.
"""
from __future__ import annotations

import pytest

from app.services import items as items_svc


@pytest.fixture()
def db(client):
    from app.db import SessionLocal
    s = SessionLocal()
    try:
        yield s
    finally:
        s.close()


# ---- create_item ----------------------------------------------------------------------


def test_create_item_with_negative_effort_raises_valueerror(db):
    """A negative effort argument to `create_item` raises ValueError."""
    with pytest.raises(ValueError, match="negative effort"):
        items_svc.create_item(db, title="bad effort", project_id="core", effort=-1)


def test_create_item_with_large_negative_effort_raises_valueerror(db):
    """Even a large negative effort is refused."""
    with pytest.raises(ValueError, match="negative effort"):
        items_svc.create_item(db, title="very bad effort", project_id="core", effort=-999)


def test_create_item_with_zero_effort_succeeds(db):
    """Zero effort is legal — it means 'not estimated'."""
    item = items_svc.create_item(db, title="zero effort", project_id="core", effort=0)
    assert item.effort == 0


def test_create_item_with_null_effort_defaults_to_zero(db):
    """None effort falls back to 0 without error."""
    item = items_svc.create_item(db, title="null effort", project_id="core", effort=None)
    assert item.effort == 0


def test_create_item_with_string_effort_succeeds(db):
    """A valid string effort is coerced."""
    item = items_svc.create_item(db, title="string effort", project_id="core", effort="3")
    assert item.effort == 3


# ---- update_item ----------------------------------------------------------------------


def test_update_item_with_negative_effort_raises_valueerror(db):
    """Updating an item's effort to a negative value raises ValueError."""
    item = items_svc.create_item(db, title="good effort", project_id="core", effort=5)
    with pytest.raises(ValueError, match="negative effort"):
        items_svc.update_item(db, item.id, effort=-1)


def test_update_item_with_string_negative_effort_raises_valueerror(db):
    """A string that converts to negative effort is also refused."""
    item = items_svc.create_item(db, title="good effort", project_id="core", effort=5)
    with pytest.raises(ValueError, match="negative effort"):
        items_svc.update_item(db, item.id, effort="-1")


def test_update_item_with_zero_effort_succeeds(db):
    """Zero effort is legal on update — it means 'not estimated'."""
    item = items_svc.create_item(db, title="good effort", project_id="core", effort=5)
    items_svc.update_item(db, item.id, effort=0)
    db.refresh(item)
    assert item.effort == 0


def test_update_item_with_null_effort_is_a_noop(db):
    """Passing None does not change the effort (it is equivalent to not providing the field)."""
    item = items_svc.create_item(db, title="good effort", project_id="core", effort=5)
    items_svc.update_item(db, item.id, effort=None)
    db.refresh(item)
    assert item.effort == 5


# ---- the lease survives update_item, and an empty lease is named (GRPH-2497) ----------
#
# Seen on GRPH-2496: a bound worker added a touchpoint, the reply came back `next` with no
# holder, and its `heartbeat` was refused as "another agent holds the lease" while nobody
# did. The worker then set `status=in_progress`, which moved the status and claimed nothing,
# leaving an in_progress row no claim path takes. The touchpoint write does not release the
# claim (pinned below); the release came from elsewhere. What this pins is that each of the
# three surfaces tells the truth and none strands the row.


def _mcp(client, key, name, args=None):
    r = client.post(
        "/api/mcp",
        json={"jsonrpc": "2.0", "id": 1, "method": "tools/call",
              "params": {"name": name, "arguments": args or {}}},
        headers={"X-API-Key": key},
    )
    assert r.status_code == 200, r.text
    return r.json()["result"]


def _ok(res) -> dict:
    assert not res.get("isError"), res
    return res["structuredContent"]


def _err(res) -> dict:
    assert res.get("isError"), res
    return res["structuredContent"]["error"]


@pytest.fixture()
def lease_key(client, auth):
    proj = client.post("/api/projects", json={"name": "Leases"}, headers=auth).json()["id"]
    return client.post("/api/api-keys", json={"name": "fleet", "project_id": proj,
                                              "scopes": ["read", "write"]},
                       headers=auth).json()["plaintext"]


def _agent(client, key, label) -> str:
    return _ok(_mcp(client, key, "register_agent",
                    {"label": label, "branch": f"gb/{label}"}))["agent_id"]


def _next_item(client, key, title, touchpoints) -> str:
    return _ok(_mcp(client, key, "create_item", {
        "title": title, "status": "next", "touchpoints": touchpoints,
        "description": "## Acceptance\n- it works"}))["id"]


def _row(db, item_id):
    from app.models import Item
    db.expire_all()
    return db.get(Item, item_id)


def test_a_touchpoint_add_keeps_the_claim_and_the_heartbeat_succeeds(client, lease_key, db):
    """Sabotage: in `items.update_item`, clear `claimed_by`/`assignee` and set `status=next`
    when touchpoints arrive. The row assertions and the heartbeat both fail."""
    worker = _agent(client, lease_key, "worker")
    item = _next_item(client, lease_key, "the claimed work", ["backend/app/a.py"])
    assert items_svc.claim_item(db, item, worker) is not None
    before = _row(db, item)
    claimed_at, status = before.claimed_at, before.status

    out = _ok(_mcp(client, lease_key, "update_item", {
        "id": item, "agent_id": worker, "touchpoints": ["fleet/tests/test_until.py"]}))
    assert out["claimed_by"] == worker and out["status"] == "in_progress"
    row = _row(db, item)
    assert row.claimed_by == worker and row.assignee == worker
    assert row.status == status and row.claimed_at == claimed_at
    assert "fleet/tests/test_until.py" in row.touchpoints

    # And removing one keeps it too.
    _ok(_mcp(client, lease_key, "update_item", {
        "id": item, "agent_id": worker, "touchpoints_remove": ["fleet/tests/test_until.py"]}))
    assert _row(db, item).claimed_by == worker

    hb = _ok(_mcp(client, lease_key, "heartbeat", {"id": item, "agent_id": worker}))
    assert hb["claimed_by"] == worker


def test_heartbeat_on_an_unclaimed_item_says_nobody_holds_it(client, lease_key, db):
    """Sabotage: restore the fixed hint "another agent holds the lease". Fails on both
    asserts about the wording."""
    worker = _agent(client, lease_key, "worker")
    item = _next_item(client, lease_key, "nobody's", ["backend/app/b.py"])
    key = _row(db, item).key

    err = _err(_mcp(client, lease_key, "heartbeat", {"id": item, "agent_id": worker}))
    text = f"{err['message']} {err.get('hint') or ''}"
    assert err["code"] == "conflict"
    assert "not the lease holder" in err["message"]  # gbfleet classifies by this phrase
    assert f"no one holds the lease on {key}" in err["message"]
    assert "claim" in (err.get("hint") or "")
    assert "another agent" not in text


def test_heartbeat_on_an_item_held_by_another_names_the_holder(client, lease_key, db):
    holder = _agent(client, lease_key, "holder")
    other = _agent(client, lease_key, "other")
    item = _next_item(client, lease_key, "held", ["backend/app/c.py"])
    assert items_svc.claim_item(db, item, holder) is not None

    err = _err(_mcp(client, lease_key, "heartbeat", {"id": item, "agent_id": other}))
    assert "not the lease holder" in err["message"] and holder in err["message"]


def test_setting_in_progress_on_an_unclaimed_item_claims_it_for_the_caller(
        client, lease_key, db):
    """Sabotage: drop the `claim_for_in_progress` call in the update_item handler. The row
    reads in_progress with `claimed_by` None and the heartbeat is refused."""
    worker = _agent(client, lease_key, "worker")
    item = _next_item(client, lease_key, "started by update", ["backend/app/d.py"])

    out = _ok(_mcp(client, lease_key, "update_item",
                   {"id": item, "status": "in_progress", "agent_id": worker}))
    assert out["status"] == "in_progress" and out["claimed_by"] == worker
    row = _row(db, item)
    assert row.status == "in_progress" and row.claimed_by == worker
    _ok(_mcp(client, lease_key, "heartbeat", {"id": item, "agent_id": worker}))


def test_setting_in_progress_on_an_unheld_in_progress_item_is_refused(client, lease_key, db):
    """The stranded row: in_progress, nobody holding it. No claim path takes it, so the call
    is refused and names the way out rather than writing an unheld in_progress."""
    worker = _agent(client, lease_key, "worker")
    item = _next_item(client, lease_key, "stranded", ["backend/app/e.py"])
    row = _row(db, item)
    row.status = "in_progress"
    db.commit()

    err = _err(_mcp(client, lease_key, "update_item",
                    {"id": item, "status": "in_progress", "agent_id": worker}))
    assert err["code"] == "conflict"
    assert "no lease holder" in err["message"] and "status=next" in err["message"]
    row = _row(db, item)
    assert row.status == "in_progress" and row.claimed_by is None


def test_a_touchpoint_add_that_collides_with_a_held_area_is_refused_and_the_claim_stands(
        client, lease_key, db, monkeypatch):
    """Sabotage: drop the `refuse_held_touchpoints` call. The add lands on the reserved
    migration path and the refusal assertions fail."""
    from datetime import timedelta

    from app.models import utcnow
    from app.services import fleet as fleet_svc

    # GRPH-2607: migrations are not exclusive unless listed. This refusal is the hard-area check.
    monkeypatch.setattr(fleet_svc, "HARD_AREAS", ("backend/alembic/versions",))

    worker = _agent(client, lease_key, "worker")
    holder = _agent(client, lease_key, "holder")
    mine = _next_item(client, lease_key, "mine", ["backend/app/f.py"])
    theirs = _next_item(client, lease_key, "theirs", ["backend/alembic/versions/0400_x.py"])
    assert items_svc.claim_item(db, mine, worker) is not None
    assert items_svc.claim_item(db, theirs, holder) is not None
    fleet_svc.reserve_areas(db, agent_id=holder, item_id=theirs,
                            areas=["backend/alembic/versions/0400_x.py"],
                            expires_at=utcnow() + timedelta(minutes=10), predicted=False)
    db.commit()
    theirs_key = _row(db, theirs).key

    err = _err(_mcp(client, lease_key, "update_item", {
        "id": mine, "agent_id": worker,
        "touchpoints": ["backend/alembic/versions/0401_y.py"]}))
    assert err["code"] == "conflict"
    assert holder in err["message"] and theirs_key in err["message"]
    row = _row(db, mine)
    assert row.claimed_by == worker and row.status == "in_progress"
    assert row.touchpoints == ["backend/app/f.py"]

    # A path nobody holds still goes on, on the same claim.
    _ok(_mcp(client, lease_key, "update_item", {
        "id": mine, "agent_id": worker, "touchpoints": ["backend/app/g.py"]}))
    assert _row(db, mine).claimed_by == worker


# ---- GRPH-3485: the performance type, and a type before `next` -------------------------


@pytest.mark.kind_gate
def test_performance_is_a_kind(db):
    item = items_svc.create_item(db, title="faster", project_id="core", kind="performance")
    assert item.kind == "performance"
    assert items_svc.KINDS == ["feature", "fix", "performance", "chore"]


@pytest.mark.kind_gate
def test_create_directly_in_next_without_kind_is_refused(db):
    with pytest.raises(ValueError, match="feature, fix, performance, chore"):
        items_svc.create_item(db, title="untyped", project_id="core", status="next")


@pytest.mark.kind_gate
def test_create_in_next_with_kind_is_accepted(db):
    item = items_svc.create_item(db, title="typed", project_id="core", status="next",
                                 kind="performance")
    assert item.status == "next"


@pytest.mark.kind_gate
def test_backlog_to_next_without_kind_is_refused_then_accepted_with_kind(db):
    item = items_svc.create_item(db, title="later", project_id="core")
    assert item.kind == ""
    with pytest.raises(ValueError, match="needs a type"):
        items_svc.update_item(db, item.id, status="next")
    moved = items_svc.update_item(db, item.id, status="next", kind="chore")
    assert moved.status == "next" and moved.kind == "chore"


@pytest.mark.kind_gate
def test_task_already_in_progress_returns_to_next_untyped(db):
    item = items_svc.create_item(db, title="old", project_id="core")
    item.status = "in_progress"  # as it stood before this shipped
    db.commit()
    moved = items_svc.update_item(db, item.id, status="next")
    assert moved.status == "next" and moved.kind == ""


@pytest.mark.kind_gate
def test_older_untyped_task_stays_not_recorded(db):
    item = items_svc.create_item(db, title="old", project_id="core")
    items_svc.update_item(db, item.id, title="renamed")
    assert db.get(type(item), item.id).kind == ""


@pytest.mark.kind_gate
def test_backlog_if_untyped_holds_only_an_untyped_task_bound_for_next():
    assert items_svc.backlog_if_untyped("next", "") == "backlog"
    assert items_svc.backlog_if_untyped("next", None) == "backlog"
    assert items_svc.backlog_if_untyped("next", "fix") == "next"
    assert items_svc.backlog_if_untyped("blocked", "") == "blocked"
    assert items_svc.backlog_if_untyped("review", "") == "review"


#: Every module that files a task, and a test file that drives it with the check ON
#: (tests/conftest.py KIND_GATE_FILES). The acceptance is "no internal path that creates
#: or promotes tasks fails because of the new check; a test covers each one": a new filer
#: fails `test_every_module_that_files_or_promotes_a_task_is_tested_with_the_check_on`
#: until it is listed here with a test file that runs as production does.
FILERS = {
    "app/mcp_server.py": "test_item_kind.py",
    "app/routers/items.py": "test_item_kind.py",
    "app/routers/platform.py": "test_phase5.py",
    "app/routers/public.py": "test_phase5.py",
    "app/services/assistant_tools.py": "test_assistant_tools.py",
    "app/services/bench.py": "test_bench_runs.py",
    "app/services/delegation.py": "test_delegation.py",
    "app/services/evals.py": "test_evals.py",
    "app/services/gitops.py": "test_gitops.py",
    "app/services/items.py": "test_shard_refresh_item.py",
    "app/services/outside_review.py": "test_outside_review.py",
    "app/services/prds.py": "test_decompose_prd.py",
    "app/services/project_links.py": "test_project_link_specs.py",
    "app/services/project_sync_proposals.py": "test_project_sync_proposals.py",
    "app/services/requests.py": "test_request_triage_actions.py",
    "app/services/spec_reviews.py": "test_spec_review_details.py",
    "app/services/suggestions.py": "test_prd_links.py",
    "app/services/triage.py": "test_triage_decisions.py",
}


def _filers_and_promoters() -> set[str]:
    """Modules under app/ that call `create_item`, or call `update_item` with a status that
    can be `next`: a `status=` that is not a fixed other status, or `**fields`."""
    import ast
    from pathlib import Path

    root = Path(__file__).resolve().parent.parent
    found = set()
    for path in sorted((root / "app").rglob("*.py")):
        for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
            if not isinstance(node, ast.Call):
                continue
            func = node.func
            name = func.attr if isinstance(func, ast.Attribute) else getattr(func, "id", "")
            if name == "create_item":
                found.add(path.relative_to(root).as_posix())
            elif name == "update_item":
                for kw in node.keywords:
                    fixed = isinstance(kw.value, ast.Constant) and kw.value.value != "next"
                    if kw.arg is None or (kw.arg == "status" and not fixed):
                        found.add(path.relative_to(root).as_posix())
    return found


def test_every_module_that_files_or_promotes_a_task_is_tested_with_the_check_on():
    from pathlib import Path

    from tests import conftest

    assert _filers_and_promoters() == set(FILERS)
    for module, test_file in FILERS.items():
        assert test_file in conftest.KIND_GATE_FILES, (module, test_file)
        assert (Path(__file__).parent / test_file).is_file(), test_file


@pytest.mark.kind_gate
def test_the_check_is_on_under_the_marker_and_off_without_it_only_in_tests():
    assert items_svc._KIND_GATE is True


def test_an_unmarked_test_in_an_unlisted_file_runs_with_the_check_off():
    """The rest of the suite files bare `next` fixtures; this is the switch they rely on.
    `app/` itself never turns it off: the default in the module is True."""
    import ast
    from pathlib import Path

    assert items_svc._KIND_GATE is False
    app = Path(__file__).resolve().parent.parent / "app"
    for path in app.rglob("*.py"):
        for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
            if isinstance(node, (ast.Assign, ast.AnnAssign)):
                targets = node.targets if isinstance(node, ast.Assign) else [node.target]
                for t in targets:
                    name = t.attr if isinstance(t, ast.Attribute) else getattr(t, "id", "")
                    if name == "_KIND_GATE":
                        assert path.name == "items.py" and node.value.value is True, path


@pytest.mark.kind_gate
def test_gitops_plan_files_without_failing_the_next_check(db):
    from app.models import Project
    from app.services import gitops
    project = db.get(Project, "core")
    project.gitops_model = "prs_to_base"
    parent = gitops.file_migration_plan(db, project)
    assert parent is not None and parent.status == "next" and parent.kind == "chore"


@pytest.mark.kind_gate
def test_accepting_an_untyped_request_into_next_lands_in_backlog(db):
    from app.services import requests as req_svc
    req = req_svc.create_request(db, project_id="core", type_="enhancement", title="t", detail="d")
    _, item = req_svc.accept_request(db, req.id, status="next")
    assert item.status == "backlog" and item.kind == ""
