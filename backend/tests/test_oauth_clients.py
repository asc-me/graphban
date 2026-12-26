"""GRPH-3069, P148 Client registration: metadata documents, dynamic registration, redirects.

Acceptance:
- A valid metadata document address is accepted as a client without registering first.
- A metadata address that resolves to a private or loopback address is refused without a
  request being sent to it.
- A document whose `client_id` differs from its address is refused.
- A dynamic registration request returns a client that the sign-in endpoint accepts.
- With metadata documents turned off, the server metadata advertises dynamic registration only.
- A dynamically registered client that nobody approved is refused after one day.
- A redirect address that was not registered is refused.
"""
import json
from datetime import timedelta

import pytest

from app.db import SessionLocal
from app.models import McpSignin, OAuthClient, utcnow
from app.services import oauth_clients, ratelimit

HTTPS = {"X-Forwarded-Proto": "https"}
AS = "/.well-known/oauth-authorization-server"
DOC_URL = "https://client.example/oauth/client.json"
REDIRECT = "https://client.example/callback"


@pytest.fixture(autouse=True)
def clean(client, auth, monkeypatch):
    with SessionLocal() as db:
        db.query(OAuthClient).delete()
        db.query(McpSignin).delete()
        db.commit()
    assert client.put("/api/https/signin", json={"address": "https://box.example:8443"},
                      headers=auth).status_code == 200
    monkeypatch.setattr(ratelimit, "allow", lambda key, limit, window=60: True)
    yield
    with SessionLocal() as db:
        db.query(OAuthClient).delete()
        db.query(McpSignin).delete()
        db.commit()


@pytest.fixture
def web(monkeypatch):
    """A fake internet: `dns` maps names to addresses, `pages` maps addresses to (status,
    body); `sent` records every request that reached `_http_get`."""
    state = {"dns": {"client.example": ["93.184.216.34"]}, "pages": {}, "sent": []}

    def resolve(host, port):
        if host not in state["dns"]:
            raise OSError("no such name")
        return state["dns"][host]

    def get(url, *, host, ip, port):
        state["sent"].append((url, host, ip, port))
        status, body = state["pages"].get(url, (404, b""))
        return status, "application/json", body if isinstance(body, bytes) else json.dumps(body).encode()

    monkeypatch.setattr(oauth_clients, "_resolve", resolve)
    monkeypatch.setattr(oauth_clients, "_http_get", get)
    return state


def _doc(**over):
    doc = {"client_id": DOC_URL, "client_name": "OpenCode", "redirect_uris": [REDIRECT],
           "token_endpoint_auth_method": "none"}
    doc.update(over)
    return doc


def _signin(client_id, redirect_uri=REDIRECT):
    with SessionLocal() as db:
        return oauth_clients.client_for_signin(db, client_id, redirect_uri)


def test_a_valid_metadata_document_address_is_accepted_without_registering(web):
    web["pages"][DOC_URL] = (200, _doc())
    row = _signin(DOC_URL)
    assert row.kind == "metadata" and row.client_name == "OpenCode"
    assert web["sent"] == [(DOC_URL, "client.example", "93.184.216.34", 443)]
    _signin(DOC_URL)  # cached: no second request inside the cache window
    assert len(web["sent"]) == 1


@pytest.mark.parametrize("addr", ["10.0.0.5", "127.0.0.1", "192.168.1.9", "169.254.169.254",
                                  "::1", "fd00::1", "::ffff:127.0.0.1", "0.0.0.0"])
def test_a_metadata_address_resolving_private_or_loopback_is_refused_unsent(web, addr):
    web["dns"]["client.example"] = ["93.184.216.34", addr]  # one bad answer is enough
    web["pages"][DOC_URL] = (200, _doc())
    with pytest.raises(oauth_clients.ClientRefused) as e:
        _signin(DOC_URL)
    assert web["sent"] == []
    assert "private or loopback" in e.value.reason
    assert "turn metadata documents off" in e.value.hint and "API key" in e.value.hint


def test_a_document_whose_client_id_differs_from_its_address_is_refused(web):
    web["pages"][DOC_URL] = (200, _doc(client_id="https://other.example/client.json"))
    with pytest.raises(oauth_clients.ClientRefused) as e:
        _signin(DOC_URL)
    assert "client_id is not the address" in e.value.reason
    with SessionLocal() as db:
        assert db.get(OAuthClient, DOC_URL) is None


@pytest.mark.parametrize("url,why", [
    ("http://client.example/c.json", "must be https"),
    ("https://client.example/", "must have a path"),
    ("https://u:p@client.example/c.json", "user name or password"),
    ("https://client.example/a/../c.json", "dot segment"),
])
def test_a_bad_metadata_address_is_refused_before_resolving(web, url, why):
    web["dns"].clear()
    with pytest.raises(oauth_clients.ClientRefused) as e:
        _signin(url)
    if url.startswith("http://"):
        assert "not known to the box" in e.value.reason  # not a metadata address at all
    else:
        assert why in e.value.reason
    assert web["sent"] == []


def test_a_redirect_or_oversized_document_names_the_reason(web):
    web["pages"][DOC_URL] = (302, b"")
    with pytest.raises(oauth_clients.ClientRefused) as e:
        _signin(DOC_URL)
    assert "redirect" in e.value.reason and "not followed" in e.value.reason


def test_dynamic_registration_returns_a_client_the_signin_endpoint_accepts(client):
    r = client.post("/api/oauth/register", headers=HTTPS,
                    json={"client_name": "Unbound", "redirect_uris": [REDIRECT]})
    assert r.status_code == 201, r.text
    body = r.json()
    assert body["client_id"].startswith("gbc_") and body["token_endpoint_auth_method"] == "none"
    assert "client_secret" not in body
    assert r.headers["cache-control"] == "no-store"
    row = _signin(body["client_id"])
    assert row.kind == "dynamic" and row.client_name == "Unbound"


def test_registration_refuses_bad_metadata_with_rfc7591_errors(client):
    r = client.post("/api/oauth/register", headers=HTTPS,
                    json={"redirect_uris": ["http://evil.example/cb"]})
    assert r.status_code == 400 and r.json()["error"] == "invalid_redirect_uri"
    r = client.post("/api/oauth/register", headers=HTTPS,
                    json={"redirect_uris": [REDIRECT], "token_endpoint_auth_method": "client_secret_basic"})
    assert r.status_code == 400 and r.json()["error"] == "invalid_client_metadata"
    r = client.post("/api/oauth/register", headers=HTTPS, content=b"not json")
    assert r.status_code == 400 and r.json()["error"] == "invalid_client_metadata"


def test_registration_is_https_only(client):
    assert client.post("/api/oauth/register", json={"redirect_uris": [REDIRECT]}).status_code == 404


def test_registration_is_rate_limited_by_caller_address(client, monkeypatch):
    keys = []

    def allow(key, limit, window=60):
        keys.append((key, limit))
        return len(keys) <= 2

    monkeypatch.setattr(ratelimit, "allow", allow)
    for _ in range(2):
        assert client.post("/api/oauth/register", headers=HTTPS,
                           json={"redirect_uris": [REDIRECT]}).status_code == 201
    r = client.post("/api/oauth/register", headers=HTTPS, json={"redirect_uris": [REDIRECT]})
    assert r.status_code == 429 and r.json()["error"] == "slow_down"
    assert all(k.startswith("oauth:register:ip:") for k, _ in keys)
    assert keys[0][1] == oauth_clients.REGISTER_RATE_PER_MIN


def test_with_metadata_documents_off_the_metadata_advertises_dynamic_registration_only(client, auth, web):
    on = client.get(AS, headers=HTTPS).json()
    assert on["client_id_metadata_document_supported"] is True
    assert on["registration_endpoint"] == "https://box.example:8443/api/oauth/register"

    r = client.put("/api/oauth/metadata-documents", json={"on": False}, headers=auth)
    assert r.status_code == 200 and r.json() == {"metadata_documents": False}
    off = client.get(AS, headers=HTTPS).json()
    assert "client_id_metadata_document_supported" not in off
    assert off["registration_endpoint"] == "https://box.example:8443/api/oauth/register"
    assert client.get("/api/oauth/metadata-documents", headers=auth).json() == {"metadata_documents": False}

    web["pages"][DOC_URL] = (200, _doc())
    with pytest.raises(oauth_clients.ClientRefused) as e:
        _signin(DOC_URL)
    assert "turned off" in e.value.reason
    assert web["sent"] == []
    # The sign-in address survives the switch.
    assert client.get(AS, headers=HTTPS).json()["issuer"] == "https://box.example:8443"


def test_the_metadata_switch_needs_a_signed_in_person(client):
    assert client.put("/api/oauth/metadata-documents", json={"on": False}).status_code == 401


def test_an_unapproved_dynamic_client_is_refused_after_one_day(client):
    cid = client.post("/api/oauth/register", headers=HTTPS,
                      json={"redirect_uris": [REDIRECT]}).json()["client_id"]
    with SessionLocal() as db:
        row = db.get(OAuthClient, cid)
        row.expires_at = utcnow() - timedelta(seconds=1)
        db.commit()
    with pytest.raises(oauth_clients.ClientRefused) as e:
        _signin(cid)
    assert "expired" in e.value.reason
    with SessionLocal() as db:  # an approved one does not expire
        db.get(OAuthClient, cid).approved_at = utcnow()
        db.commit()
    assert _signin(cid).client_id == cid


def test_a_new_dynamic_client_expires_one_day_after_registering(client):
    cid = client.post("/api/oauth/register", headers=HTTPS,
                      json={"redirect_uris": [REDIRECT]}).json()["client_id"]
    with SessionLocal() as db:
        row = db.get(OAuthClient, cid)
        created = oauth_clients._aware(row.created_at)
        assert oauth_clients._aware(row.expires_at) - created == timedelta(days=1)


def test_a_client_id_typed_by_hand_is_refused():
    with pytest.raises(oauth_clients.ClientRefused) as e:
        _signin("my-client")
    assert "cannot be entered by hand" in e.value.reason


def test_a_redirect_address_that_was_not_registered_is_refused(client):
    cid = client.post("/api/oauth/register", headers=HTTPS, json={"redirect_uris": [
        REDIRECT, "http://127.0.0.1:33418/callback"]}).json()["client_id"]
    for bad in ("https://client.example/callback/", "https://client.example/other",
                "https://evil.example/callback", "https://client.example/callback?x=1",
                "http://127.0.0.1:9999/other", "http://localhost:33418/callback"):
        with pytest.raises(oauth_clients.ClientRefused) as e:
            _signin(cid, bad)
        assert "redirect address" in e.value.reason
    # A loopback address may use any port.
    assert _signin(cid, "http://127.0.0.1:51234/callback").client_id == cid
    assert _signin(cid, REDIRECT).client_id == cid
