"""`fleet_status(view="roster")` never builds the measured matrix (GRPH-2301).

Found on the box: a drain's worker-sizing poll timed out at 45s while `/health` answered in
0.14s, and the drain exited `roster_unreadable`. The reply was ~382KB, ~371KB of it
`measured`, against 2 live agents. `lean` and `live` trimmed agent fields only AFTER the
whole payload was built, so they paid for the matrix too. `roster` skips it at the source.
"""
import pytest

from app.services import delegation as delegation_svc
from app.services import fleet as fleet_svc

_MATRIX_KEYS = ("measured", "routing_guidance", "probe_suggestions")


@pytest.fixture()
def proj(client, auth):
    return client.post("/api/projects", json={"name": "RosterView"}, headers=auth).json()["id"]


@pytest.fixture()
def key(client, auth, proj):
    return client.post("/api/api-keys", json={"name": "sup", "project_id": proj,
                                              "scopes": ["read", "write", "gate"]},
                       headers=auth).json()["plaintext"]


def _status(client, key, **arguments):
    r = client.post("/api/mcp", json={
        "jsonrpc": "2.0", "id": 1, "method": "tools/call",
        "params": {"name": "fleet_status", "arguments": arguments}},
        headers={"X-API-Key": key})
    body = r.json()
    assert "error" not in body and not body["result"].get("isError"), body
    return body["result"]["structuredContent"]


def test_the_roster_view_never_calls_measured(client, key, monkeypatch):
    """The acceptance test. A roster read that touched the matrix would raise here."""
    calls = []

    def boom(*a, **kw):
        calls.append(a)
        raise AssertionError("view=roster computed the measured matrix")

    monkeypatch.setattr(delegation_svc, "measured", boom)
    monkeypatch.setattr(delegation_svc, "probe_suggestions", boom)

    status = _status(client, key, view="roster")

    assert calls == []
    for k in _MATRIX_KEYS:
        assert k not in status, f"view=roster carried {k}: absent, never an empty stand-in"
    assert status["view"] == "roster"
    for k in ("agents", "online", "total", "by_role", "presence_ttl_seconds",
              "heartbeat_interval_seconds", "held", "review_holds", "tier_map"):
        assert k in status, f"view=roster dropped {k}, which is roster, not matrix"


@pytest.mark.parametrize("view", [None, "lean", "live", "full"])
def test_every_other_view_still_carries_the_matrix(client, key, monkeypatch, view):
    """The preferences read at drain start and the Harness page read these unchanged."""
    seen = []
    real = delegation_svc.measured

    def spy(*a, **kw):
        seen.append(a)
        return real(*a, **kw)

    monkeypatch.setattr(delegation_svc, "measured", spy)
    status = _status(client, key, **({"view": view} if view else {}))

    assert len(seen) == 1
    for k in _MATRIX_KEYS:
        assert k in status, f"view={view} lost {k}"


def test_the_service_flag_is_off_by_default():
    """`roster_only` is opt-in: a caller that never names it gets the matrix, as before."""
    import inspect

    sig = inspect.signature(fleet_svc.fleet_status)
    assert sig.parameters["roster_only"].default is False


def test_roster_view_narrows_like_lean():
    payload = {"agents": [
        {"id": "A1", "state": "working", "label": "x", "holdings": []},
        {"id": "A2", "state": "offline", "retired": True, "holdings": []},
    ]}
    got = fleet_svc.roster_view(payload, "roster")
    assert [a["id"] for a in got["agents"]] == ["A1"]
    assert "label" not in got["agents"][0]
    assert got["view"] == "roster"
