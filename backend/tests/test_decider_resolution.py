"""Decider credential resolution and selection (PRD-45 S2, GRPH-896).

Mirrors `test_credentials_resolution.py` and `test_credential_selection.py` for the third
pointer. The decider is a System One model that returns calibrated probabilities; used for
memory adjudication when configured. No fallback: a decider that does not answer degrades
to similarity.
"""
from __future__ import annotations

import pytest

from app.models import Credential, DeploymentConfig, Organization, Project
from app.security import secrets
from app.services import platform as platform_svc


@pytest.fixture()
def db(client):
    from app.db import SessionLocal
    s = SessionLocal()
    try:
        yield s
    finally:
        s.close()


@pytest.fixture()
def project(db):
    p = Project(id="p1", name="P1", tag="P1")
    db.add(p)
    db.commit()
    return p


def _credential(db, cid="cred_1", *, kind="systemone", org_id=None, model="laya", key="sk-live", state="valid"):
    """Create a credential. Default kind is 'systemone' (decider)."""
    if org_id and db.get(Organization, org_id) is None:
        db.add(Organization(id=org_id, name=org_id))
        db.commit()
    c = Credential(id=cid, kind=kind, org_id=org_id, model=model,
                   api_key=secrets.encrypt(key), label=cid, state=state)
    db.add(c)
    db.commit()
    return c


# ---- Resolution order --------------------------------------------------------------------


def test_no_decider_configured_returns_none_source(db, project):
    """A project with no decider pointer and no scope default gets source='none'."""
    resolved = platform_svc.resolve_decider(db, "p1")
    assert resolved.provider_id == ""
    assert resolved.source == "none"
    assert resolved.chat is None


def test_project_pointer_wins(db, project):
    """A project's decider_credential_id beats the scope default."""
    cred_project = _credential(db, "cred_project", kind="systemone")
    cred_default = _credential(db, "cred_default", kind="systemone")
    project.decider_credential_id = cred_project.id
    db.add(DeploymentConfig(scope="", decider_credential_id=cred_default.id))
    db.commit()

    resolved = platform_svc.resolve_decider(db, "p1")
    assert resolved.source == "project"
    assert resolved.credential_id == cred_project.id


def test_scope_default_catches_project_with_no_pointer(db, project):
    """A project with no decider pointer falls back to the scope default."""
    cred_default = _credential(db, "cred_default", kind="systemone")
    db.add(DeploymentConfig(scope="", decider_credential_id=cred_default.id))
    db.commit()

    resolved = platform_svc.resolve_decider(db, "p1")
    assert resolved.source == "deployment"
    assert resolved.credential_id == cred_default.id


def test_dangling_project_pointer_falls_to_default(db, project):
    """A project pointer to an unreachable credential falls to the default (asymmetric with chat)."""
    cred_bad = _credential(db, "cred_bad", kind="systemone", state="unreachable")
    cred_default = _credential(db, "cred_default", kind="systemone")
    project.decider_credential_id = cred_bad.id
    db.add(DeploymentConfig(scope="", decider_credential_id=cred_default.id))
    db.commit()

    resolved = platform_svc.resolve_decider(db, "p1")
    # Unlike chat, an unreachable project decider does NOT fall back — there's nothing below
    # the default but None. But if the project pointer is dangling (does not resolve in scope),
    # it falls to the default.
    assert resolved.source == "deployment"
    assert resolved.credential_id == cred_default.id


def test_unreachable_default_is_still_returned(db, project):
    """An unreachable scope default is still returned (asymmetry preserved from chat)."""
    cred_bad = _credential(db, "cred_bad", kind="systemone", state="unreachable")
    db.add(DeploymentConfig(scope="", decider_credential_id=cred_bad.id))
    db.commit()

    resolved = platform_svc.resolve_decider(db, "p1")
    assert resolved.source == "deployment"
    assert resolved.credential_id == cred_bad.id


def test_cross_scope_credential_is_not_reachable(db, project):
    """A credential from another org is not reachable."""
    cred_theirs = _credential(db, "cred_theirs", kind="systemone", org_id="other-org")
    project.decider_credential_id = cred_theirs.id
    db.commit()

    resolved = platform_svc.resolve_decider(db, "p1")
    # Source is 'dangling' because the pointer is set but does not resolve in this scope
    assert resolved.source == "dangling"
    assert resolved.fell_back_from == cred_theirs.id


# ---- set_project_decider -----------------------------------------------------------------


def test_set_project_decider_accepts_valid_decider(db, project):
    """set_project_decider accepts a valid decider credential."""
    cred = _credential(db, "cred_decider", kind="systemone", state="valid")
    result = platform_svc.set_project_decider(db, "p1", decider_credential_id=cred.id)
    assert result.decider_credential_id == cred.id


def test_set_project_decider_refuses_chat_credential(db, project):
    """A chat credential cannot be the decider (422 names the type)."""
    cred = _credential(db, "cred_chat", kind="anthropic", state="valid")
    with pytest.raises(ValueError, match="does not serve the decider role"):
        platform_svc.set_project_decider(db, "p1", decider_credential_id=cred.id)


def test_set_project_decider_refuses_unproven(db, project):
    """An UNPROVEN credential cannot be the decider."""
    cred = _credential(db, "cred_unproven", kind="systemone", state="pending_validation")
    with pytest.raises(ValueError, match="has never been validated"):
        platform_svc.set_project_decider(db, "p1", decider_credential_id=cred.id)


def test_set_project_decider_clears_with_none(db, project):
    """Passing None clears the decider pointer."""
    cred = _credential(db, "cred_decider", kind="systemone", state="valid")
    project.decider_credential_id = cred.id
    db.commit()

    result = platform_svc.set_project_decider(db, "p1", decider_credential_id=None)
    assert result.decider_credential_id is None


# ---- set_scope_defaults ------------------------------------------------------------------


def test_set_scope_defaults_accepts_decider(db):
    """set_scope_defaults accepts decider_credential_id."""
    cred = _credential(db, "cred_decider", kind="systemone", state="valid")
    result = platform_svc.set_scope_defaults(db, "", decider_credential_id=cred.id)
    assert result.decider_credential_id == cred.id


def test_set_scope_defaults_refuses_chat_credential(db):
    """A chat credential cannot be the scope decider default."""
    cred = _credential(db, "cred_chat", kind="anthropic", state="valid")
    with pytest.raises(ValueError, match="does not serve the decider role"):
        platform_svc.set_scope_defaults(db, "", decider_credential_id=cred.id)


def test_set_scope_defaults_refuses_unproven(db):
    """An UNPROVEN credential cannot be the scope decider default."""
    cred = _credential(db, "cred_unproven", kind="systemone", state="pending_validation")
    with pytest.raises(ValueError, match="has never been validated"):
        platform_svc.set_scope_defaults(db, "", decider_credential_id=cred.id)


def test_set_scope_defaults_clears_decider_with_none(db):
    """Passing None clears the scope decider default."""
    cred = _credential(db, "cred_decider", kind="systemone", state="valid")
    db.add(DeploymentConfig(scope="", decider_credential_id=cred.id))
    db.commit()

    result = platform_svc.set_scope_defaults(db, "", decider_credential_id=None)
    assert result.decider_credential_id is None


# ---- list_credentials --------------------------------------------------------------------


def test_listing_includes_serves_field(db, project):
    """GET /credentials rows carry the serves field."""
    cred_chat = _credential(db, "cred_chat", kind="anthropic")
    cred_decider = _credential(db, "cred_decider", kind="systemone")
    listing = platform_svc.list_credentials(db, "")
    by_id = {c["id"]: c for c in listing}
    assert "chat" in by_id[cred_chat.id]["serves"]
    assert "decide" in by_id[cred_decider.id]["serves"]


def test_listing_marks_is_decider(db, project):
    """GET /credentials rows carry is_decider for the scope default."""
    cred = _credential(db, "cred_decider", kind="systemone")
    db.add(DeploymentConfig(scope="", decider_credential_id=cred.id))
    db.commit()

    listing = platform_svc.list_credentials(db, "")
    by_id = {c["id"]: c for c in listing}
    assert by_id[cred.id]["is_decider"] is True


def test_listing_used_by_includes_decider_pointers(db, project):
    """used_by includes projects pointing via decider_credential_id."""
    cred = _credential(db, "cred_decider", kind="systemone")
    project.decider_credential_id = cred.id
    db.commit()

    listing = platform_svc.list_credentials(db, "")
    by_id = {c["id"]: c for c in listing}
    assert "p1" in by_id[cred.id]["used_by"]


def test_memory_decide_none_disables_even_with_default(db, project):
    """Explicit `none` on memory.decide turns the decider off for this project (D5)."""
    cred = _credential(db, "cred_decider", kind="systemone", state="valid")
    db.add(DeploymentConfig(scope="", decider_credential_id=cred.id))
    project.chat_roles = {"memory.decide": {"credential_id": platform_svc.DECIDER_ROLE_NONE}}
    db.commit()

    resolved = platform_svc.resolve_decider(db, "p1")
    assert resolved.source == "none"
    assert resolved.decider is None
    assert resolved.credential_id == ""


def test_listing_falling_back_includes_decider(db, project):
    """falling_back includes projects whose decider pointer is unreachable."""
    cred = _credential(db, "cred_decider", kind="systemone", state="unreachable")
    project.decider_credential_id = cred.id
    db.commit()

    listing = platform_svc.list_credentials(db, "")
    by_id = {c["id"]: c for c in listing}
    assert "p1" in by_id[cred.id]["falling_back"]


# ---- Per-job roles and the shared answer store (GRPH-P105 S1) -----------------------------

from app.providers.decide import Answer, Decision  # noqa: E402

JOBS = ("memory.decide", "grill.classify", "delegation.tier")


def _org_project(db, org="org1"):
    if db.get(Organization, org) is None:
        db.add(Organization(id=org, name=org))
        db.commit()
    p = Project(id="po", name="PO", tag="PO", org_id=org)
    db.add(p)
    db.commit()
    return p


@pytest.mark.parametrize("job", JOBS)
def test_role_with_no_pointer_resolves_to_none(db, project, job):
    r = platform_svc.resolve_decider(db, "p1", job)
    assert r.decider is None and r.source == "none"


@pytest.mark.parametrize("job", JOBS)
def test_each_role_resolves_at_project_level(db, project, job):
    c = _credential(db, "cp")
    platform_svc.set_project_decider_roles(db, "p1", {job: {"credential_id": c.id}})
    r = platform_svc.resolve_decider(db, "p1", job)
    assert r.source == "role" and r.credential_id == c.id
    for other in JOBS:
        if other != job:
            assert platform_svc.resolve_decider(db, "p1", other).decider is None


@pytest.mark.parametrize("job", JOBS)
def test_each_role_resolves_at_org_level(db, job):
    _org_project(db)
    c = _credential(db, "co", org_id="org1")
    platform_svc.set_scope_decider_roles(db, "org1", {job: {"credential_id": c.id}})
    r = platform_svc.resolve_decider(db, "po", job)
    assert r.source == "org" and r.credential_id == c.id
    for other in JOBS:
        if other != job:
            assert platform_svc.resolve_decider(db, "po", other).decider is None


@pytest.mark.parametrize("job", JOBS)
def test_each_role_resolves_at_platform_level(db, project, job):
    c = _credential(db, "cpl")
    platform_svc.set_scope_decider_roles(db, "", {job: {"credential_id": c.id}})
    r = platform_svc.resolve_decider(db, "p1", job)
    assert r.source == "platform" and r.credential_id == c.id
    for other in JOBS:
        if other != job:
            assert platform_svc.resolve_decider(db, "p1", other).decider is None


def test_org_project_falls_through_to_platform(db):
    _org_project(db)
    c = _credential(db, "cpl")
    platform_svc.set_scope_decider_roles(db, "", {"grill.classify": {"credential_id": c.id}})
    r = platform_svc.resolve_decider(db, "po", "grill.classify")
    assert r.source == "platform" and r.credential_id == c.id


def test_project_beats_org_beats_platform(db):
    _org_project(db)
    cp = _credential(db, "cp", org_id="org1")
    co = _credential(db, "co", org_id="org1")
    cpl = _credential(db, "cpl")
    platform_svc.set_scope_decider_roles(db, "", {"delegation.tier": {"credential_id": cpl.id}})
    platform_svc.set_scope_decider_roles(db, "org1", {"delegation.tier": {"credential_id": co.id}})
    assert platform_svc.resolve_decider(db, "po", "delegation.tier").credential_id == co.id
    platform_svc.set_project_decider_roles(db, "po", {"delegation.tier": {"credential_id": cp.id}})
    assert platform_svc.resolve_decider(db, "po", "delegation.tier").credential_id == cp.id


def test_role_pointer_stores_calibration(db, project):
    c = _credential(db, "cp")
    platform_svc.set_project_decider_roles(db, "p1", {"grill.classify": {
        "credential_id": c.id, "thresholds": {"resolved": 0.8}, "abstain_band": [0.3, 0.6]}})
    r = platform_svc.resolve_decider(db, "p1", "grill.classify")
    assert r.role_config == {"thresholds": {"resolved": 0.8}, "abstain_band": [0.3, 0.6]}


def test_bad_calibration_and_unknown_role_refused(db, project):
    c = _credential(db, "cp")
    with pytest.raises(ValueError):
        platform_svc.set_project_decider_roles(db, "p1", {"nope": {"credential_id": c.id}})
    with pytest.raises(ValueError):
        platform_svc.set_project_decider_roles(db, "p1", {"grill.classify": {
            "credential_id": c.id, "abstain_band": [0.9, 0.1]}})
    with pytest.raises(ValueError):
        platform_svc.set_project_decider_roles(db, "p1", {"grill.classify": {
            "credential_id": c.id, "thresholds": {"x": 2}}})


def test_memory_decide_with_only_old_pointers_is_unchanged(db, project):
    """Old project pointer, old chat_roles pointer and old scope default all still resolve."""
    cd = _credential(db, "cd")
    db.add(DeploymentConfig(scope="", decider_credential_id=cd.id))
    db.commit()
    assert platform_svc.resolve_decider(db, "p1").source == "deployment"
    cp = _credential(db, "cp")
    project.decider_credential_id = cp.id
    db.commit()
    assert platform_svc.resolve_decider(db, "p1").source == "project"
    cr = _credential(db, "cr")
    project.chat_roles = {"memory.decide": {"credential_id": cr.id}}
    db.commit()
    r = platform_svc.resolve_decider(db, "p1")
    assert r.source == "role" and r.credential_id == cr.id
    # the legacy pointer does not leak into the new roles
    assert platform_svc.resolve_decider(db, "p1", "grill.classify").decider is None


def test_none_disables_a_job_without_touching_others(db, project):
    c = _credential(db, "cp")
    platform_svc.set_scope_decider_roles(db, "", {
        "grill.classify": {"credential_id": c.id}, "delegation.tier": {"credential_id": c.id}})
    platform_svc.set_project_decider_roles(db, "p1", {"grill.classify": {"credential_id": "none"}})
    assert platform_svc.resolve_decider(db, "p1", "grill.classify").decider is None
    assert platform_svc.resolve_decider(db, "p1", "delegation.tier").decider is not None


class _CountingDecider:
    def __init__(self):
        self.calls = 0

    def decide(self, *, state, questions):
        self.calls += 1
        return Decision(answers={"q": Answer(value=0.5, confidence=0.5)}, model="head-a")


def _resolved(model="head-a"):
    d = _CountingDecider()
    return platform_svc.Resolved(provider_id="systemone", chat=None, model=model, decider=d,
                                 role_config={"abstain_band": [0.4, 0.6]}), d


def test_stored_answer_reused_for_identical_state_and_head(db, project):
    res, d = _resolved()
    row, reused = platform_svc.decide_stored(db, res, "grill.classify", "state-1", [])
    db.commit()
    assert not reused and d.calls == 1
    row2, reused2 = platform_svc.decide_stored(db, res, "grill.classify", "state-1", [])
    assert reused2 and d.calls == 1 and row2.id == row.id
    assert row.calibration == {"abstain_band": [0.4, 0.6]}


def test_changed_state_or_head_asks_again(db, project):
    res, d = _resolved()
    platform_svc.decide_stored(db, res, "grill.classify", "state-1", [])
    db.commit()
    platform_svc.decide_stored(db, res, "grill.classify", "state-2", [])
    assert d.calls == 2
    res2, d2 = _resolved("head-b")
    platform_svc.decide_stored(db, res2, "grill.classify", "state-1", [])
    assert d2.calls == 1
    # another job with the same state and head is its own record
    platform_svc.decide_stored(db, res, "delegation.tier", "state-1", [])
    assert d.calls == 3


def test_abstention_is_stored_and_not_reasked(db, project):
    res, d = _resolved()
    row, _ = platform_svc.decide_stored(db, res, "delegation.tier", "s", [],
                                        abstains=lambda a: True)
    db.commit()
    assert row.abstained is True
    row2, reused = platform_svc.decide_stored(db, res, "delegation.tier", "s", [])
    assert reused and row2.abstained is True and d.calls == 1


def test_decider_failure_stores_nothing(db, project):
    class Boom:
        def decide(self, *, state, questions):
            raise RuntimeError("down")

    res = platform_svc.Resolved(provider_id="x", chat=None, model="h", decider=Boom())
    with pytest.raises(RuntimeError):
        platform_svc.decide_stored(db, res, "grill.classify", "s", [])
    assert platform_svc.stored_decider_answer(db, "grill.classify", "h", "s") is None


def test_decider_roles_route(client, auth):
    r = client.put("/api/platform/credentials/decider-roles?project_id=core",
                   json={"roles": {"delegation.tier": {"abstain_band": [0.4, 0.6]}}},
                   headers=auth)
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["decider_roles"] == {"delegation.tier": {"abstain_band": [0.4, 0.6]}}
    assert body["known_roles"] == list(JOBS)
    bad = client.put("/api/platform/credentials/decider-roles?project_id=core",
                     json={"roles": {"nope": {}}}, headers=auth)
    assert bad.status_code == 422
    bad = client.put("/api/platform/credentials/decider-roles?project_id=core",
                     json={"roles": {}, "level": "x"}, headers=auth)
    assert bad.status_code == 422


def test_pointer_names_its_head_and_gate(db, project):
    """D1/D4: the pointer's head is what is asked; a head change re-opens the gate."""
    c = _credential(db, "cp", model="cred-default-head")
    platform_svc.set_project_decider_roles(db, "p1", {"grill.classify": {
        "credential_id": c.id, "head": "graphban-grill-v1", "gate_passed": True,
        "calibrated_head": "graphban-grill-v1", "thresholds": {"accept": 0.9, "reject": 0.1},
        "abstain_band": [0.3, 0.7]}})
    r = platform_svc.resolve_decider(db, "p1", "grill.classify")
    assert r.model == "graphban-grill-v1"
    assert platform_svc.decider_gate_passed(r) is True
    platform_svc.set_project_decider_roles(db, "p1", {"grill.classify": {
        "credential_id": c.id, "head": "graphban-grill-v2", "gate_passed": True,
        "calibrated_head": "graphban-grill-v1"}})
    assert platform_svc.decider_gate_passed(
        platform_svc.resolve_decider(db, "p1", "grill.classify")) is False
    # no head named: the credential's model is the head; no calibration means no gate
    platform_svc.set_project_decider_roles(db, "p1", {"grill.classify": {"credential_id": c.id}})
    r = platform_svc.resolve_decider(db, "p1", "grill.classify")
    assert r.model == "cred-default-head" and platform_svc.decider_gate_passed(r) is False
    assert platform_svc.decider_gate_passed(platform_svc.resolve_decider(
        db, "p1", "delegation.tier")) is False


def test_cheap_model_only_on_tier_and_unknown_fields_refused(db, project):
    c = _credential(db, "cp")
    platform_svc.set_project_decider_roles(db, "p1", {"delegation.tier": {
        "credential_id": c.id, "cheap_model": "claude:sonnet"}})
    r = platform_svc.resolve_decider(db, "p1", "delegation.tier")
    assert r.role_config == {"cheap_model": "claude:sonnet"}
    with pytest.raises(ValueError, match="cheap_model"):
        platform_svc.set_project_decider_roles(db, "p1", {"grill.classify": {
            "credential_id": c.id, "cheap_model": "claude:sonnet"}})
    with pytest.raises(ValueError, match="unknown fields"):
        platform_svc.set_project_decider_roles(db, "p1", {"grill.classify": {
            "credential_id": c.id, "treshold": 0.5}})
    with pytest.raises(ValueError, match="gate_passed"):
        platform_svc.set_project_decider_roles(db, "p1", {"grill.classify": {
            "credential_id": c.id, "gate_passed": "yes"}})


def test_memory_adjudication_reads_the_memory_role_only(db, project):
    """memory's `_resolved_decider` is the memory.decide role: another job's pointer is
    never asked memory's questions, and the old pointer still serves memory."""
    from app.services import memory as memory_svc
    c = _credential(db, "cg")
    platform_svc.set_project_decider_roles(db, "p1", {"grill.classify": {"credential_id": c.id}})
    assert memory_svc._resolved_decider(db, "p1") is None
    project.decider_credential_id = c.id
    db.commit()
    r = memory_svc._resolved_decider(db, "p1")
    assert r is not None and r.source == "project" and r.credential_id == c.id


def test_stored_answer_records_calibration_and_head(db, project):
    import dataclasses
    res, d = _resolved("head-z")
    res = dataclasses.replace(res, role_config={
        "abstain_band": [0.4, 0.6], "gate_passed": True, "calibrated_head": "head-z"})
    row, _ = platform_svc.decide_stored(db, res, "grill.classify", {"b": 1, "a": 2}, [])
    db.commit()
    assert row.head == "head-z" and row.calibration["gate_passed"] is True
    # key order does not change the state hash
    _, reused = platform_svc.decide_stored(db, res, "grill.classify", {"a": 2, "b": 1}, [])
    assert reused and d.calls == 1


def test_decider_roles_read_route(client, auth):
    r = client.get("/api/platform/credentials/decider-roles?project_id=core", headers=auth)
    assert r.status_code == 200, r.text
    roles = {x["role"]: x for x in r.json()["roles"]}
    assert set(roles) == set(JOBS)
    for x in roles.values():
        assert x["source"] == "none" and x["head"] == "" and x["gate_passed"] is False


def test_decider_roles_route_lists_tier_scorers_for_tier_only(client, auth, db):
    from app.models import TierScorer
    db.add(TierScorer(name="tier-scorer-20261130-ab12cd34", s0={"pass": True, "metrics": {"auc": 0.746}}))
    db.add(TierScorer(name="tier-scorer-20261101-00ff00ff", s0={"pass": False, "metrics": {"auc": 0.6}}))
    db.commit()
    r = client.get("/api/platform/credentials/decider-roles?project_id=core", headers=auth)
    assert r.status_code == 200, r.text
    sc = r.json()["scorers"]
    assert set(sc) == {"delegation.tier"}
    by = {s["name"]: s for s in sc["delegation.tier"]}
    assert by["tier-scorer-20261130-ab12cd34"]["auc"] == 0.746
    assert by["tier-scorer-20261130-ab12cd34"]["gate_passed"] is True
    assert by["tier-scorer-20261101-00ff00ff"]["gate_passed"] is False
