"""The Origin connector is an Origin App (GRPH-2864, GRPH-P136 "Origin").

Organised by the claim each group defends:

- only the App's Ed25519 private key is stored; a user API key and a team admin key are
  refused at install, the page says they do not act as the installation, and nothing is written;
- the app JWT is the contract's header and claims and nothing else;
- the token drains get starts with `oit_`, and never outlives 15 minutes or the JWT;
- a box that holds the key mints for itself through `installation_token`, without the console.
"""
from __future__ import annotations

import json
import uuid
from datetime import datetime, timedelta, timezone

import httpx
import jwt
import pytest
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import ec, ed25519, rsa

from app.db import SessionLocal
from app.models import Installation, OriginAppKey
from app.services import installation_sync as sync
from app.services import origin_app
from app.services import projects as svc

ROUTE = "/api/settings/installations/{}/origin-app"
NOW = datetime(2026, 12, 24, 12, 0, tzinfo=timezone.utc)
MINTED = "oit_MINTED_ORIGIN_TOKEN_MUST_NOT_LEAK_4b1a"
REPO = "cursor.com/codebase/acme/app"


def _pem(key) -> str:
    return key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8,
                             serialization.NoEncryption()).decode()


@pytest.fixture
def ed_key():
    return ed25519.Ed25519PrivateKey.generate()


def _origin_install(holder: str = "box") -> str:
    with SessionLocal() as db:
        inst = svc.save_installation(db, connector="origin", shelf="forge", account_label="acme",
                                     holder=holder,
                                     grants=[{"project_id": "p1", "repo_url": REPO}],
                                     installation_id="ins_o" + uuid.uuid4().hex[:10])
        db.commit()
        return inst.id


class Origin:
    """Origin's create-installation-access-token endpoint, as a transport."""

    def __init__(self, public_key, *, token=MINTED, expires_at=None, status=201):
        self.public_key, self.token, self.status = public_key, token, status
        self.expires_at = expires_at or (NOW + timedelta(minutes=15)).isoformat()
        self.calls: list[dict] = []

    def handler(self, request: httpx.Request) -> httpx.Response:
        signed = request.headers["authorization"].removeprefix("Bearer ")
        self.calls.append({"url": str(request.url), "jwt": signed,
                           "header": jwt.get_unverified_header(signed),
                           "claims": jwt.decode(signed, options={"verify_signature": False})})
        jwt.decode(signed, self.public_key, algorithms=["EdDSA"], audience="origin-apps",
                   options={"verify_exp": False})  # the signature is the App's key
        return httpx.Response(self.status, json={"token": self.token,
                                                 "expires_at": self.expires_at})

    @property
    def transport(self) -> httpx.MockTransport:
        return httpx.MockTransport(self.handler)


# ---- what is stored ---------------------------------------------------------------------------

USER_API_KEY = "key_5f3c1e0a9b8d7c6e5f4a3b2c1d0e9f8a7b6c5d4e3f2a1b0c9d8e7f6a5b4c3d2e1"
TEAM_ADMIN_KEY = "crsr_admin_0a1b2c3d4e5f60718293a4b5c6d7e8f9"


@pytest.mark.parametrize("secret", [USER_API_KEY, TEAM_ADMIN_KEY, "", "Bearer " + USER_API_KEY])
def test_a_user_api_key_or_team_admin_key_is_refused_at_install(secret):
    iid = _origin_install()
    with SessionLocal() as db:
        with pytest.raises(origin_app.OriginAppError) as exc:
            origin_app.store_key(db, installation_id=iid, app_id="app_1",
                                 origin_installation_id="oin_1", secret=secret)
        assert exc.value.code == "origin_installation_required"
        assert "does not act as the installation" in exc.value.detail
        assert db.get(OriginAppKey, iid) is None


def test_a_key_that_is_not_ed25519_is_refused():
    iid = _origin_install()
    for key in (rsa.generate_private_key(public_exponent=65537, key_size=2048),
                ec.generate_private_key(ec.SECP256R1())):
        with SessionLocal() as db:
            with pytest.raises(origin_app.OriginAppError, match="Ed25519"):
                origin_app.store_key(db, installation_id=iid, app_id="app_1",
                                     origin_installation_id="oin_1", secret=_pem(key))


def test_the_ed25519_key_is_stored_with_its_fingerprint_and_never_in_the_view(ed_key):
    iid = _origin_install()
    with SessionLocal() as db:
        row = origin_app.store_key(db, installation_id=iid, app_id="app_1",
                                   origin_installation_id="oin_1", secret=_pem(ed_key))
        db.commit()
        assert row.key_fingerprint == origin_app.fingerprint(ed_key)
        inst = db.get(Installation, iid)
        assert inst.key_fingerprint == row.key_fingerprint
        assert "PRIVATE KEY" not in json.dumps(svc.installation_view(inst), default=str)


def test_the_key_is_refused_on_an_installation_that_is_not_box_held_origin(ed_key):
    with SessionLocal() as db:
        gh = svc.save_installation(db, connector="github", shelf="forge")
        db.commit()
        with pytest.raises(origin_app.OriginAppError) as exc:
            origin_app.store_key(db, installation_id=gh.id, app_id="a",
                                 origin_installation_id="o", secret=_pem(ed_key))
        assert exc.value.code == "not_origin"
    org = _origin_install(holder="org")
    with SessionLocal() as db:
        with pytest.raises(origin_app.OriginAppError) as exc:
            origin_app.store_key(db, installation_id=org, app_id="a",
                                 origin_installation_id="o", secret=_pem(ed_key))
        assert exc.value.code == "holder_elsewhere"


def test_the_route_refuses_a_user_api_key_saying_it_does_not_act_as_the_installation(
        client, auth):
    iid = _origin_install()
    r = client.post(ROUTE.format(iid), headers=auth, json={
        "app_id": "app_1", "origin_installation_id": "oin_1", "private_key": USER_API_KEY})
    assert r.status_code == 422, r.text
    assert "does not act as the installation" in r.json()["detail"]
    assert r.json()["rule_id"] == "installation.origin_installation_required"
    with SessionLocal() as db:
        assert db.get(OriginAppKey, iid) is None


def test_the_route_stores_the_app_key_and_never_returns_it(client, auth, ed_key):
    iid = _origin_install()
    r = client.post(ROUTE.format(iid), headers=auth, json={
        "app_id": "app_1", "origin_installation_id": "oin_1", "private_key": _pem(ed_key)})
    assert r.status_code == 200, r.text
    assert "PRIVATE KEY" not in r.text
    with SessionLocal() as db:
        assert db.get(OriginAppKey, iid).app_id == "app_1"


# ---- the app JWT ------------------------------------------------------------------------------

def test_the_app_jwt_is_the_contracts_header_and_claims_and_nothing_else(ed_key):
    signed, exp = origin_app.app_jwt("app_42", ed_key, now=NOW)
    header = jwt.get_unverified_header(signed)
    assert header["alg"] == "EdDSA" and header["kid"] == "app_42"
    claims = jwt.decode(signed, ed_key.public_key(), algorithms=["EdDSA"],
                        audience="origin-apps", options={"verify_exp": False})
    assert claims == {"iss": "app_42", "aud": "origin-apps",
                      "exp": int((NOW + timedelta(minutes=5)).timestamp())}
    assert exp == NOW + timedelta(minutes=5)


# ---- the token --------------------------------------------------------------------------------

def _stored(ed_key) -> str:
    iid = _origin_install()
    with SessionLocal() as db:
        origin_app.store_key(db, installation_id=iid, app_id="app_42",
                             origin_installation_id="oin 7", secret=_pem(ed_key))
        db.commit()
    return iid


def test_minting_exchanges_the_signed_jwt_for_an_oit_token(ed_key):
    iid = _stored(ed_key)
    origin = Origin(ed_key.public_key())
    with SessionLocal() as db:
        out = origin_app.mint(db, installation_id=iid, transport=origin.transport, now=NOW)
    assert out.token.startswith("oit_")
    assert MINTED not in repr(out)
    [call] = origin.calls
    assert call["url"] == origin_app.API + "/app/installations/oin%207/access_tokens"
    assert call["header"]["kid"] == "app_42" and call["claims"]["iss"] == "app_42"


def test_the_token_never_outlives_fifteen_minutes_or_the_jwt(ed_key):
    iid = _stored(ed_key)
    late = Origin(ed_key.public_key(), expires_at=(NOW + timedelta(hours=1)).isoformat())
    with SessionLocal() as db:
        out = origin_app.mint(db, installation_id=iid, transport=late.transport, now=NOW)
    jwt_exp = datetime.fromtimestamp(late.calls[0]["claims"]["exp"], tz=timezone.utc)
    assert out.expires_at <= NOW + timedelta(minutes=15)
    assert out.expires_at <= jwt_exp


def test_an_answer_that_is_not_an_installation_token_is_refused(ed_key):
    iid = _stored(ed_key)
    for token in ("ghs_not_origin", "", None):
        origin = Origin(ed_key.public_key(), token=token)
        with SessionLocal() as db:
            with pytest.raises(origin_app.OriginAppError) as exc:
                origin_app.mint(db, installation_id=iid, transport=origin.transport, now=NOW)
        assert exc.value.code == "origin_not_installation_token"


def test_origin_refusing_the_jwt_is_named(ed_key):
    iid = _stored(ed_key)
    origin = Origin(ed_key.public_key(), status=401)
    with SessionLocal() as db:
        with pytest.raises(origin_app.OriginAppError) as exc:
            origin_app.mint(db, installation_id=iid, transport=origin.transport, now=NOW)
    assert exc.value.code == "origin_refused"


def test_a_box_that_holds_the_key_mints_without_asking_the_console(ed_key):
    iid = _stored(ed_key)
    origin = Origin(ed_key.public_key(),
                    expires_at=(datetime.now(timezone.utc) + timedelta(minutes=15)).isoformat())
    with SessionLocal() as db:
        out = sync.installation_token(db, installation_id=iid, repo=REPO,
                                      transport=origin.transport)
        assert out.status == "ok", out
        assert out.token == MINTED and out.forge == "origin" and out.holder == "box"
        assert len(origin.calls) == 1  # Origin, not the console
        other = sync.installation_token(db, installation_id=iid,
                                        repo="cursor.com/codebase/acme/other",
                                        transport=origin.transport)
    assert other.status == "refused" and other.reason == "repo_not_granted"
    assert len(origin.calls) == 1
