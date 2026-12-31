"""PRD-33 D5 — one Live aggregation. Absence is a named third state."""
from datetime import datetime, timedelta, timezone

import pytest

from app.mcp_server import TOOLS
from app.models import Agent, ApiKey, Item, Line, Prd, Project, User
from app.services import fleet
from app.services import items as items_svc
from app.services import live as live_svc


def _mcp(client, key, tool, args=None):
    r = client.post(
        "/api/mcp",
        json={"jsonrpc": "2.0", "id": 1, "method": "tools/call",
              "params": {"name": tool, "arguments": args or {}}},
        headers={"X-API-Key": key},
    ).json()
    assert "error" not in r, r
    return r["result"]["structuredContent"]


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
    db.add(Project(id="livep", name="Live", tag="LV"))
    db.commit()
    return "livep"


@pytest.fixture()
def owner_key(db, proj):
    owner = User(id="u_live", name="Live Owner", handle="liveo", email="liveo@example.com",
                 initials="LO", password_hash="x")
    db.add(owner)
    db.flush()
    row = ApiKey(id="k_live", user_id=owner.id, project_id=proj, name="live-key",
                 prefix="gb_sk_live", hashed_key="x", scopes=["read", "write"], roles=[])
    db.add(row)
    db.commit()
    return row


def _agent_dict(**over):
    base = {
        "id": "a1", "key": "LV-A1", "label": "w", "active_role": "worker",
        "state": "working", "dismissed": False, "last_seen_at": "2026-09-02T12:00:00",
        "worktree": None, "branch": None, "branch_orphaned": False, "holdings": [],
        "credential": "gb_sk_live",
    }
    base.update(over)
    return base


def test_unattributed_is_on_the_default_board(db, proj, owner_key):
    """Sabotage: omit agents with no user from All. The board must not get quieter."""
    named = fleet.register_agent(db, project_id=proj, api_key=owner_key, label="named")
    orphan = fleet.register_agent(db, project_id=proj, api_key=owner_key, label="orphan")
    row = db.get(Agent, orphan.id)
    row.api_key_id = None
    db.commit()

    got = live_svc.board(db, proj)
    ids = {u["user_id"] for u in got["users"]}
    assert None in ids
    assert got["unattributed_count"] == 1
    labels = {u["label"] for u in got["users"]}
    assert "Unattributed" in labels
    assert named.id in {a["id"] for u in got["users"] for a in u["agents"]}
    assert orphan.id in {a["id"] for u in got["users"] for a in u["agents"]}


def test_unreserved_is_not_idle(db, proj):
    """claim_next default-install hole, moved to a list (D3 sabotage)."""
    holdings = [{"id": "LV-1", "stored_id": "it1", "title": "t", "status": "in_progress",
                 "phase": "building", "phase_basis": "x"}]
    roster = [_agent_dict(holdings=holdings)]
    got = live_svc.board(
        db, proj,
        list_agents=lambda *a, **k: roster,
        held_areas=lambda *a, **k: {"held": [], "off_map": []},
    )
    agent = got["users"][0]["agents"][0]
    assert agent["file_state"] == "unreserved"
    assert agent["file_state"] != "idle"
    assert agent["holdings"][0]["pr"]["state"] == "unrecorded"


def test_declared_kind_does_not_win_file_state():
    """Sabotage: put declared in the D3 priority table. Unreserved must still win."""
    files = [{"area": "web/src", "kind": "declared", "reason": None, "node_paths": []}]
    holdings = [{"id": "LV-1"}]
    assert live_svc._file_state("working", holdings, files) == "unreserved"
    assert live_svc._file_state("working", holdings, files) != "leased"


def test_declared_files_on_unreserved_are_not_leased(db, proj):
    """PR 3: ghost touchpoints stay declared. Mixing them into leased is the lie."""
    db.add(Item(id="it1", project_id=proj, number=1, title="t", status="in_progress",
                touchpoints=["web/src/live.ts", "backend/app/services/live.py"]))
    db.commit()
    holdings = [{"id": "LV-1", "stored_id": "it1", "title": "t", "status": "in_progress",
                 "phase": "building", "phase_basis": "x"}]
    got = live_svc.board(
        db, proj,
        list_agents=lambda *a, **k: [_agent_dict(holdings=holdings)],
        held_areas=lambda *a, **k: {"held": [], "off_map": []},
    )
    agent = got["users"][0]["agents"][0]
    assert agent["file_state"] == "unreserved"
    kinds = {f["kind"] for f in agent["files"]}
    assert kinds == {"declared"}
    assert "leased" not in kinds
    areas = {f["area"] for f in agent["files"]}
    assert areas == {"web/src/live.ts", "backend/app/services/live.py"}


def test_declared_does_not_appear_when_leased(db, proj):
    db.add(Item(id="it1", project_id=proj, number=1, title="t", status="in_progress",
                touchpoints=["web/src/live.ts"]))
    db.commit()
    holdings = [{"id": "LV-1", "stored_id": "it1", "title": "t", "status": "in_progress",
                 "phase": "building", "phase_basis": "x"}]
    got = live_svc.board(
        db, proj,
        list_agents=lambda *a, **k: [_agent_dict(id="a1", holdings=holdings)],
        held_areas=lambda *a, **k: {
            "held": [{"agent_id": "a1", "area": "web/src", "predicted": False,
                      "node_paths": []}],
            "off_map": [],
        },
    )
    agent = got["users"][0]["agents"][0]
    assert agent["file_state"] == "leased"
    assert all(f["kind"] != "declared" for f in agent["files"])


def test_by_role_is_the_full_census(db, proj):
    roster = [
        _agent_dict(id="a1", active_role="worker"),
        _agent_dict(id="a2", active_role="reviewer"),
        _agent_dict(id="a3", active_role="all-in-one"),
    ]
    got = live_svc.board(
        db, proj, user_filter="missing",
        list_agents=lambda *a, **k: roster,
        held_areas=lambda *a, **k: {"held": [], "off_map": []},
    )
    assert got["users"] == []
    assert got["by_role"]["worker"] == 1
    assert got["by_role"]["reviewer"] == 1
    assert got["by_role"]["all-in-one"] == 1
    assert got["by_role"]["planner"] == 0


def test_online_by_role_counts_only_online_agents(db, proj):
    roster = [_agent_dict(id="p-on", active_role="planner")] + [
        _agent_dict(id=f"p-off{i}", active_role="planner", state="offline")
        for i in range(300)]
    got = live_svc.board(
        db, proj,
        list_agents=lambda *a, **k: roster,
        held_areas=lambda *a, **k: {"held": [], "off_map": []},
    )
    assert got["by_role"]["planner"] == 301
    assert got["online_by_role"]["planner"] == 1
    assert sum(got["online_by_role"].values()) == got["online_agents"]
    assert got["online_truncated"] is False


def test_truncation_is_stated(db, proj, owner_key):
    roster = [_agent_dict(id=f"a{i}", key=f"LV-A{i}") for i in range(3)]
    got = live_svc.board(
        db, proj, cap=2,
        list_agents=lambda *a, **k: roster,
        held_areas=lambda *a, **k: {"held": [], "off_map": []},
    )
    assert got["truncated"] is True
    assert got["total_agents"] == 3
    n = sum(len(u["agents"]) for u in got["users"])
    assert n == 2
    assert n < got["total_agents"]
    # census is the full set even when payload is sliced
    assert sum(c["total"] for c in got["user_counts"]) == 3


def test_filter_does_not_shrink_census(db, proj, owner_key):
    fleet.register_agent(db, project_id=proj, api_key=owner_key, label="named")
    orphan = fleet.register_agent(db, project_id=proj, api_key=owner_key, label="orphan")
    db.get(Agent, orphan.id).api_key_id = None
    db.commit()
    got = live_svc.board(db, proj, user_filter="unattributed")
    assert all(u["user_id"] is None for u in got["users"])
    assert got["unattributed_count"] == 1
    assert any(c["user_id"] == "u_live" for c in got["user_counts"])


def test_no_get_live_mcp_tool():
    names = {t["name"] for t in TOOLS}
    assert "get_live" not in names


def test_live_py_does_not_fetch_a_forge():
    src = open("app/services/live.py", encoding="utf-8").read()
    assert "httpx" not in src
    assert "urllib" not in src
    assert "github.com" not in src.lower()


def test_rest_is_jwt_only(client, auth):
    r = client.get("/api/live?project_id=core")
    assert r.status_code in (401, 403)
    # An agent key must not see the board (D5 / A8).
    key = client.post("/api/api-keys", json={"name": "k", "project_id": "core"},
                      headers=auth).json()["plaintext"]
    r = client.get("/api/live?project_id=core", headers={"X-API-Key": key})
    assert r.status_code in (401, 403)


def test_rest_call_returns_the_board(client, auth):
    """THE CALL. Deleting the router would 404 while unit tests on board() still pass."""
    r = client.get("/api/live?project_id=core", headers=auth)
    assert r.status_code == 200, r.text
    body = r.json()
    assert "users" in body
    assert "user_counts" in body
    assert "unattributed_count" in body
    assert "truncated" in body
    assert "heartbeat_interval_seconds" in body
    assert "presence_ttl_seconds" in body
    assert "by_role" in body
    assert "roles" in body


def test_held_areas_failure_is_500(client, auth, monkeypatch):
    """D14 CALL: a partial picture is worse than a slow one."""
    def boom(*a, **k):
        raise RuntimeError("areas down")
    monkeypatch.setattr("app.services.live.fleet_svc.held_areas", boom)
    r = client.get("/api/live?project_id=core", headers=auth)
    assert r.status_code == 500


def test_router_does_not_query_agent():
    src = open("app/routers/live.py", encoding="utf-8").read()
    assert "live_svc.board" in src
    assert "Agent" not in src


def test_project_feed_spans_agents_newest_first(db, proj, owner_key):
    """The stream is project-wide: calls from several agents, each naming its agent."""
    from app.models import AgentCall
    from app.services import agent_calls as calls_svc

    agents = [Agent(id=f"pf{i}", project_id=proj, label=f"ag{i}", number=i + 1,
                    last_seen_at=datetime.now(timezone.utc)) for i in range(3)]
    db.add_all(agents)
    db.commit()
    for a in agents:
        db.add(AgentCall(project_id=proj, agent_id=a.id, api_key_id=owner_key.id, source="mcp",
                         tool="get_item_details", ok=True))
    db.commit()
    out = calls_svc.project_feed(db, proj)
    assert out["state"] == "ok"
    assert {r["agent_id"] for r in out["rows"]} == {a.id for a in agents}
    ids = [r["id"] for r in out["rows"]]
    assert ids == sorted(ids, reverse=True)
    assert all(r["agent_label"] for r in out["rows"])


def _seen(seconds_ago: int) -> str:
    from datetime import timedelta
    return (datetime.now(timezone.utc) - timedelta(seconds=seconds_ago)).isoformat()


def _board_with(db, proj, agents):
    return live_svc.board(db, proj, list_agents=lambda _db, _pid: agents,
                          held_areas=lambda _db, _pid: {},
                          call_summary=lambda *a, **k: {})


def _badge_live(db, proj, agents) -> int:
    """Seed the same agents as roster rows and read the shell badge's `live_agents`."""
    from app.services import projects as proj_svc

    for i, a in enumerate(agents):
        db.add(Agent(id=f"b{i}", project_id=proj, number=i + 1, label="w",
                     state=a["state"],
                     last_seen_at=datetime.fromisoformat(a["last_seen_at"])))
    db.commit()
    return proj_svc.badge_counts(db, proj)["live_agents"]


def test_quarantined_agent_last_seen_61_days_ago_is_not_online(db, proj):
    """Live's count, its strip and the shell badge say 2 with one long-silent quarantined agent."""
    agents = [
        _agent_dict(id="a1", key="LV-A1", state="working", last_seen_at=_seen(5)),
        _agent_dict(id="a2", key="LV-A2", state="idle", last_seen_at=_seen(5)),
        _agent_dict(id="q1", key="LV-Q1", state="quarantined",
                    last_seen_at=_seen(61 * 86400)),
    ]
    got = _board_with(db, proj, agents)
    flat = [a for u in got["users"] for a in u["agents"]]
    strip = [a["id"] for a in flat if a["state"] != "offline"]
    assert got["online_agents"] == 2
    assert sorted(strip) == ["a1", "a2"]
    assert sum(u["online"] for u in got["users"]) == 2
    q = next(a for a in flat if a["id"] == "q1")
    assert q["state"] == "offline" and q["quarantined"] is True
    assert _badge_live(db, proj, agents) == got["online_agents"]


def test_quarantined_agent_is_never_online_even_inside_the_presence_ttl(db, proj):
    """Rule: quarantine excludes an agent from online, as the badge's SQL does, whatever the clock."""
    agents = [
        _agent_dict(id="a1", state="working", last_seen_at=_seen(5)),
        _agent_dict(id="q1", key="LV-Q1", state="quarantined", last_seen_at=_seen(5)),
    ]
    got = _board_with(db, proj, agents)
    assert got["online_agents"] == 1
    flat = {a["id"]: a for u in got["users"] for a in u["agents"]}
    assert flat["q1"]["state"] == "offline" and flat["q1"]["quarantined"] is True
    assert _badge_live(db, proj, agents) == got["online_agents"]


# ---- GRPH-2932: the multi-project read (Live rooms) --------------------------------

def _rooms_fixture(db, *, member_of=("lrB", "lrC")):
    """core (seeded, readable by the login) plus lrB, lrC, lrD. The login reads `member_of`."""
    from sqlalchemy import select

    from app.models import Membership

    alex = db.scalars(select(User).where(User.email == "alex@ascme-labs.com")).one()
    for pid, name in (("lrB", "Bravo"), ("lrC", "Charlie"), ("lrD", "Delta")):
        db.add(Project(id=pid, name=name, tag=pid.upper()))
    db.flush()
    for pid in member_of:
        db.add(Membership(user_id=alex.id, project_id=pid, role="member", access="read"))
    db.commit()
    return alex


def _link(db, a, b, removed=False):
    from app.models import ProjectLink
    db.add(ProjectLink(id=f"pjl_{a}_{b}", from_project_id=a, to_project_id=b,
                       removed_at=datetime.now(timezone.utc) if removed else None))
    db.commit()


def _room_ids(client, auth, pid="core"):
    r = client.get(f"/api/live/rooms?project_id={pid}", headers=auth)
    assert r.status_code == 200, r.text
    return r.json()


def test_rooms_follow_an_inbound_link(client, auth, db):
    """Only B links to A: the read for A still returns B."""
    _rooms_fixture(db)
    _link(db, "lrB", "core")
    body = _room_ids(client, auth)
    assert [(r["project_id"], r["direction"]) for r in body["rooms"]] == [
        ("core", "self"), ("lrB", "in")]


def test_rooms_follow_an_outbound_link(client, auth, db):
    """Only A links to B: the read for A returns B, with the full board in the room."""
    _rooms_fixture(db)
    _link(db, "core", "lrB")
    body = _room_ids(client, auth)
    assert [(r["project_id"], r["direction"]) for r in body["rooms"]] == [
        ("core", "self"), ("lrB", "out")]
    room = body["rooms"][1]
    assert room["name"] == "Bravo"
    assert "users" in room["board"] and "stages" in room["board"]
    assert body["served_at"]


def test_rooms_both_directions_is_one_room(client, auth, db):
    _rooms_fixture(db)
    _link(db, "core", "lrB")
    _link(db, "lrB", "core")
    body = _room_ids(client, auth)
    assert [(r["project_id"], r["direction"]) for r in body["rooms"]] == [
        ("core", "self"), ("lrB", "both")]


def test_rooms_do_not_follow_a_link_of_a_link(client, auth, db):
    """A→B and B→C: C is left out entirely — no room, no placeholder."""
    _rooms_fixture(db)
    _link(db, "core", "lrB")
    _link(db, "lrB", "lrC")
    body = _room_ids(client, auth)
    assert [r["project_id"] for r in body["rooms"]] == ["core", "lrB"]
    assert "lrC" not in str(body)


def test_rooms_do_not_follow_a_link_of_a_link_in_any_direction(client, auth, db):
    """B←A with C→B and B→C, and D→C: whichever way the second hop points, the read for A
    never reaches C (readable by the caller) or D, and the read for B does reach C."""
    from app.services import live as live_svc

    _rooms_fixture(db, member_of=("lrB", "lrC", "lrD"))
    _link(db, "lrB", "core")
    _link(db, "lrC", "lrB")
    _link(db, "lrB", "lrC")
    _link(db, "lrD", "lrC")
    body = _room_ids(client, auth)
    assert [r["project_id"] for r in body["rooms"]] == ["core", "lrB"]
    assert "lrC" not in str(body) and "lrD" not in str(body)
    assert live_svc.linked_set(db, "core") == {"core": "self", "lrB": "in"}
    assert live_svc.linked_set(db, "lrB") == {"lrB": "self", "core": "out", "lrC": "both"}


def test_rooms_drop_a_linked_project_the_caller_cannot_read(client, auth, db):
    """Linked both ways, but the caller is no member of D: D has no room and is not named."""
    _rooms_fixture(db)
    _link(db, "core", "lrB")
    _link(db, "core", "lrD")
    _link(db, "lrD", "core")
    body = _room_ids(client, auth)
    assert [r["project_id"] for r in body["rooms"]] == ["core", "lrB"]
    assert "lrD" not in str(body) and "Delta" not in str(body)


def test_rooms_ignore_a_removed_link(client, auth, db):
    _rooms_fixture(db)
    _link(db, "core", "lrB", removed=True)
    body = _room_ids(client, auth)
    assert [r["project_id"] for r in body["rooms"]] == ["core"]


def test_rooms_refuse_an_unreadable_home(client, auth, db):
    _rooms_fixture(db)
    r = client.get("/api/live/rooms?project_id=lrD", headers=auth)
    assert r.status_code == 404


def test_rooms_are_jwt_only(client, auth):
    assert client.get("/api/live/rooms?project_id=core").status_code in (401, 403)
    key = client.post("/api/api-keys", json={"name": "k", "project_id": "core"},
                      headers=auth).json()["plaintext"]
    r = client.get("/api/live/rooms?project_id=core", headers={"X-API-Key": key})
    assert r.status_code in (401, 403)


def test_holding_carries_tracker_order_and_prd(db, proj):
    """GRPH-2937: a room's queues sort by sort_order then number and group by PRD; a held
    ticket carries both, and a ticket the board cannot find carries null, not a guess."""
    db.add(Item(id="it_ord", project_id=proj, number=7, title="t", status="in_progress",
                kind="fix", sort_order=3))
    db.commit()
    holdings = [
        {"id": "LV-7", "stored_id": "it_ord", "title": "t", "status": "in_progress",
         "phase": "building", "phase_basis": "x"},
        {"id": "LV-99", "stored_id": "missing", "title": "gone", "status": "in_progress",
         "phase": "building", "phase_basis": "x"},
    ]
    got = live_svc.board(
        db, proj,
        list_agents=lambda *a, **k: [_agent_dict(holdings=holdings)],
        held_areas=lambda *a, **k: {"held": [], "off_map": []},
    )
    found, gone = got["users"][0]["agents"][0]["holdings"]
    assert (found["sort_order"], found["number"], found["kind"]) == (3, 7, "fix")
    assert found["prd"] is None and found["line"] is None
    assert found["question_state"] is None
    assert gone["sort_order"] is None and gone["number"] is None
    assert gone["question_state"] is None


def _holdings_of(items):
    return [{"id": f"LV-{it.number}", "stored_id": it.id, "title": it.title,
             "status": it.status, "phase": "building", "phase_basis": "x"} for it in items]


def _held(db, proj, items):
    """The board with one agent holding `items`, on an injected roster."""
    return _board_holding(db, proj, _holdings_of(items))


def _board_holding(db, proj, holdings):
    return live_svc.board(
        db, proj,
        list_agents=lambda *a, **k: [_agent_dict(holdings=holdings)],
        held_areas=lambda *a, **k: {"held": [], "off_map": []},
    )


def test_holding_renders_prd_and_line_keys_from_the_current_tag(db, proj):
    """GRPH-2937: `prd` and `line` are rendered keys, not stored ids; a reference with no row
    degrades to the stored id."""
    db.add(Prd(id="prd_x", project_id=proj, number=4, title="P"))
    db.add(Line(id="line_x", project_id=proj, number=1))
    items = [
        Item(id="it_p", project_id=proj, number=1, title="a", status="in_progress", prd_id="prd_x"),
        Item(id="it_l", project_id=proj, number=2, title="b", status="in_progress", line_id="line_x"),
        Item(id="it_d", project_id=proj, number=3, title="c", status="in_progress", prd_id="gone"),
    ]
    db.add_all(items)
    db.commit()
    with_prd, with_line, dangling = _held(db, proj, items)["users"][0]["agents"][0]["holdings"]
    assert (with_prd["prd"], with_prd["line"]) == ("LV-P4", None)
    assert (with_line["prd"], with_line["line"]) == (None, "LV-L1")
    assert dangling["prd"] == "gone"


def test_holding_question_state_tells_needs_a_person_from_handled_from_plain_blocked(db, proj):
    """GRPH-2937 rework: `blocked` is true for any recorded blocker, so it cannot say a person
    is needed. `question_state` can: response_needed, checking, or None for a plain block."""
    asked = Item(id="it_ask", project_id=proj, number=1, title="ask", status="blocked",
                 tags=["wait:decision"], decision={"question": "q", "needs_person_at": "2026-12-25"})
    checking = Item(id="it_chk", project_id=proj, number=2, title="chk", status="blocked",
                    tags=["wait:decision"], decision={"question": "q"})
    plain = Item(id="it_dep", project_id=proj, number=3, title="dep", status="in_progress",
                 blocker="waiting on LV-9")
    db.add_all([asked, checking, plain])
    db.commit()
    rows = _held(db, proj, [asked, checking, plain])["users"][0]["agents"][0]["holdings"]
    assert [r["question_state"] for r in rows] == ["response_needed", "checking", None]
    assert [r["blocked"] for r in rows] == [True, True, True]


def _statements(db, fn):
    from sqlalchemy import event

    seen = []
    engine = db.get_bind()
    hook = lambda conn, cur, stmt, *a: seen.append(stmt)  # noqa: E731
    event.listen(engine, "before_cursor_execute", hook)
    try:
        fn()
    finally:
        event.remove(engine, "before_cursor_execute", hook)
    return len(seen)


def test_board_statements_do_not_grow_with_held_prds(db, proj):
    """GRPH-2937 rework: the board is read per room on every poll, so a held ticket's PRD key
    must not cost a statement of its own. Asserted as "does not grow" — the absolute count
    differs by engine — between 2 held PRDs and 12."""
    def seed(n, offset):
        items = []
        for i in range(offset, offset + n):
            db.add(Prd(id=f"prd_{i}", project_id=proj, number=i, title="P"))
            items.append(Item(id=f"it_{i}", project_id=proj, number=i, title="t",
                              status="blocked" if i % 2 else "in_progress", prd_id=f"prd_{i}"))
        db.add_all(items)
        db.commit()
        return items

    few, many = _holdings_of(seed(2, 100)), _holdings_of(seed(12, 200))

    def count(holdings):
        db.expunge_all()  # nothing in the identity map: every row the board needs is a read
        return _statements(db, lambda: _board_holding(db, proj, holdings))

    count(few)  # warm whatever the first read of a session costs once
    assert count(many) == count(few)


def _builder_agent(db, proj, agent_id, number, **caps):
    db.add(Agent(id=agent_id, project_id=proj, number=number, label=f"builder-{number}",
                 capabilities=caps, state="offline"))


def test_holding_at_review_carries_its_recorded_builder_even_offline(db, proj):
    """GRPH-3119: a fleet builder hands off and exits, so at Review only its reviewer holds
    the ticket. The holding still carries the builder's declared face, from `built_by`."""
    _builder_agent(db, proj, "ag_b", 4, vendor="anthropic", model="opus", tier="frontier")
    db.add(Item(id="it_rv", project_id=proj, number=1, title="t", status="review",
                built_by="ag_b"))
    db.commit()
    holdings = [{"id": "LV-1", "stored_id": "it_rv", "title": "t", "status": "review",
                 "hold": "review", "phase": "reviewing", "phase_basis": "x"}]
    (h,) = _board_holding(db, proj, holdings)["users"][0]["agents"][0]["holdings"]
    assert h["builder"] == {"id": "ag_b", "key": "LV-A4", "label": "builder-4",
                            "vendor": "anthropic", "model": "opus"}


def test_holding_builder_is_null_without_built_by_and_undeclared_without_caps(db, proj):
    """No `built_by` is no builder (the room draws undeclared); a builder that declared
    nothing is `undeclared`, never dropped."""
    _builder_agent(db, proj, "ag_n", 5)
    items = [
        Item(id="it_nb", project_id=proj, number=1, title="a", status="review"),
        Item(id="it_nc", project_id=proj, number=2, title="b", status="review", built_by="ag_n"),
        Item(id="it_gone", project_id=proj, number=3, title="c", status="review",
             built_by="ag_reaped"),
    ]
    db.add_all(items)
    db.commit()
    none, bare, gone = _held(db, proj, items)["users"][0]["agents"][0]["holdings"]
    assert none["builder"] is None
    assert (bare["builder"]["vendor"], bare["builder"]["model"]) == ("undeclared", "undeclared")
    assert gone["builder"] is None


def test_board_statements_do_not_grow_with_held_builders(db, proj):
    """GRPH-3119: one statement for every recorded builder, between 2 held items and 12."""
    def seed(n, offset):
        items = []
        for i in range(offset, offset + n):
            _builder_agent(db, proj, f"ag_{i}", i, vendor="openai", model="m")
            items.append(Item(id=f"it_{i}", project_id=proj, number=i, title="t",
                              status="review", built_by=f"ag_{i}"))
        db.add_all(items)
        db.commit()
        return items

    few, many = _holdings_of(seed(2, 100)), _holdings_of(seed(12, 200))

    def count(holdings):
        db.expunge_all()
        return _statements(db, lambda: _board_holding(db, proj, holdings))

    count(few)
    assert count(many) == count(few)


def _done(db, pid, number, at):
    item = Item(id=f"dt_{pid}_{number}", project_id=pid, number=number, title="t", status="done")
    item.done_at = at  # after the status write, which stamps the wall clock
    db.add(item)
    db.commit()
    return item


def test_done_today_counts_from_the_utc_day_boundary(db, proj):
    """GRPH-3121: one item just before the boundary, one just after: one counted."""
    midnight = datetime(2026, 12, 26, tzinfo=timezone.utc)
    now = midnight + timedelta(hours=9)
    assert live_svc.done_today(db, proj, now=now) == {
        "count": 0, "since": "2026-12-26T00:00:00+00:00", "timezone": "UTC"}
    _done(db, proj, 1, midnight - timedelta(seconds=1))
    assert live_svc.done_today(db, proj, now=now)["count"] == 0
    after = _done(db, proj, 2, midnight + timedelta(seconds=1))
    assert live_svc.done_today(db, proj, now=now)["count"] == 1
    # The day is UTC's whatever offset the clock is given in: 20:00 on the 25th at -05:00
    # is 01:00 UTC on the 26th.
    west = datetime(2026, 12, 25, 20, tzinfo=timezone(timedelta(hours=-5)))
    assert live_svc.done_today(db, proj, now=west)["count"] == 1
    after.status = "next"  # reopened: no longer done
    db.commit()
    assert live_svc.done_today(db, proj, now=now)["count"] == 0


def test_rooms_carry_each_projects_own_done_today(client, auth, db):
    """GRPH-3121: the count reaches both Live reads, and is the room's own project's."""
    _rooms_fixture(db)
    _link(db, "core", "lrB")
    _link(db, "core", "lrC")
    # A day ahead, so a run that crosses midnight still counts them.
    ahead = datetime.now(timezone.utc) + timedelta(days=1)
    _done(db, "lrB", 1, ahead)
    _done(db, "lrB", 2, ahead)
    _done(db, "lrB", 3, ahead - timedelta(days=3))
    got = {r["project_id"]: r["board"]["done_today"] for r in _room_ids(client, auth)["rooms"]}
    assert (got["lrB"]["count"], got["lrC"]["count"]) == (2, 0)
    assert {d["timezone"] for d in got.values()} == {"UTC"}
    one = client.get("/api/live?project_id=lrB", headers=auth).json()
    assert one["done_today"]["count"] == 2


def test_unheld_tickets_are_listed_capped_and_counted(db, proj):
    """GRPH-3404: waiting and blocked tickets get rows; backlog is counted, never listed."""
    rows = [("next", None), ("next", None), ("in_progress", None), ("review", None),
            ("blocked", "needs a person"), ("backlog", None), ("backlog", None),
            ("done", None)]
    for n, (status, blocker) in enumerate(rows, start=1):
        db.add(Item(id=f"uh{n}", project_id=proj, number=n, title=f"t{n}", status=status,
                    blocker=blocker or "", sort_order=10 - n))
    db.add(Item(id="uh_held", project_id=proj, number=99, title="held", status="in_progress",
                claimed_by="agent-x"))
    db.commit()
    tag = db.get(Project, proj).tag
    held = {f"{tag}-99"} if tag else {"99"}
    out = live_svc.unheld_tickets(db, proj, held, cap=1)
    listed = {t["status"] for t in out["tickets"]}
    assert "backlog" not in listed and "done" not in listed
    plan = out["totals"]["plan"]
    assert plan["total"] == 5 and plan["backlog"] == 2  # two next, one blocked, two backlog
    # capped at one per stage: the plan stage lists one of its three listable tickets
    assert sum(1 for t in out["tickets"] if t["stage"] == "plan") == 1
    assert out["totals"]["build"]["total"] >= 1
    assert all("sort_order" in t and "question_state" in t for t in out["tickets"])
    assert not any(t["title"] == "held" for t in out["tickets"])


def test_a_done_ticket_reaches_merge_and_learn_only_as_a_held_ticket(client, db, proj, owner_key):
    """GRPH-3539: the Live fixture draws Merge and Learn tickets as held because this is the
    only way the rooms read sends them. `update_item` leaves the claim on a `done` item, so
    the holder's row keeps it; `unheld_tickets` never lists `done`."""
    agent = fleet.register_agent(db, project_id=proj, api_key=owner_key, label="builder")
    db.add(Prd(id="prd_closed", project_id=proj, number=1, title="P", status="approved",
               close_record={"verdict": "shipped"}))
    db.add_all([
        Item(id="it_merge", project_id=proj, number=1, title="merge", status="in_progress",
             claimed_by=agent.id, pr={"url": "https://github.com/o/r/pull/1"}),
        Item(id="it_learn", project_id=proj, number=2, title="learn", status="in_progress",
             claimed_by=agent.id, prd_id="prd_closed"),
        Item(id="it_free", project_id=proj, number=3, title="free", status="done",
             pr={"url": "https://github.com/o/r/pull/2"}),
    ])
    db.commit()
    for item_id in ("it_merge", "it_learn"):
        # As CI closes one: a gate receipt, then the status. Neither releases the claim.
        items_svc.update_item(db, item_id, status="done", evidence=[{
            "kind": "attestation", "adapter": "ci", "commit": "a" * 40,
            "predicates": [{"name": "suite_green", "passed": True, "detail": "ok"}]}])

    room = live_svc.rooms(db, proj, readable=frozenset())["rooms"][0]
    held = {h["id"]: (h["status"], h["stage"]) for u in room["board"]["users"]
            for a in u["agents"] for h in a["holdings"]}
    assert held == {"LV-1": ("done", "merge"), "LV-2": ("done", "learn")}
    assert room["unheld"]["tickets"] == []


# ---- GRPH-3514: the lanes' PRD titles and counts ------------------------------------

def _prd(db, project_id, stored, number, title):
    db.add(Prd(id=stored, project_id=project_id, number=number, title=title))
    db.commit()


def _ticket(db, project_id, **fields):
    from app.services import items as items_svc

    status = fields.pop("status", "next")
    it = items_svc.create_item(db, title="t", project_id=project_id)
    for k, v in {"status": status, **fields}.items():
        setattr(it, k, v)
    db.commit()
    return it


def test_rooms_name_each_prd_once_with_the_trackers_counts(client, auth, db):
    from app.models import Line
    from app.services import roadmap as roadmap_svc

    _rooms_fixture(db)
    _prd(db, "core", "prd_a", 901, "Alpha")
    _prd(db, "core", "prd_done", 902, "Finished")
    db.add(Line(id="ln_core", project_id="core", number=1))
    db.commit()
    for status in ("next", "review", "done", "done"):
        _ticket(db, "core", prd_id="prd_a", status=status)
    _ticket(db, "core", prd_id="prd_done", status="done")  # nothing open: no lane
    _ticket(db, "core", line_id="ln_core", status="backlog")
    _ticket(db, "core", line_id="ln_core", status="done")

    room = _room_ids(client, auth)["rooms"][0]
    [lane] = room["prds"]
    assert (lane["title"], lane["done"], lane["total"]) == ("Alpha", 2, 4)
    assert lane["key"].endswith("-P901") and lane["last_activity_at"]
    [card] = [c for l in roadmap_svc.list_lanes(db, "core")["lanes"]
              for c in l["prds"] if c["id"] == "prd_a"]
    assert (lane["done"], lane["total"]) == (card["done"], card["total"])
    assert (room["maintenance"]["done"], room["maintenance"]["total"]) == (1, 2)


def test_rooms_do_not_name_a_prd_the_caller_cannot_read(client, auth, db):
    _rooms_fixture(db)
    _prd(db, "lrD", "prd_hidden", 1, "Secret")
    _ticket(db, "core", prd_id="prd_hidden")
    body = _room_ids(client, auth)
    assert body["rooms"][0]["prds"] == []
    assert "Secret" not in str(body)


def test_room_progress_statement_count_does_not_grow(client, db):
    from sqlalchemy import event

    from app.services import live as live_svc

    _rooms_fixture(db)

    def count():
        seen = []
        hook = lambda *a: seen.append(1)  # noqa: E731
        event.listen(db.get_bind(), "before_cursor_execute", hook)
        try:
            out = live_svc.room_progress(db, "core", readable={"core"})
        finally:
            event.remove(db.get_bind(), "before_cursor_execute", hook)
        return len(seen), len(out["prds"])

    _prd(db, "core", "prd_0", 910, "P0")
    _ticket(db, "core", prd_id="prd_0")
    small, _ = count()
    for i in range(1, 6):
        _prd(db, "core", f"prd_{i}", 910 + i, f"P{i}")
        _ticket(db, "core", prd_id=f"prd_{i}")
        _ticket(db, "core", prd_id=f"prd_{i}")
    big, lanes = count()
    assert lanes == 6 and big == small
