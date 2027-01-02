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


def test_a_stored_beta_choice_is_what_the_three_surfaces_publish(client, auth):
    """Fleet and the CLI install the channel the Updates page stored.

    Sabotage: leave `instance_update.box_channel` returning Stable and `/health`,
    `get_context` and `initialize` stay stable after the PATCH.
    """
    saved = client.patch(
        "/api/platform/update-channel", headers=auth, json={"channel": "beta"})
    assert saved.status_code == 200, saved.text
    assert box_channel() == "beta"
    assert published_box_channel() == "beta"
    key = _key(client, auth)
    assert client.get("/health").json()["release_channel"] == "beta"
    assert _mcp(client, key, "get_context", {})["release_channel"] == "beta"
    assert _initialize(client, key)["serverInfo"]["release_channel"] == "beta"


def test_a_hosted_box_refuses_a_channel_change(client, auth, monkeypatch):
    """GRPH-2638: the operator updates a hosted box, so no tenant flips every user to Beta.

    Sabotage: drop the hosted check and the platform admin's PATCH stores Beta.
    """
    from app.config import settings
    from app.services import quotas

    monkeypatch.setattr(settings, "hosted_mode", True)
    # Even a platform admin: the channel is the deploy's, not a Settings choice.
    monkeypatch.setattr(quotas, "is_platform_admin", lambda user: True)
    r = client.patch("/api/platform/update-channel", headers=auth, json={"channel": "beta"})
    assert r.status_code == 403, r.text
    assert r.json()["rule_id"] == "release.hosted_channel"
    assert r.json()["detail"] == "hosted instances are updated by the operator"
    assert box_channel() == CHANNEL_STABLE
    assert client.get("/health").json()["release_channel"] == "stable"


def test_a_self_host_member_who_is_not_box_admin_cannot_change_the_channel(client, auth):
    """Any user may sign up on a self-host; the channel is the box admin's choice."""
    r = client.post("/api/auth/register", json={
        "name": "Member", "email": "member@example.com", "handle": "member",
        "password": "s3cure-pass", "accept_license": True})
    assert r.status_code == 201, r.text
    token = client.post("/api/auth/login", json={
        "email": "member@example.com", "password": "s3cure-pass"}).json()["access_token"]
    member = {"Authorization": f"Bearer {token}"}
    r = client.patch("/api/platform/update-channel", headers=member, json={"channel": "beta"})
    assert r.status_code == 403, r.text
    assert r.json()["rule_id"] == "release.channel_needs_box_admin"
    assert r.json()["detail"] == "only a box admin can change the release channel"
    assert box_channel() == CHANNEL_STABLE
    # The operator still can.
    ok = client.patch("/api/platform/update-channel", headers=auth, json={"channel": "beta"})
    assert ok.status_code == 200, ok.text


def _member_headers(client):
    r = client.post("/api/auth/register", json={
        "name": "Member", "email": "member@example.com", "handle": "member",
        "password": "s3cure-pass", "accept_license": True})
    assert r.status_code == 201, r.text
    token = client.post("/api/auth/login", json={
        "email": "member@example.com", "password": "s3cure-pass"}).json()["access_token"]
    return {"Authorization": f"Bearer {token}"}


def test_a_non_box_admin_cannot_start_an_install(client, auth, monkeypatch):
    """GRPH-3360. Sabotage: drop the check from `update_apply` and the installer runs."""
    from app.services import instance_update

    called = []
    monkeypatch.setattr(instance_update, "apply", lambda *a, **k: called.append(1) or {"ok": True})
    member = _member_headers(client)
    r = client.post("/api/platform/update-apply", headers=member, json={"tag": "2026.10.1"})
    assert r.status_code == 403, r.text
    assert r.json()["rule_id"] == "release.install_needs_box_admin"
    assert called == []
    ok = client.post("/api/platform/update-apply", headers=auth, json={"tag": "2026.10.1"})
    assert ok.status_code == 202, ok.text
    assert called == [1]


def test_a_non_box_admin_cannot_change_auto_update_and_state_is_not_read(client, auth, monkeypatch):
    from app.services import auto_update

    def boom():
        raise AssertionError("box state read before the role check")

    monkeypatch.setattr(auto_update, "unavailable_reason", boom)
    member = _member_headers(client)
    r = client.patch("/api/platform/auto-update", headers=member, json={"enabled": True})
    assert r.status_code == 403, r.text
    assert r.json()["rule_id"] == "release.install_needs_box_admin"
    monkeypatch.undo()
    ok = client.patch("/api/platform/auto-update", headers=auth, json={"timezone": "UTC"})
    assert ok.status_code == 200, ok.text


def test_update_check_tells_a_member_they_cannot_install(client, auth, monkeypatch):
    """The page reads can_install. Sabotage: drop it from update_check and a
    member still sees Install enabled. The cache is per channel, so a box
    admin's earlier check must not leak can_install true to the next caller."""
    from app.services import instance_update as svc

    monkeypatch.setattr(
        svc, "fetch_latest",
        lambda: {"tag": "2026.10.1", "url": "https://example/2026.10.1"},
    )
    monkeypatch.setattr(svc, "fetch_tag", lambda tag: None)
    monkeypatch.setattr(svc, "fetch_contract_api", lambda tag: None)
    monkeypatch.setattr(svc, "fetch_release_list", lambda: [])
    monkeypatch.setattr(
        svc, "running",
        lambda: {"version": "2026.09.1", "git_sha": "d596e57"},
    )
    svc._cache.update(at=0.0, payload=None, channel="", cuts=False)
    admin = client.get("/api/platform/update-check", headers=auth)
    assert admin.status_code == 200, admin.text
    assert admin.json()["can_install"] is True
    member = _member_headers(client)
    got = client.get("/api/platform/update-check", headers=member)
    assert got.status_code == 200, got.text
    assert got.json()["can_install"] is False
    auto_admin = client.get("/api/platform/auto-update", headers=auth)
    assert auto_admin.status_code == 200, auto_admin.text
    assert auto_admin.json()["can_install"] is True
    auto_member = client.get("/api/platform/auto-update", headers=member)
    assert auto_member.status_code == 200, auto_member.text
    assert auto_member.json()["can_install"] is False
