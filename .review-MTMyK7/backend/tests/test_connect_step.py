"""Quick-start step ③ and the `last_used` signal behind it (GRPH-1362)."""
import pytest
import sqlalchemy as sa

from app.security import apikey as apikey_mod


def _mint(client, auth, project_id, origin="quickstart"):
    # start.sh / graphban init mint with origin omitted (NULL). Sending origin=None
    # is the same row; omitting the field matches that mint.
    body = {"name": "alex-mbp", "project_id": project_id}
    if origin is not None:
        body["origin"] = origin
    r = client.post("/api/api-keys", json=body, headers=auth)
    assert r.status_code == 201, r.text
    return r.json()


def _proj(client, auth, name):
    return client.post("/api/projects", json={"name": name}, headers=auth).json()["id"]


def _connect(client, auth, pid):
    steps = client.get(f"/api/projects/{pid}/setup", headers=auth).json()["steps"]
    return next(s for s in steps if s["name"] == "Connect your agent")


def _call(client, plaintext):
    return client.post("/api/mcp", json={"jsonrpc": "2.0", "id": 1, "method": "tools/call",
        "params": {"name": "get_context", "arguments": {}}}, headers={"X-API-Key": plaintext})


def _last_used(key_id):
    from app.db import SessionLocal
    from app.models import ApiKey
    db = SessionLocal()
    try:
        return db.get(ApiKey, key_id).last_used
    finally:
        db.close()


def test_pending_until_the_first_call_then_done_with_evidence(client, auth):
    pid = _proj(client, auth, "ConnA")
    key = _mint(client, auth, pid)
    assert _connect(client, auth, pid)["status"] == "pending"
    assert _call(client, key["plaintext"]).status_code == 200
    step = _connect(client, auth, pid)
    assert step["status"] == "done" and step["proof"] == "first_call"
    assert "alex-mbp" in step["detail"]
    assert step["last_call"].startswith(_last_used(key["id"]).isoformat()[:19])  # GRPH-1545 staleness bound


def test_first_call_stamps_immediately_later_calls_are_throttled(client, auth):
    pid = _proj(client, auth, "ConnB")
    key = _mint(client, auth, pid)
    assert _last_used(key["id"]) is None
    _call(client, key["plaintext"])
    first = _last_used(key["id"])
    assert first is not None
    _call(client, key["plaintext"])
    assert _last_used(key["id"]) == first  # inside the minute: no second write
    apikey_mod._last_stamped[key["id"]] -= apikey_mod.LAST_USED_THROTTLE_SECONDS + 1
    _call(client, key["plaintext"])
    assert _last_used(key["id"]) > first


def test_revoked_key_with_a_call_does_not_tick(client, auth):
    pid = _proj(client, auth, "ConnC")
    key = _mint(client, auth, pid)
    _call(client, key["plaintext"])
    assert _connect(client, auth, pid)["status"] == "done"
    client.delete(f"/api/api-keys/{key['id']}", headers=auth)
    assert _connect(client, auth, pid)["status"] == "pending"


def test_inactive_key_row_leaves_it_unticked(client, auth):
    # Sabotage fixture: the key HAS a last_used but its row is inactive.
    from app.db import SessionLocal
    from app.models import ApiKey
    pid = _proj(client, auth, "ConnD")
    key = _mint(client, auth, pid)
    _call(client, key["plaintext"])
    db = SessionLocal()
    try:
        db.execute(sa.update(ApiKey).where(ApiKey.id == key["id"]).values(revoked=True))
        db.commit()
    finally:
        db.close()
    assert _connect(client, auth, pid)["status"] == "pending"


@pytest.mark.parametrize("origin", ["quickstart", "gban_setup", "web", "fleet", None])
def test_a_used_live_key_of_any_origin_ticks_it_with_a_last_call(client, auth, origin):
    # None is start.sh / graphban init: bootstrap.generate_api_key omits origin.
    # A filter that drops NULL would still pass the four named origins.
    pid = _proj(client, auth, f"ConnO-{origin or 'null'}")
    key = _mint(client, auth, pid, origin=origin)
    assert key["origin"] == origin
    _call(client, key["plaintext"])
    step = _connect(client, auth, pid)
    assert step["status"] == "done" and step["proof"] == "first_call"
    assert step["last_call"]  # step ④ reads this to say the agent is working


def test_another_project_never_ticks_it(client, auth):
    pid = _proj(client, auth, "ConnE")
    other = _proj(client, auth, "ConnF")
    elsewhere = _mint(client, auth, other)
    _call(client, elsewhere["plaintext"])
    assert _connect(client, auth, pid)["status"] == "pending"


def test_agent_view_leaves_the_connect_step_to_the_dialog(client, auth):
    pid = _proj(client, auth, "ConnG")
    key = _mint(client, auth, pid)
    r = client.post("/api/mcp", json={"jsonrpc": "2.0", "id": 1, "method": "tools/call",
        "params": {"name": "setup_project", "arguments": {}}}, headers={"X-API-Key": key["plaintext"]})
    assert [s["step"] for s in r.json()["result"]["structuredContent"]["steps"]] == [1, 2, 3, 4, 6]
