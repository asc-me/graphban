"""GRPH-3068, P148 Discovery: the OAuth challenge on `POST /api/mcp` and the metadata documents.

Acceptance:
- An unauthenticated MCP request at an HTTPS sign-in address returns 401 with a
  `WWW-Authenticate` header naming the resource metadata.
- A forged host header does not change any address in the metadata.
- After an admin changes the sign-in address, the metadata uses the new address.
- An unauthenticated MCP request over plain HTTP returns the 401 it returns today, with no
  `WWW-Authenticate` metadata address.
- An idled-out API key still returns `revoked_act: idle`.
"""
from datetime import timedelta

import pytest

from app.config import settings
from app.db import SessionLocal
from app.models import ApiKey, McpSignin, TlsAuthority, TlsCustom, TlsName, utcnow
from app.services import mcp_signin, tls_ca, tls_names

HTTPS = {"X-Forwarded-Proto": "https"}
RPC = {"jsonrpc": "2.0", "id": 1, "method": "tools/list", "params": {}}
PRM = "/.well-known/oauth-protected-resource/api/mcp"
AS = "/.well-known/oauth-authorization-server"


@pytest.fixture(autouse=True)
def clean_box(client, monkeypatch):
    monkeypatch.setattr(tls_names, "interface_addresses", lambda: ["100.101.102.103"])
    monkeypatch.setattr(tls_names.socket, "gethostname", lambda: "ubuntu-srv")
    with SessionLocal() as db:
        for model in (McpSignin, TlsAuthority, TlsName, TlsCustom):
            db.query(model).delete()
        db.commit()
    yield
    with SessionLocal() as db:
        db.query(McpSignin).delete()
        db.commit()


def _choose(client, auth, address):
    return client.put("/api/https/signin", json={"address": address}, headers=auth)


def test_unauthenticated_mcp_at_https_signin_address_names_the_resource_metadata(client, auth):
    assert _choose(client, auth, "https://box.example:8443").status_code == 200

    r = client.post("/api/mcp", json=RPC, headers=HTTPS)
    assert r.status_code == 401
    challenge = r.headers["www-authenticate"]
    assert challenge.startswith("Bearer ")
    assert f'resource_metadata="https://box.example:8443{PRM}"' in challenge
    assert 'scope="mcp:read mcp:write"' in challenge
    assert r.json() == {"detail": "invalid api key"}  # the body is the one it was


def test_metadata_documents_are_built_from_the_signin_address(client, auth):
    _choose(client, auth, "https://box.example:8443/")
    prm = client.get(PRM, headers=HTTPS)
    assert prm.status_code == 200
    assert prm.json()["resource"] == "https://box.example:8443/api/mcp"
    assert prm.json()["authorization_servers"] == ["https://box.example:8443"]
    assert client.get("/.well-known/oauth-protected-resource", headers=HTTPS).json() == prm.json()

    meta = client.get(AS, headers=HTTPS).json()
    assert meta["issuer"] == "https://box.example:8443"
    assert meta["authorization_endpoint"] == "https://box.example:8443/api/oauth/authorize"
    assert meta["token_endpoint"] == "https://box.example:8443/api/oauth/token"
    assert meta["code_challenge_methods_supported"] == ["S256"]
    assert meta["response_types_supported"] == ["code"]
    assert client.get("/.well-known/openid-configuration", headers=HTTPS).json() == meta


def test_a_forged_host_header_changes_no_address(client, auth):
    _choose(client, auth, "https://box.example:8443")
    forged = {**HTTPS, "Host": "evil.example", "X-Forwarded-Host": "evil.example"}
    bodies = [client.get(PRM, headers=forged).text, client.get(AS, headers=forged).text,
              client.post("/api/mcp", json=RPC, headers=forged).headers["www-authenticate"]]
    for text in bodies:
        assert "evil.example" not in text
        assert "box.example:8443" in text


def test_changing_the_signin_address_changes_the_metadata(client, auth):
    _choose(client, auth, "https://box.example:8443")
    assert client.get(PRM, headers=HTTPS).json()["resource"] == "https://box.example:8443/api/mcp"

    r = _choose(client, auth, "https://graphban.lan")
    assert r.status_code == 200
    assert r.json()["signin"]["address"] == "https://graphban.lan"
    assert client.get(PRM, headers=HTTPS).json()["resource"] == "https://graphban.lan/api/mcp"
    assert client.get(AS, headers=HTTPS).json()["issuer"] == "https://graphban.lan"
    assert "https://graphban.lan" + PRM in client.post(
        "/api/mcp", json=RPC, headers=HTTPS).headers["www-authenticate"]


def test_unauthenticated_mcp_over_plain_http_gets_todays_401(client, auth):
    _choose(client, auth, "https://box.example:8443")
    for headers in ({}, {"X-Forwarded-Proto": "http"}):
        r = client.post("/api/mcp", json=RPC, headers=headers)
        assert r.status_code == 401
        assert "www-authenticate" not in r.headers
        assert r.json() == {"detail": "invalid api key"}
        assert client.get(PRM, headers=headers).status_code == 404


def test_an_invalid_api_key_keeps_its_401_even_over_https(client, auth):
    _choose(client, auth, "https://box.example:8443")
    # Anything in X-API-Key, or a Bearer value shaped like a key, is an API key attempt: it
    # keeps today's answer. (A Bearer that is not key-shaped is what a signed-in client sends.)
    for headers in ({"X-API-Key": "nope"}, {"Authorization": "Bearer gb_sk_nope"}):
        r = client.post("/api/mcp", json=RPC, headers={**HTTPS, **headers})
        assert r.status_code == 401
        assert "www-authenticate" not in r.headers
        assert r.json() == {"detail": "invalid api key"}


def test_an_idled_out_key_still_says_revoked_act_idle(client):
    r = client.post("/api/auth/login", json={"email": "alex@ascme-labs.com", "password": "graphban",
                                             "machine_id": "gbm_disc", "label": "disc-box"})
    tok = {"Authorization": f"Bearer {r.json()['access_token']}"}
    key = client.post("/api/api-keys", json={"name": "drain", "origin": "gban_setup",
                                             "project_id": "core"}, headers=tok).json()
    client.put("/api/https/signin", json={"address": "https://box.example:8443"}, headers=tok)
    with SessionLocal() as db:
        db.query(ApiKey).filter(ApiKey.id == key["id"]).update(
            {"last_used": utcnow() - timedelta(hours=25)})
        db.commit()
    r = client.post("/api/mcp", json=RPC, headers={**HTTPS, "X-API-Key": key["plaintext"]})
    assert r.status_code == 401
    assert r.json()["detail"]["revoked_act"] == "idle"
    assert "www-authenticate" not in r.headers


def test_no_https_address_means_sign_in_is_off_and_says_why(client, auth):
    with SessionLocal() as db:
        db.query(TlsAuthority).delete()
        db.commit()
        state = mcp_signin.state(db)
    assert state["enabled"] is False and state["address"] is None
    assert "HTTPS" in state["reason"]
    r = client.post("/api/mcp", json=RPC, headers=HTTPS)
    assert r.status_code == 401 and "www-authenticate" not in r.headers
    assert client.get(PRM, headers=HTTPS).status_code == 404


def test_the_starting_value_is_the_https_address_the_box_reports(client, auth, monkeypatch):
    monkeypatch.setattr(settings, "web_https_port", 9443)
    with SessionLocal() as db:
        tls_names.seed_auto_names(db)
        tls_ca.ensure_ca(db)
        reported = tls_ca.status(db)["https_url"]
    signin = client.get("/api/https", headers=auth).json()["signin"]
    assert signin["chosen"] == ""
    assert signin["address"] == reported == signin["reported"]
    assert client.get(PRM, headers=HTTPS).json()["resource"] == f"{reported}/api/mcp"

    # Clearing a chosen address goes back to the reported one.
    _choose(client, auth, "https://graphban.lan")
    assert _choose(client, auth, "").json()["signin"]["address"] == reported


@pytest.mark.parametrize("bad", ["http://box.example", "box.example", "https://box.example/api/mcp",
                                 "https://box.example/?x=1", "https://u:p@box.example", "https://"])
def test_a_signin_address_that_is_not_an_https_origin_is_refused(client, auth, bad):
    assert _choose(client, auth, bad).status_code == 422
