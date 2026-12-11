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
