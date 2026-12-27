"""GRPH-P144 "Live data read": one backend function derives a ticket's stage.

Runs against whichever engine the suite is on (SQLite locally, Postgres in CI), so the
batch loader's queries are proven on both.
"""
from datetime import datetime, timedelta, timezone

import pytest

from app.models import Agent, ApiKey, Delegation, Item, MemoryShard, Prd, Project, User
from app.services import fleet
from app.services import live as live_svc
from app.services import live_stage as stage_svc

PR = "https://github.com/o/r/pull/7"


@pytest.fixture()
def db(_clean_database):
    from app.db import SessionLocal
    s = SessionLocal()
    try:
        yield s
    finally:
        s.close()


@pytest.fixture()
def proj(db):
    db.add(Project(id="stp", name="Stage", tag="ST"))
    db.add(Prd(id="ST-P1", project_id="stp", number=1, title="approved", status="approved"))
    db.add(Prd(id="ST-P2", project_id="stp", number=2, title="draft", status="draft"))
    db.add(Prd(id="ST-P3", project_id="stp", number=3, title="closed", status="approved",
               close_record={"closed_at": "2026-12-01"}))
    db.commit()
    return "stp"


_n = iter(range(1, 10_000))


def _item(db, proj, *, status="backlog", prd="ST-P1", **over) -> Item:
    n = next(_n)
    it = Item(id=f"st{n}", project_id=proj, number=n, title=f"t{n}", status=status,
              prd_id=prd, **over)
    db.add(it)
    db.commit()
    return it


def _merged_receipt():
    return {"kind": "url", "url": PR, "commit": "abc1234",
            "detail": f"{fleet.MERGE_RECEIPT_PREFIX} at abc1234"}


def _verified_attestation():
    return {"kind": "attestation", "adapter": "owner.close",
            "predicates": [{"name": "walk_verified", "passed": True, "detail": "staging"}]}


def test_one_item_per_stage_rule(db, proj):
    """Sabotage: drop any rule from `derive_stage` and its row here goes wrong."""
    cases = {
        "spec": _item(db, proj, status="in_progress", prd="ST-P2"),
        "plan_backlog": _item(db, proj, status="backlog"),
        "plan_next": _item(db, proj, status="next"),
        "build": _item(db, proj, status="in_progress"),
        "review": _item(db, proj, status="review"),
        "merge": _item(db, proj, status="done", pr={"url": PR}),
        "learn_closed": _item(db, proj, status="done", prd="ST-P3"),
        "learn_lesson": _item(db, proj, status="done", pr={"url": PR}),
        "merged_not_merge": _item(db, proj, status="done", pr={"url": PR},
                                  evidence=[_merged_receipt()]),
        "verified_not_merge": _item(db, proj, status="done", pr={"url": PR},
                                    evidence=[_verified_attestation()]),
        "done_no_pr": _item(db, proj, status="done"),
        "no_prd": _item(db, proj, status="review", prd=None),
    }
    db.add(MemoryShard(id="les1", project_id=proj, item_id=cases["learn_lesson"].id,
                       text="a lesson", scope="item", status="published"))
    db.commit()
    got = stage_svc.for_items(db, list(cases.values()))
    stage = {k: got[it.id]["stage"] for k, it in cases.items()}
    assert stage == {
        "spec": "spec", "plan_backlog": "plan", "plan_next": "plan", "build": "build",
        "review": "review", "merge": "merge", "learn_closed": "learn",
        "learn_lesson": "learn", "merged_not_merge": None, "verified_not_merge": None,
        "done_no_pr": None, "no_prd": "review",
    }
    assert "release" not in stage.values()
    assert all(v["blocked"] is False for v in got.values())


def test_candidate_lesson_does_not_move_to_learn(db, proj):
    it = _item(db, proj, status="done", pr={"url": PR})
    db.add(MemoryShard(id="les2", project_id=proj, item_id=it.id, text="x", scope="item",
                       status="candidate"))
    db.commit()
    assert stage_svc.for_items(db, [it])[it.id]["stage"] == "merge"


def test_blocked_item_in_review_keeps_review(db, proj):
    it = _item(db, proj, status="review", blocker="waiting on GRPH-1")
    got = stage_svc.for_items(db, [it])[it.id]
    assert got["stage"] == "review"
    assert got["blocked"] is True


def test_blocked_status_keeps_the_stage_its_leases_name(db, proj):
    in_review = _item(db, proj, status="blocked", review_claimed_by="ag1")
    in_build = _item(db, proj, status="blocked", claimed_by="ag2")
    planned = _item(db, proj, status="blocked")
    got = stage_svc.for_items(db, [in_review, in_build, planned])
    assert got[in_review.id] == {**got[in_review.id], "stage": "review", "blocked": True}
    assert got[in_build.id]["stage"] == "build"
    assert got[planned.id]["stage"] == "plan"
    assert all(v["blocked"] for v in got.values())


@pytest.fixture()
def delegator(db, proj):
    db.add(Agent(id="dlg", project_id=proj, number=1, label="planner"))
    db.commit()
    return "dlg"


def _delegate(db, proj, item, by, tier, outcome=None, offset=0):
    n = next(_n)
    db.add(Delegation(id=f"d{n}", project_id=proj, item_id=item.id, delegated_by=by,
                      lane="backend", requested_tier=tier, outcome=outcome,
                      created_at=datetime(2026, 12, 1, tzinfo=timezone.utc)
                      + timedelta(minutes=offset)))
    db.commit()


def test_bounced_twice_counts_two(db, proj, delegator):
    it = _item(db, proj, status="in_progress")
    _delegate(db, proj, it, delegator, "cheap", "bounced", 0)
    _delegate(db, proj, it, delegator, "cheap", "bounced", 1)
    _delegate(db, proj, it, delegator, "cheap", None, 2)
    got = stage_svc.for_items(db, [it])[it.id]
    assert got["bounces"] == 2
    assert got["escalated"] is False


def test_escalated_when_the_last_delegation_stepped_up(db, proj, delegator):
    up = _item(db, proj, status="in_progress")
    _delegate(db, proj, up, delegator, "cheap", "bounced", 0)
    _delegate(db, proj, up, delegator, "frontier", None, 1)
    one = _item(db, proj, status="in_progress")
    _delegate(db, proj, one, delegator, "frontier", None, 0)
    down = _item(db, proj, status="in_progress")
    _delegate(db, proj, down, delegator, "s", "bounced", 0)
    _delegate(db, proj, down, delegator, "frontier", None, 1)
    got = stage_svc.for_items(db, [up, one, down])
    assert got[up.id]["escalated"] is True
    assert got[one.id]["escalated"] is False
    assert got[down.id]["escalated"] is False
    assert got[one.id]["bounces"] == 0


def test_agent_identity_says_undeclared():
    assert stage_svc.agent_identity(Agent(capabilities={})) == {
        "vendor": "undeclared", "model": "undeclared"}
    assert stage_svc.agent_identity(Agent(capabilities={"vendor": "", "model": "opus"})) == {
        "vendor": "undeclared", "model": "opus"}
    assert stage_svc.agent_identity(None)["vendor"] == "undeclared"
    assert stage_svc.agent_identity(
        Agent(capabilities={"vendor": "anthropic", "model": "opus"}))["vendor"] == "anthropic"


@pytest.fixture()
def owner_key(db, proj):
    owner = User(id="u_st", name="Stage Owner", handle="sto", email="sto@example.com",
                 initials="SO", password_hash="x")
    db.add(owner)
    db.flush()
    row = ApiKey(id="k_st", user_id=owner.id, project_id=proj, name="st-key",
                 prefix="gb_sk_st", hashed_key="x", scopes=["read", "write"], roles=[])
    db.add(row)
    db.commit()
    return row


def test_board_carries_identity_stage_and_stage_counts(db, proj, owner_key):
    declared = fleet.register_agent(db, project_id=proj, api_key=owner_key, label="d",
                                    capabilities={"vendor": "anthropic", "model": "opus"})
    bare = fleet.register_agent(db, project_id=proj, api_key=owner_key, label="b")
    it = _item(db, proj, status="review", blocker="held")
    it.claimed_by = declared.id
    db.commit()

    got = live_svc.board(db, proj)
    agents = {a["id"]: a for u in got["users"] for a in u["agents"]}
    assert (agents[declared.id]["vendor"], agents[declared.id]["model"]) == ("anthropic", "opus")
    assert agents[bare.id]["vendor"] == "undeclared"
    held = [h for h in agents[declared.id]["holdings"] if h["id"] == it.key]
    assert held and held[0]["stage"] == "review" and held[0]["blocked"] is True
    assert held[0]["bounces"] == 0 and held[0]["escalated"] is False
    stages = {s["stage"]: s["agents"] for s in got["stages"]}
    assert list(stages) == list(stage_svc.STAGES)
    assert stages["review"] == 1
    assert stages["release"] == 0


def test_stages_endpoint(client, auth):
    """THE CALL. Deleting the route 404s while the unit tests above still pass."""
    r = client.get("/api/live/stages?project_id=core", headers=auth)
    assert r.status_code == 200, r.text
    assert [s["stage"] for s in r.json()["stages"]] == list(stage_svc.STAGES)
    assert client.get("/api/live/stages?project_id=core").status_code in (401, 403)


def test_online_agents_is_who_is_on_not_the_sum_of_stages(db, proj, owner_key):
    """GRPH-2936: one agent holding a ticket in build and one in review counts at both stages,
    so the strip sums to 2 while one agent is on. An online agent holding nothing counts at no
    stage but is on. The Dashboard reads `online_agents`, never the strip's sum."""
    busy = fleet.register_agent(db, project_id=proj, api_key=owner_key, label="busy")
    building = _item(db, proj, status="in_progress")
    reviewing = _item(db, proj, status="review")
    building.claimed_by = busy.id
    reviewing.claimed_by = busy.id
    db.commit()

    got = stage_svc.project_stage_counts(db, proj)
    stages = {s["stage"]: s["agents"] for s in got["stages"]}
    assert stages["build"] == 1 and stages["review"] == 1
    assert got["online_agents"] == 1

    fleet.register_agent(db, project_id=proj, api_key=owner_key, label="idle")
    got = stage_svc.project_stage_counts(db, proj)
    assert sum(s["agents"] for s in got["stages"]) == 2
    assert got["online_agents"] == 2


def _taken(read: dict) -> datetime:
    at = datetime.fromisoformat(read["served_at"])
    assert at.tzinfo is not None
    return at


def test_stages_endpoint_carries_the_time_it_was_taken(client, auth):
    """GRPH-2933: every Live read carries the time it was taken — the strip as well."""
    before = datetime.now(timezone.utc)
    body = client.get("/api/live/stages?project_id=core", headers=auth).json()
    after = datetime.now(timezone.utc)
    assert before <= _taken(body) <= after


def test_each_read_is_the_state_as_of_that_read(db, proj, owner_key):
    """GRPH-2933: a ticket that moved twice between polls shows once, at the stage it is at
    now — no intermediate stage is replayed — and each read says when it was taken."""
    agent = fleet.register_agent(db, project_id=proj, api_key=owner_key, label="m",
                                 capabilities={"vendor": "anthropic", "model": "opus"})
    it = _item(db, proj, status="in_progress")
    it.claimed_by = agent.id
    db.commit()

    def held(read):
        return [(h["id"], h["stage"], h["blocked"]) for u in read["users"]
                for a in u["agents"] if a["id"] == agent.id for h in a["holdings"]]

    first = live_svc.board(db, proj)
    assert held(first) == [(it.key, "build", False)]
    it.status = "review"            # moved once: Review ...
    db.commit()
    it.status = "blocked"           # ... and again: blocked, held for build
    db.commit()
    second = live_svc.board(db, proj)
    assert held(second) == [(it.key, "build", True)]
    assert _taken(second) >= _taken(first)
    strip = stage_svc.project_stage_counts(db, proj)
    assert _taken(strip) >= _taken(second)
    assert sum(s["agents"] for s in strip["stages"]) == 1
