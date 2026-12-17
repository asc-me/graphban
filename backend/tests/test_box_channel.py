"""GRPH-2625 — the box publishes the channel gban and gbfleet install for.

Default is Stable, which is the product default until the Updates setting stores a
choice (GRPH-2624), not an unread field. The three surfaces call
`fleet.published_box_channel` at request time: a hardcoded ``stable`` fails the
monkeypatch test.
"""
import json

from app.services.fleet import published_box_channel
from app.services.instance_update import CHANNEL_STABLE, box_channel


def _mcp(client, key, name, args):
    response = client.post(
        "/api/mcp",
        json={"jsonrpc": "2.0", "id": 1, "method": "tools/call",
              "params": {"name": name, "arguments": args}},
        headers={"X-API-Key": key},
    )
    return json.loads(response.json()["result"]["content"][0]["text"])


def _key(client, auth):
    return client.post(
        "/api/api-keys", json={"name": "channel"}, headers=auth,
    ).json()["plaintext"]


def _initialize(client, key):
    return client.post(
        "/api/mcp",
        json={"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {}},
        headers={"X-API-Key": key},
    ).json()["result"]


def test_an_unset_box_publishes_stable(client, auth):
    assert box_channel() == CHANNEL_STABLE
    assert published_box_channel() == "stable"
    key = _key(client, auth)
    assert client.get("/health").json()["release_channel"] == "stable"
    assert _mcp(client, key, "get_context", {})["release_channel"] == "stable"
    assert _initialize(client, key)["serverInfo"]["release_channel"] == "stable"


def test_the_three_surfaces_call_published_box_channel(client, auth, monkeypatch):
    """The call, not a string in the handler. Drop the call and this stays ``stable``."""
    monkeypatch.setattr("app.services.fleet.published_box_channel", lambda: "beta")
    key = _key(client, auth)
    assert client.get("/health").json()["release_channel"] == "beta"
    assert _mcp(client, key, "get_context", {})["release_channel"] == "beta"
    assert _initialize(client, key)["serverInfo"]["release_channel"] == "beta"


def test_a_choice_that_is_neither_channel_is_published_as_unknown(monkeypatch):
    monkeypatch.setattr("app.services.instance_update.box_channel", lambda: "nope")
    assert published_box_channel() == "unknown"
