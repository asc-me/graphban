"""The drain record (GRPH-2394, PRD GRPH-P122 "Drain record").

A drain is a ledger record: `add_to_drain` puts a PRD or line in it, `remove_from_drain` takes
one out, and `fleet_status` carries the record on the call a supervisor already makes each
cycle. What these tests pin:

- `add_to_drain` refuses an unapproved PRD, a PRD with coverage gaps or no sections, a PRD
  already in another drain, and a scope from another repo — and the refusal NAMES the reason;
- only a planner may add or remove a scope;
- every seat of a multi-scope drain is minted and recorded under the one supervisor key, with
  no 403 or 404 on record.
"""
from __future__ import annotations

import pytest
from sqlalchemy import event
from sqlalchemy.exc import IntegrityError

from app.models import Line, Prd, Project
from app.models.drain import Drain, DrainScope
from app.services import drains as drains_svc
from app.services import fleet as fleet_svc
from app.services import keys as keys_svc

BASE = "a" * 40
BODY = "## Problem\n\nWhy.\n\n## Build the thing\n\nDo the work in svc/{slug}.py.\n"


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
def db(_clean_database):
    from app.db import SessionLocal

    s = SessionLocal()
    try:
        yield s
    finally:
        s.close()


@pytest.fixture()
def proj(client, auth):
    return client.post("/api/projects", json={"name": "Drains"}, headers=auth).json()["id"]


@pytest.fixture()
def key(client, auth, proj):
    """The project-scoped key `gban setup` mints: the ONE supervisor key of the acceptance."""
    minted = client.post(
        "/api/api-keys",
        json={"name": "drain supervisor", "project_id": proj, "expires_in_days": None,
              "tool_tiers": ["fleet", "prd"], "origin": "gban_setup"},
        headers=auth)
    assert minted.status_code == 201, minted.text
    return minted.json()["plaintext"]


@pytest.fixture()
def planner(client, key):
    got = _ok(_mcp(client, key, "register_agent", {"label": "drain", "role_hint": "planner"}))
    assert got["active_role"] == "planner", got
    return got["agent_id"]


def _prd(client, auth, db, proj, slug, *, status="approved", covered=True, body=None):
    """A PRD with one buildable section, approved and decomposed unless told otherwise."""
    r = client.post("/api/prds", json={"title": f"PRD {slug}", "project_id": proj,
                                       "body": BODY.format(slug=slug) if body is None else body},
                    headers=auth)
    assert r.status_code in (200, 201), r.text
    prd = db.get(Prd, keys_svc.resolve_prd(db, r.json()["id"]))
    prd.status = status
    db.commit()
    if covered:
        made = client.post("/api/items", json={
            "title": f"build {slug}", "project_id": proj, "status": "next",
            "prd_id": prd.id, "prd_section": "Build the thing",
            "touchpoints": [f"svc/{slug}.py"],
            "description": "## Acceptance\n- it works"}, headers=auth)
        assert made.status_code in (200, 201), made.text
    return prd.key


def _add(client, key, planner, drain, scope, settings=None):
    args = {"agent_id": planner, "drain": drain, "scope": scope}
    if settings is not None:
        args["settings"] = settings
    return _mcp(client, key, "add_to_drain", args)


# ---- the record -------------------------------------------------------------------------------

def test_add_to_drain_creates_the_drain_and_fleet_status_reads_it(
        client, auth, db, proj, key, planner):
    """The ledger write the PRD asks for: no service, no flags. The supervisor reads it back on
    the roster call it already makes. Sabotage: drop `drains` from `fleet_status` and the
    second half fails."""
    a = _prd(client, auth, db, proj, "alpha")
    got = _ok(_add(client, key, planner, "main", a,
                   {"priority": 2, "tiers": {"backend": "cheap"}, "allow": ["psql"],
                    "max_seats": 3}))
    assert got["name"] == "main" and got["project_id"] == proj
    assert got["scopes"] == [{**got["scopes"][0], "scope": a, "kind": "prd", "priority": 2,
                              "tiers": {"backend": "cheap"}, "allow": ["psql"],
                              "max_seats": 3, "added_by": planner}]

    status = _ok(_mcp(client, key, "fleet_status", {"agent_id": planner}))
    [drain] = status["drains"]
    assert drain["id"] == got["id"]
    assert [s["scope"] for s in drain["scopes"]] == [a]


def test_fleet_status_says_no_drain_with_an_empty_list_not_an_absent_key(
        client, key, planner):
    status = _ok(_mcp(client, key, "fleet_status", {"agent_id": planner, "view": "roster"}))
    assert status["drains"] == []


def test_a_second_scope_joins_the_same_drain_and_re_adding_replaces_settings(
        client, auth, db, proj, key, planner):
    a = _prd(client, auth, db, proj, "alpha")
    b = _prd(client, auth, db, proj, "beta")
    _ok(_add(client, key, planner, "main", a))
    got = _ok(_add(client, key, planner, "main", b, {"priority": 1}))
    assert [s["scope"] for s in got["scopes"]] == [a, b]

    again = _ok(_add(client, key, planner, "main", a, {"max_seats": 1}))
    assert [s["scope"] for s in again["scopes"]] == [a, b], "re-adding duplicated the scope"
    assert again["scopes"][0]["max_seats"] == 1
    assert db.query(Drain).count() == 1


def test_a_line_is_a_scope_too(client, auth, db, proj, key, planner):
    line = _ok(_mcp(client, key, "create_line", {"agent_id": planner}))
    got = _ok(_add(client, key, planner, "main", line["id"]))
    assert got["scopes"][0]["kind"] == "line"
    assert got["scopes"][0]["scope"] == db.get(Line, keys_svc.resolve_line(db, line["id"])).key


def test_the_drain_pins_its_projects_repo(client, auth, db, proj, key, planner):
    project = db.get(Project, proj)
    project.repo_url = "github.com/acme/app"
    db.commit()
    got = _ok(_add(client, key, planner, "main", _prd(client, auth, db, proj, "alpha")))
    assert got["repo"] == "github.com/acme/app" and got["repo_known"] is True


def test_a_drain_made_before_its_project_named_a_repo_pins_it_on_the_next_write(
        client, auth, db, proj):
    """`repo: null` is "nobody said", and it must be able to stop being true: the project
    sets `repo_url` later, and the drain learns it on its next write instead of refusing every
    sibling-project scope for good. Once pinned it does not move. Sabotage: drop `_pin_repo`
    from `ensure` and the sibling PRD is refused as "no repo_url"."""
    mine = _prd(client, auth, db, proj, "mine")
    got = drains_svc.add_to_drain(db, project_id=proj, drain_ref="main", scope_ref=mine)
    assert got["repo"] is None and got["repo_known"] is False

    db.get(Project, proj).repo_url = "github.com/acme/app"
    db.commit()
    other = _other_project(client, auth, db, "github.com/acme/other")
    stranger = _prd(client, auth, db, other, "stranger")
    with pytest.raises(drains_svc.DrainRefused) as e:
        drains_svc.add_to_drain(db, project_id=proj, drain_ref="main", scope_ref=stranger)
    assert "github.com/acme/other" in str(e.value) and "github.com/acme/app" in str(e.value)

    db.rollback()
    db.get(Project, other).repo_url = "github.com/acme/app"
    db.commit()
    got = drains_svc.add_to_drain(db, project_id=proj, drain_ref="main", scope_ref=stranger)
    assert got["repo"] == "github.com/acme/app" and got["repo_known"] is True
    assert [s["scope"] for s in got["scopes"]] == [mine, stranger]

    db.get(Project, proj).repo_url = "github.com/acme/renamed"
    db.commit()
    got = drains_svc.update_settings(db, project_id=proj, ref="main", settings={"merge": True})
    assert got["repo"] == "github.com/acme/app", "a pinned repo moved"


# ---- refusals, each named ---------------------------------------------------------------------

def test_an_unapproved_prd_is_refused_and_the_reason_says_so(
        client, auth, db, proj, key, planner):
    """Sabotage: delete the status check in `_require_buildable_prd` and this goes green on
    the add — and the drain then mints for a spec nobody finished grilling."""
    draft = _prd(client, auth, db, proj, "draft", status="draft")
    err = _err(_add(client, key, planner, "main", draft))
    assert err["code"] == "validation"
    assert draft in err["message"] and "not approved" in err["message"]
    assert db.query(Drain).count() == 0, "a refused add left an empty drain behind"


def test_a_prd_with_coverage_gaps_is_refused_and_names_the_section(
        client, auth, db, proj, key, planner):
    gappy = _prd(client, auth, db, proj, "gappy", covered=False)
    err = _err(_add(client, key, planner, "main", gappy))
    assert "coverage gaps" in err["message"] and "Build the thing" in err["message"]


def test_an_unshaped_prd_is_refused_rather_than_read_as_no_gaps(
        client, auth, db, proj, key, planner):
    """`gaps: []` on a body with no `##` is not a clean pass (`shaped: false`)."""
    flat = _prd(client, auth, db, proj, "flat", covered=False, body="Just prose, no sections.")
    err = _err(_add(client, key, planner, "main", flat))
    assert "shaped: false" in err["message"]


def test_a_prd_already_in_another_drain_is_refused_and_names_that_drain(
        client, auth, db, proj, key, planner):
    a = _prd(client, auth, db, proj, "alpha")
    _ok(_add(client, key, planner, "main", a))
    err = _err(_add(client, key, planner, "other", a))
    assert err["code"] == "validation"
    assert a in err["message"] and "'main'" in err["message"]
    assert db.query(Drain).count() == 1


def test_the_schema_refuses_one_prd_in_two_drains_even_past_the_service(
        client, auth, db, proj, key, planner):
    a = _prd(client, auth, db, proj, "alpha")
    _ok(_add(client, key, planner, "main", a))
    prd_id = keys_svc.resolve_prd(db, a)
    other = Drain(id="drn_other", project_id=proj, name="other", tiers={}, allows=[])
    db.add(other)
    db.flush()
    db.add(DrainScope(id="dsc_dup", drain_id=other.id, prd_id=prd_id, tiers={}, allows=[]))
    with pytest.raises(IntegrityError):
        db.commit()
    db.rollback()


def test_an_unknown_setting_is_refused_by_name_not_dropped(
        client, auth, db, proj, key, planner):
    a = _prd(client, auth, db, proj, "alpha")
    err = _err(_add(client, key, planner, "main", a, {"max_workers": 4}))
    assert "max_workers" in err["message"]
    err = _err(_add(client, key, planner, "main", a, {"tiers": {"backend": "huge"}}))
    assert "huge" in err["message"]


def test_an_unknown_scope_is_not_found(client, key, planner):
    err = _err(_add(client, key, planner, "main", "NOPE-P999"))
    assert err["code"] == "not_found"


def _other_project(client, auth, db, repo):
    other = client.post("/api/projects", json={"name": "Elsewhere"}, headers=auth).json()["id"]
    db.get(Project, other).repo_url = repo
    db.commit()
    return other


def test_a_prd_from_another_repo_is_refused_and_names_both_repos(client, auth, db, proj):
    """Service-level: the MCP key here is scoped to one project. Sabotage: return early from
    `_require_same_repo` and the foreign PRD joins the drain."""
    db.get(Project, proj).repo_url = "github.com/acme/app"
    db.commit()
    other = _other_project(client, auth, db, "github.com/acme/other")
    foreign = _prd(client, auth, db, other, "foreign")
    with pytest.raises(drains_svc.DrainRefused) as e:
        drains_svc.add_to_drain(db, project_id=proj, drain_ref="main", scope_ref=foreign)
    assert "github.com/acme/other" in str(e.value) and "github.com/acme/app" in str(e.value)
    assert db.query(Drain).count() == 0


def test_a_prd_from_a_project_with_no_repo_is_refused_as_unconfirmed(client, auth, db, proj):
    """Nobody said which repo it is: that is not "same repo"."""
    db.get(Project, proj).repo_url = "github.com/acme/app"
    db.commit()
    other = _other_project(client, auth, db, None)
    foreign = _prd(client, auth, db, other, "foreign")
    with pytest.raises(drains_svc.DrainRefused) as e:
        drains_svc.add_to_drain(db, project_id=proj, drain_ref="main", scope_ref=foreign)
    assert "no repo_url" in str(e.value)


def test_a_prd_from_another_project_on_the_same_repo_is_accepted(client, auth, db, proj):
    """The control for the two above: a monorepo split across projects is one repo."""
    db.get(Project, proj).repo_url = "github.com/acme/app"
    db.commit()
    other = _other_project(client, auth, db, "github.com/acme/app")
    sibling = _prd(client, auth, db, other, "sibling")
    got = drains_svc.add_to_drain(db, project_id=proj, drain_ref="main", scope_ref=sibling)
    assert [s["scope"] for s in got["scopes"]] == [sibling]


def test_a_scope_outside_the_callers_projects_is_not_found_not_described(
        client, auth, db, proj):
    other = _other_project(client, auth, db, None)
    foreign = _prd(client, auth, db, other, "foreign")
    with pytest.raises(drains_svc.DrainNotFound):
        drains_svc.add_to_drain(db, project_id=proj, drain_ref="main", scope_ref=foreign,
                                allowed_project_ids=[proj])


def test_a_scope_the_key_can_read_but_not_write_is_not_found_over_mcp(client, auth, db, proj):
    """The caller's WRITABLE projects bound the scope, not its readable ones: a scope in the
    drain is one the supervisor key mints seats for, so a PRD the key can only read would sit
    in the record as a 403 on every mint — the thing the acceptance says is never on record.

    An account-wide key whose owner writes `proj` and only reads the other project. Sabotage:
    pass `readable` from the dispatcher and the read-only project's PRD joins the drain.
    """
    from app.models import Membership

    db.get(Project, proj).repo_url = "github.com/acme/app"
    db.commit()
    other = _other_project(client, auth, db, "github.com/acme/app")
    foreign = _prd(client, auth, db, other, "foreign")
    wide = client.post("/api/api-keys", json={"name": "wide", "expires_in_days": None,
                                              "tool_tiers": ["fleet", "prd"]}, headers=auth)
    assert wide.status_code == 201, wide.text
    wide = wide.json()["plaintext"]
    planner = _ok(_mcp(client, wide, "register_agent",
                       {"label": "p", "role_hint": "planner", "project_id": proj}))["agent_id"]
    args = {"agent_id": planner, "project_id": proj, "drain": "main", "scope": foreign}

    for row in db.query(Membership).filter(Membership.project_id == other):
        row.access = "read"
    db.commit()
    err = _err(_mcp(client, wide, "add_to_drain", args))
    assert err["code"] == "not_found", err
    assert db.query(Drain).count() == 0

    # The control: the same call once the owner may write that project too.
    for row in db.query(Membership).filter(Membership.project_id == other):
        row.access = "write"
    db.commit()
    got = _ok(_mcp(client, wide, "add_to_drain", args))
    assert [s["scope"] for s in got["scopes"]] == [foreign]


# ---- two writers at once ----------------------------------------------------------------------

def test_a_race_past_the_check_is_refused_by_name_not_as_an_integrity_error(
        client, auth, db, proj, monkeypatch):
    """Two planners put one PRD in two drains at the same moment: both pass the service's
    "already in a drain?" read, and the schema's UNIQUE stops the second. That used to leave
    the caller a bare IntegrityError — a 500 naming nothing. The race is reproduced by blinding
    that read once. Sabotage: drop the retry in `add_to_drain` and this raises IntegrityError.
    """
    a = _prd(client, auth, db, proj, "alpha")
    drains_svc.add_to_drain(db, project_id=proj, drain_ref="main", scope_ref=a)
    real, calls = drains_svc._scope_row, []

    def blind_once(*args, **kwargs):
        calls.append(1)
        return None if len(calls) == 1 else real(*args, **kwargs)

    monkeypatch.setattr(drains_svc, "_scope_row", blind_once)
    with pytest.raises(drains_svc.DrainRefused) as e:
        drains_svc.add_to_drain(db, project_id=proj, drain_ref="other", scope_ref=a)
    assert len(calls) == 2, "the refusal did not come from the second look"
    assert a in str(e.value) and "'main'" in str(e.value)
    assert [d.name for d in db.query(Drain)] == ["main"], "the losing write left a drain behind"


def test_two_first_writes_to_one_new_drain_name_both_land_in_the_one_drain(
        client, auth, db, proj, monkeypatch):
    """The other UNIQUE two planners can meet at: project + name, when both create the drain.
    The loser joins the drain that now exists. `find` is blinded for the first attempt (its
    two looks: the add's own and `ensure`'s), which is what the other writer's uncommitted
    row looks like."""
    a = _prd(client, auth, db, proj, "alpha")
    b = _prd(client, auth, db, proj, "beta")
    drains_svc.add_to_drain(db, project_id=proj, drain_ref="main", scope_ref=a)
    real, calls = drains_svc.find, []

    def blind_first_attempt(*args, **kwargs):
        calls.append(1)
        return None if len(calls) <= 2 else real(*args, **kwargs)

    monkeypatch.setattr(drains_svc, "find", blind_first_attempt)
    got = drains_svc.add_to_drain(db, project_id=proj, drain_ref="main", scope_ref=b)
    assert [s["scope"] for s in got["scopes"]] == [a, b]
    assert db.query(Drain).count() == 1


# ---- who may write ----------------------------------------------------------------------------

def test_only_a_planner_may_add_or_remove_a_scope(client, auth, db, proj, key, planner):
    """Sabotage: drop `add_to_drain` from `fleet.TOOL_ROLES` and the worker's add succeeds."""
    a = _prd(client, auth, db, proj, "alpha")
    worker = _ok(_mcp(client, key, "register_agent",
                      {"label": "w", "role_hint": "worker"}))["agent_id"]
    err = _err(_add(client, key, worker, "main", a))
    assert "planner" in err["message"]
    _ok(_add(client, key, planner, "main", a))
    err = _err(_mcp(client, key, "remove_from_drain",
                    {"agent_id": worker, "drain": "main", "scope": a}))
    assert "planner" in err["message"]
    assert assert_scopes(db) == [keys_svc.resolve_prd(db, a)]


def assert_scopes(db):
    db.expire_all()
    return [s.prd_id or s.line_id for s in db.query(DrainScope).all()]


def test_remove_from_drain_takes_the_scope_out_and_the_drain_stays(
        client, auth, db, proj, key, planner):
    a = _prd(client, auth, db, proj, "alpha")
    _ok(_add(client, key, planner, "main", a))
    got = _ok(_mcp(client, key, "remove_from_drain",
                   {"agent_id": planner, "drain": "main", "scope": a}))
    assert got["scopes"] == []
    assert db.query(Drain).count() == 1, "an empty drain idles; it does not end"
    again = _err(_mcp(client, key, "remove_from_drain",
                      {"agent_id": planner, "drain": "main", "scope": a}))
    assert again["code"] == "not_found"
    # Out of one drain, the PRD may join another.
    _ok(_add(client, key, planner, "other", a))


def test_an_absent_scope_reads_the_same_whether_or_not_such_a_key_exists(
        client, auth, db, proj, key, planner):
    """`remove_from_drain` resolves any PRD or line key in the deployment, so "unknown scope"
    for one and "not in this drain" for another would tell a caller which keys exist in
    projects it cannot read. One sentence, in the words the caller typed. Sabotage: let
    `_resolve_scope`'s own not-found through and the two messages differ."""
    _ok(_add(client, key, planner, "main", _prd(client, auth, db, proj, "alpha")))
    foreign = _prd(client, auth, db, _other_project(client, auth, db, None), "foreign")

    def gone(scope):
        err = _err(_mcp(client, key, "remove_from_drain",
                        {"agent_id": planner, "drain": "main", "scope": scope}))
        assert err["code"] == "not_found", err
        return err["message"]

    assert gone(foreign) == gone("NOPE-P999").replace("NOPE-P999", foreign)
    assert foreign in gone(foreign) and "'main'" in gone(foreign)


def test_a_key_limited_to_one_prd_adds_and_removes_only_that_prd(
        client, auth, db, proj, key, planner):
    """A PRD-limited key (GRPH-1973) writes only its own PRD. A drain's supervisor mints seats
    for every scope in the record, so adding ANOTHER PRD or a line is that key starting work
    outside its PRD by another key's hand, and removing one stops it. Sabotage: drop either
    tool from `authz.PRD_KEY_PRD_ARGS` and its refusal here goes green."""
    mine = _prd(client, auth, db, proj, "mine")
    theirs = _prd(client, auth, db, proj, "theirs")
    line = _ok(_mcp(client, key, "create_line", {"agent_id": planner}))["id"]
    _ok(_add(client, key, planner, "main", theirs))

    minted = client.post("/api/api-keys", json={"name": "one prd", "prd_id": mine,
                                                "tool_tiers": ["fleet"]}, headers=auth)
    assert minted.status_code == 201, minted.text
    limited = minted.json()["plaintext"]
    code = client.post("/api/fleet/seats", json={"project_id": proj, "roles": ["planner"],
                                                 "wave": "w"}, headers=auth).json()["seats"][0]["code"]
    bound = _ok(_mcp(client, limited, "register_agent",
                     {"label": "bound planner", "enrolment_code": code}))
    assert bound["active_role"] == "planner", bound

    for tool, scope in (("add_to_drain", theirs), ("add_to_drain", line),
                        ("remove_from_drain", theirs)):
        err = _err(_mcp(client, limited, tool,
                        {"agent_id": bound["agent_id"], "drain": "main", "scope": scope}))
        assert err.get("rule_id") == "keys.prd_limited", (tool, scope, err)
    assert assert_scopes(db) == [keys_svc.resolve_prd(db, theirs)]

    # The control: its own PRD goes in, and comes out.
    got = _ok(_add(client, limited, bound["agent_id"], "main", mine))
    assert [s["scope"] for s in got["scopes"]] == [theirs, mine]
    got = _ok(_mcp(client, limited, "remove_from_drain",
                   {"agent_id": bound["agent_id"], "drain": "main", "scope": mine}))
    assert [s["scope"] for s in got["scopes"]] == [theirs]


# ---- one supervisor key -----------------------------------------------------------------------

def test_every_seat_of_a_multi_scope_drain_is_minted_and_recorded_under_one_key(
        client, auth, db, proj, key, planner):
    """ACCEPTANCE: "Every seat of a multi-scope drain is minted and recorded under the one
    supervisor key, with no 403 or 404 on record."

    One key: the planner adds two PRDs to one drain, reads the scopes back from the record,
    mints one seat per scope, and each child claims its scope's item. The same key then checks
    every seat and records a cut for every item — all 200, every seat `ok`.
    """
    a = _prd(client, auth, db, proj, "alpha")
    b = _prd(client, auth, db, proj, "beta")
    _ok(_add(client, key, planner, "main", a))
    _ok(_add(client, key, planner, "main", b))

    [drain] = _ok(_mcp(client, key, "fleet_status", {"agent_id": planner}))["drains"]
    codes, claimed = [], []
    for scope in drain["scopes"]:
        seat = _ok(_mcp(client, key, "mint_enrolment",
                        {"agent_id": planner, "role": "worker", "scope": scope["scope"]}))
        assert "warning" not in seat, seat
        codes.append(seat["enrolment_code"])
        child = _ok(_mcp(client, key, "register_agent",
                         {"label": scope["scope"], "enrolment_code": seat["enrolment_code"]}))
        got = _ok(_mcp(client, key, "claim_next", {"agent_id": child["agent_id"]}))
        assert got["item"]["prd_id"] in (scope["scope"], keys_svc.resolve_prd(db, scope["scope"]))
        claimed.append(got["item"]["id"])
    assert len(set(claimed)) == 2

    checked = client.post("/api/fleet/observations", json={"kind": "seats", "seats": codes},
                          headers={"X-API-Key": key})
    assert checked.status_code == 200, checked.text
    assert checked.json()["ok"] is True, checked.json()
    for item in claimed:
        cut = client.post("/api/fleet/observations",
                          json={"item_id": item, "kind": "cut_from", "branch": "gb/drain",
                                "base": BASE}, headers={"X-API-Key": key})
        assert cut.status_code == 200, cut.text


# ---- the REST half ----------------------------------------------------------------------------

def test_a_person_sets_the_drains_own_caps_and_reads_them_back(client, auth, proj):
    put = client.put("/api/fleet/drains/main", params={"project_id": proj},
                     json={"max_workers": 4, "spend_cap": 2_000_000, "merge": True,
                           "tiers": {"frontend": "frontier"}, "allows": ["psql"]},
                     headers=auth)
    assert put.status_code == 200, put.text
    assert put.json()["max_workers"] == 4 and put.json()["merge"] is True
    bad = client.put("/api/fleet/drains/main", params={"project_id": proj},
                     json={"workers": 4}, headers=auth)
    assert bad.status_code == 422 and "workers" in bad.json()["detail"]
    got = client.get("/api/fleet/drains", params={"project_id": proj}, headers=auth).json()
    [drain] = got["drains"]
    assert drain["spend_cap"] == 2_000_000 and drain["allows"] == ["psql"]
    assert drain["scopes"] == []


def test_the_payload_is_what_fleet_status_lists(client, auth, db, proj):
    drains_svc.update_settings(db, project_id=proj, ref="main", settings={"max_workers": 2})
    assert fleet_svc.fleet_status(db, proj)["drains"] == drains_svc.list_drains(db, proj)


class _Statements:
    def __init__(self, db):
        self.engine, self.sql = db.get_bind(), []

    def _hit(self, conn, cursor, statement, *a, **k):
        self.sql.append(" ".join(statement.split()))

    def __enter__(self):
        event.listen(self.engine, "before_cursor_execute", self._hit)
        return self

    def __exit__(self, *exc):
        event.remove(self.engine, "before_cursor_execute", self._hit)


def test_listing_the_drains_costs_the_same_statements_for_one_scope_as_for_six(
        client, auth, db, proj):
    """`fleet_status` carries the drains on every poll, and a repo's one drain holds every
    PRD being built. Rendering each scope's key through `Prd.key` was a full PRD row — its
    markdown body — and its project, per scope, per poll. Sabotage: render a scope with
    `db.get(Prd, ...).key` and the count grows with the scopes."""
    keys = [_prd(client, auth, db, proj, "s0")]
    drains_svc.add_to_drain(db, project_id=proj, drain_ref="main", scope_ref=keys[0])
    line = client.post("/api/mcp", json={
        "jsonrpc": "2.0", "id": 1, "method": "tools/call",
        "params": {"name": "create_line", "arguments": {}}},
        headers={"X-API-Key": client.post(
            "/api/api-keys", json={"name": "k", "project_id": proj, "expires_in_days": None,
                                   "tool_tiers": ["prd"]}, headers=auth).json()["plaintext"]},
    ).json()["result"]["structuredContent"]["id"]
    drains_svc.add_to_drain(db, project_id=proj, drain_ref="main", scope_ref=line)

    def listed():
        db.expire_all()
        with _Statements(db) as seen:
            out = drains_svc.list_drains(db, proj)
        return out, seen.sql

    _, few = listed()
    for i in range(1, 6):
        keys.append(_prd(client, auth, db, proj, f"s{i}"))
        drains_svc.add_to_drain(db, project_id=proj, drain_ref="main", scope_ref=keys[-1])
    out, many = listed()

    [drain] = out
    assert [s["scope"] for s in drain["scopes"]] == [keys[0], line, *keys[1:]]
    assert len(many) == len(few), many
    assert not any("prds.body" in sql for sql in many), "listing drains read a PRD body"
