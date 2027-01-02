"""GRPH-3117: the supervisor records what it launched on a seat, and the agent record names it.

A review child that registers without repeating its model used to leave a sign-off reading
`tier undeclared, model undeclared` for a seat `gbfleet` had started on a named model.

Sabotage: drop the `seat.launched` overlay in `register_agent` and the two "names the model"
tests fail; make `_key_minted_seat` return True and the "another key" test fails.
"""
import pytest
from tests.test_fleet_adversarial_gate import PROBE_SHA
from tests.test_fleet_observations import _item, _ok, _project, _setup_key

LAUNCHED = {"vendor": "anthropic", "model": "opus", "tier": "frontier"}


def _launch(client, key, code, **launched):
    return client.post("/api/fleet/seat-launches",
                       json={"enrolment_code": code, **launched}, headers={"X-API-Key": key})


@pytest.fixture()
def wave(client, auth):
    """A project, the supervisor's key and agent, and a way to mint review-only seats on it."""
    proj, hand, planner = _project(client, auth)
    setup, _kid = _setup_key(client, auth, proj)
    sup = _ok(client, setup, "register_agent", {"label": "until", "role_hint": "planner"})

    def mint():
        return _ok(client, setup, "mint_enrolment", {
            "agent_id": sup["agent_id"], "role": "worker", "wave": "wave-1",
            "review_only": True})["enrolment_code"]

    return {"proj": proj, "hand": hand, "planner": planner, "setup": setup, "mint": mint}


def _caps(client, key, agent_id):
    roster = _ok(client, key, "fleet_status", {"view": "full"})["agents"]
    return next(a for a in roster if a["id"] == agent_id)["capabilities"]


def test_the_agent_record_and_the_sign_off_name_the_model_the_child_never_said(client, wave):
    setup, hand = wave["setup"], wave["hand"]
    builder, item = _item(client, hand)
    _ok(client, hand, "claim_next", {"agent_id": builder["agent_id"]})
    _ok(client, hand, "update_item",
        {"id": item, "status": "review", "agent_id": builder["agent_id"]})

    code = wave["mint"]()
    assert _launch(client, setup, code, **LAUNCHED).status_code == 200
    kid = _ok(client, setup, "register_agent", {"enrolment_code": code, "label": "r"})
    assert _caps(client, setup, kid["agent_id"]) == LAUNCHED

    out = _ok(client, setup, "sign_off", {
        "id": item, "agent_id": kid["agent_id"], "commit": PROBE_SHA,
        "waive": {"commit_is_not_the_base": "built inline by this test"}})
    said = str(out["evidence"])
    assert "tier frontier, vendor anthropic, model opus" in said, said
    assert _ok(client, hand, "get_item_details", {"id": item})["reviewer"] == {
        "tier": "frontier", "vendor": "anthropic", "model": "opus"}


def test_the_record_outranks_the_child_and_keeps_what_it_did_not_say(client, wave):
    code = wave["mint"]()
    _launch(client, wave["setup"], code, **LAUNCHED)
    kid = _ok(client, wave["setup"], "register_agent", {
        "enrolment_code": code,
        "capabilities": {"model": "fable", "tier": "s", "instance": "x"}})
    assert _caps(client, wave["setup"], kid["agent_id"]) == {**LAUNCHED, "instance": "x"}


def test_a_seat_with_no_known_model_still_reads_undeclared(client, wave):
    from app.db import SessionLocal
    from app.services import fleet as fleet_svc

    code = wave["mint"]()
    got = _launch(client, wave["setup"], code, vendor="anthropic", model="", tier="undeclared")
    assert got.json()["launched"] == {"vendor": "anthropic"}
    named = _ok(client, wave["setup"], "register_agent", {"enrolment_code": code})
    unsaid = _ok(client, wave["setup"], "register_agent", {"enrolment_code": wave["mint"]()})
    with SessionLocal() as db:
        assert fleet_svc.declared_capabilities(db, named["agent_id"]) == {
            "tier": "undeclared", "vendor": "anthropic", "model": "undeclared"}
        assert set(fleet_svc.declared_capabilities(db, unsaid["agent_id"]).values()) == {
            "undeclared"}


def test_only_the_minters_key_may_record_a_launch(client, wave):
    """Another key of the same user, and a planner key of the seat's own WAVE, are not the
    minter. Both get what an unknown code gets, and nothing is stored."""
    code = wave["mint"]()
    unknown = _launch(client, wave["setup"], "WORKER-NOSUCH", **LAUNCHED)
    assert unknown.status_code == 404
    for other in (wave["hand"], wave["planner"]):
        got = _launch(client, other, code, vendor="x", model="planted", tier="s")
        assert (got.status_code, got.json()) == (404, unknown.json())
    kid = _ok(client, wave["setup"], "register_agent", {"enrolment_code": code})
    assert _caps(client, wave["setup"], kid["agent_id"]) == {}


def test_a_host_only_post_keeps_a_model_already_recorded(client, wave):
    """GRPH-3348: a literal-command launch posts only the host. That fills the machine
    in and leaves the vendor, model, tier and effort the minter already stored."""
    code = wave["mint"]()
    assert _launch(client, wave["setup"], code, **LAUNCHED, effort="high").status_code == 200
    got = _launch(client, wave["setup"], code, host="box-9")
    assert got.status_code == 200
    assert got.json()["launched"] == {**LAUNCHED, "effort": "high", "host": "box-9"}
    again = _launch(client, wave["setup"], code, host="box-10")
    assert again.json()["launched"] == {**LAUNCHED, "effort": "high", "host": "box-10"}
    # An empty body is not a way to clear the record.
    empty = _launch(client, wave["setup"], code)
    assert empty.json()["launched"] == {**LAUNCHED, "effort": "high", "host": "box-10"}
    kid = _ok(client, wave["setup"], "register_agent", {"enrolment_code": code})
    assert _caps(client, wave["setup"], kid["agent_id"]) == {
        **LAUNCHED, "effort": "high", "host": "box-10"}


def test_a_failover_replaces_the_record_and_registration_closes_it(client, wave):
    code = wave["mint"]()
    _launch(client, wave["setup"], code, **LAUNCHED, effort="high")
    second = {"vendor": "xai", "model": "grok-4.7", "tier": "frontier"}
    assert _launch(client, wave["setup"], code, **second).status_code == 200
    kid = _ok(client, wave["setup"], "register_agent", {"enrolment_code": code})
    assert _launch(client, wave["setup"], code, **LAUNCHED).status_code == 409
    assert _caps(client, wave["setup"], kid["agent_id"]) == second


def test_the_host_the_child_never_said_is_stored_and_outlives_its_run(client, wave):
    """GRPH-3348: the launching program records its machine, so a child that registers without
    a host still has one — and it stays readable after the child stops, not only while live."""
    from app.services import projects as proj_svc

    code = wave["mint"]()
    assert _launch(client, wave["setup"], code, host="box-9").status_code == 200
    # The child says nothing about its host, and labels itself with a worktree, not a machine.
    kid = _ok(client, wave["setup"], "register_agent", {
        "enrolment_code": code, "label": "qwen4-max @ line-86 GRPH-3344"})
    caps = _caps(client, wave["setup"], kid["agent_id"])
    assert caps["host"] == "box-9"
    # The recorded host wins over the worktree-shaped label, on the server's grouping rule.
    assert proj_svc.outpost_host(caps.get("host"), "qwen4-max @ line-86 GRPH-3344") == "box-9"
    # A later roster read (the child may since have gone offline) still names the host: it is
    # stored on the agent row, not derived from a live claim.
    assert _caps(client, wave["setup"], kid["agent_id"])["host"] == "box-9"


def test_a_launch_with_no_host_leaves_the_child_unspecified_not_guessed(client, wave):
    """GRPH-3348: a worktree name in the label is not a host. With no recorded host the agent
    reads as unspecified, never as the checkout it ran in."""
    from app.services import projects as proj_svc

    code = wave["mint"]()
    assert _launch(client, wave["setup"], code, vendor="anthropic").status_code == 200
    kid = _ok(client, wave["setup"], "register_agent", {
        "enrolment_code": code, "label": "qwen4-max @ line-86 GRPH-3344"})
    caps = _caps(client, wave["setup"], kid["agent_id"])
    assert "host" not in caps
    assert proj_svc.outpost_host(caps.get("host"), "qwen4-max @ line-86 GRPH-3344") == ""


def test_a_seat_a_person_issued_takes_the_record_from_their_planner_key_only(client, auth, wave):
    made = client.post("/api/fleet/seats", headers=auth, json={
        "project_id": wave["proj"], "roles": ["worker"], "wave": "wave-1"})
    assert made.status_code == 201, made.text
    code = made.json()["seats"][0]["code"]
    worker = client.post("/api/fleet/keys", headers=auth, json={
        "project_id": wave["proj"], "role": "worker", "wave": "wave-1"}).json()["plaintext"]
    assert _launch(client, worker, code, **LAUNCHED).status_code == 404
    assert _launch(client, wave["setup"], code, **LAUNCHED).status_code == 200
