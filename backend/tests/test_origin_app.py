"""The Origin connector is an Origin App (GRPH-2864, GRPH-P136 "Origin").

Organised by the claim each group defends:

- only the App's Ed25519 private key is stored; a user API key and a team admin key are
  refused at install, the page says they do not act as the installation, and nothing is written;
- the app JWT is the contract's header and claims and nothing else;
- the token drains get starts with `oit_`, and never outlives 15 minutes or the JWT;
- a box that holds the key mints for itself through `installation_token`, without the console;
- the holder mints one test token before it saves the installation: a test mint that fails
  saves no installation and no key, and the refusal names Origin's error (GRPH-2866);
- before it calls Origin, the box checks that the upload parses as an Ed25519 private key:
  one that does not parse is refused, the refusal says the key is malformed, and no call to
  Origin is made; once the key parses, a failed test mint shows Origin's own error text
  (GRPH-2868);
- a rate limit is `origin_rate_limited` with its reset, and no further Origin call is made
  for that identity before it.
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
#: Origin's own words for a JWT its stored public key does not verify.
BAD_SIGNATURE = "app JWT signature does not match the public key registered for app_1"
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
    """Origin's create-installation-access-token endpoint, as a transport.

    It keeps the public key and verifies the app JWT with it, as Origin does: a JWT signed by
    any other key is answered `401` with `BAD_SIGNATURE`. `status`/`error`/`headers` make it
    answer something else; `raises` makes it not answer; `during` runs while it is asked.
    """

    def __init__(self, public_key, *, token=MINTED, expires_at=None, status=201, error=None,
                 headers=None, raises=None, during=None):
        self.public_key, self.token, self.status = public_key, token, status
        self.expires_at = expires_at or (NOW + timedelta(minutes=15)).isoformat()
        self.error, self.headers, self.raises, self.during = error, headers, raises, during
        self.calls: list[dict] = []

    def handler(self, request: httpx.Request) -> httpx.Response:
        signed = request.headers["authorization"].removeprefix("Bearer ")
        self.calls.append({"url": str(request.url), "jwt": signed,
                           "header": jwt.get_unverified_header(signed),
                           "claims": jwt.decode(signed, options={"verify_signature": False})})
        if self.during is not None:
            self.during()
        if self.raises is not None:
            raise self.raises
        try:  # the signature is the App's key
            jwt.decode(signed, self.public_key, algorithms=["EdDSA"], audience="origin-apps",
                       options={"verify_exp": False})
        except jwt.InvalidSignatureError:
            return httpx.Response(401, json={"message": BAD_SIGNATURE})
        if self.error is not None:
            body = self.error(signed) if callable(self.error) else self.error
            if isinstance(body, str):
                return httpx.Response(self.status, text=body, headers=self.headers)
            return httpx.Response(self.status, json=body, headers=self.headers)
        return httpx.Response(self.status, headers=self.headers,
                              json={"token": self.token, "expires_at": self.expires_at})

    @property
    def transport(self) -> httpx.MockTransport:
        return httpx.MockTransport(self.handler)

    def install(self, monkeypatch) -> "Origin":
        """Route the service's own `httpx.Client` here, for a test that goes through a route."""
        real = httpx.Client

        def _client(*args, **kwargs):
            kwargs["transport"] = self.transport
            return real(*args, **kwargs)

        monkeypatch.setattr(origin_app.httpx, "Client", _client)
        return self


def _live(public_key, **kw) -> Origin:
    """An Origin whose token expires 15 minutes from the real clock, for a route (which has
    no `now` to pin)."""
    return Origin(public_key, expires_at=(datetime.now(timezone.utc)
                                          + timedelta(minutes=15)).isoformat(), **kw)


@pytest.fixture(autouse=True)
def _no_recorded_rate_limit():
    origin_app.reset_state()
    yield
    origin_app.reset_state()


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


def test_the_route_stores_the_app_key_and_never_returns_it(client, auth, ed_key, monkeypatch):
    iid = _origin_install()
    _live(ed_key.public_key()).install(monkeypatch)
    r = client.post(ROUTE.format(iid), headers=auth, json={
        "app_id": "app_1", "origin_installation_id": "oin_1", "private_key": _pem(ed_key)})
    assert r.status_code == 200, r.text
    assert "PRIVATE KEY" not in r.text and MINTED not in r.text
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


def test_a_box_held_origin_token_is_reused_until_it_expires_and_then_minted_again(ed_key):
    """GRPH-2870, the box as the holder: one Origin mint serves every call inside the
    token's life, the first call past `expires_at` mints again, and a repository whose
    grant was taken away gets no cached token."""
    from app.models import InstallationGrant
    iid = _stored(ed_key)
    start = datetime.now(timezone.utc)
    origin = Origin(ed_key.public_key(), expires_at=(start + timedelta(minutes=15)).isoformat())
    with SessionLocal() as db:
        first = sync.forge_token(db, installation_id=iid, repo=REPO, now=start,
                                 transport=origin.transport)
        assert first.status == "ok" and first.token == MINTED and not first.cached
        soon = sync.forge_token(db, installation_id=iid, repo=REPO,
                                now=start + timedelta(minutes=1), transport=origin.transport)
        assert soon.token == MINTED and soon.cached and len(origin.calls) == 1
        late = sync.forge_token(db, installation_id=iid, repo=REPO,
                                now=start + timedelta(minutes=16), transport=origin.transport)
        assert late.status == "ok" and not late.cached and len(origin.calls) == 2

        db.query(InstallationGrant).filter_by(installation_id=iid, repo_url=REPO).delete()
        db.commit()
        gone = sync.forge_token(db, installation_id=iid, repo=REPO,
                                now=start + timedelta(minutes=1), transport=origin.transport)
    assert gone.status == "refused" and gone.reason == "repo_not_granted" and gone.token is None
    assert len(origin.calls) == 2


# ---- the test mint before the save (GRPH-2866) ------------------------------------------------

NEW_ROUTE = "/api/settings/installations/origin-app"
SAVE_ROUTE = "/api/settings/installations"


def _saved() -> tuple[list[Installation], list[OriginAppKey]]:
    """Every Origin installation and every App key this box has committed."""
    with SessionLocal() as db:
        return (db.query(Installation).filter(Installation.connector == "origin").all(),
                db.query(OriginAppKey).all())


def _install(db, key, origin, **kw):
    kw.setdefault("grants", [{"project_id": "p1", "repo_url": REPO}])
    return origin_app.install(db, app_id="app_1", origin_installation_id="oin_1",
                              secret=_pem(key), account_label="acme",
                              transport=origin.transport, now=NOW, **kw)


def test_the_holder_mints_one_test_token_before_it_saves_the_installation(ed_key):
    seen: list[tuple[int, int]] = []
    with SessionLocal() as db:
        # Asked through the installing session, so a row flushed before the mint would count.
        origin = Origin(ed_key.public_key(), during=lambda: seen.append(
            (db.query(Installation).count(), db.query(OriginAppKey).count())))
        row = _install(db, ed_key, origin)
        db.commit()
        iid = row.installation_id
    assert seen == [(0, 0)]  # one test mint, made while nothing was saved
    [call] = origin.calls
    assert call["header"] == {"alg": "EdDSA", "kid": "app_1", "typ": "JWT"}
    assert call["url"] == origin_app.API + "/app/installations/oin_1/access_tokens"
    [inst], [key] = _saved()
    assert (inst.id, inst.holder, inst.shelf, key.installation_id) == (iid, "box", "forge", iid)
    assert inst.key_fingerprint == origin_app.fingerprint(ed_key)
    with SessionLocal() as db:
        assert [g.repo_url for g in db.get(Installation, iid).grants] == [REPO]
    assert MINTED not in repr(row)  # the test token is dropped, not kept on the row


def test_an_install_whose_test_mint_fails_saves_no_installation_and_names_origins_error(ed_key):
    """The acceptance. Origin kept another key's public half, so the JWT does not verify."""
    origin = Origin(ed25519.Ed25519PrivateKey.generate().public_key())
    with SessionLocal() as db:
        with pytest.raises(origin_app.OriginTestMintFailed) as exc:
            _install(db, ed_key, origin)
        assert not db.new and not db.dirty
        db.commit()  # even a caller that commits anyway has nothing to commit
    assert exc.value.code == "origin_refused"
    assert exc.value.origin_error == BAD_SIGNATURE
    assert BAD_SIGNATURE in exc.value.detail and "(401)" in exc.value.detail
    assert len(origin.calls) == 1
    assert _saved() == ([], [])


def test_a_failed_test_mint_stores_no_key_on_an_installation_that_already_exists(ed_key):
    iid = _origin_install()
    origin = Origin(ed_key.public_key(), status=404,
                    error={"error": {"message": "installation oin_1 not found"}})
    with SessionLocal() as db:
        with pytest.raises(origin_app.OriginTestMintFailed) as exc:
            _install(db, ed_key, origin, installation_id=iid)
        db.commit()
    assert exc.value.code == "origin_error"
    assert "Origin answered 404" in exc.value.detail
    assert "installation oin_1 not found" in exc.value.detail
    [inst], keys = _saved()
    assert keys == [] and inst.key_fingerprint is None


@pytest.mark.parametrize("origin_kw,code,named", [
    ({"status": 403, "error": {"error": "app suspended"}}, "origin_refused", "app suspended"),
    ({"status": 422, "error": "no such app"}, "origin_error", "no such app"),
    ({"status": 503, "error": {"detail": "upstream timeout"}}, "origin_unreachable",
     "it answered 503"),
    ({"raises": httpx.ConnectTimeout("slow")}, "origin_unreachable", "ConnectTimeout"),
    ({"token": "ghs_not_origin"}, "origin_not_installation_token", "oit_"),
])
def test_every_way_a_test_mint_fails_saves_nothing_and_says_why(ed_key, origin_kw, code, named):
    origin = Origin(ed_key.public_key(), **origin_kw)
    with SessionLocal() as db:
        with pytest.raises(origin_app.OriginTestMintFailed) as exc:
            _install(db, ed_key, origin)
        db.commit()
    assert exc.value.code == code and named in exc.value.detail
    assert _saved() == ([], [])


def test_what_the_box_can_refuse_itself_is_refused_before_origin_is_asked(ed_key):
    origin = Origin(ed_key.public_key())
    held_by_org = _origin_install(holder="org")
    with SessionLocal() as db:
        for kw, secret, code in [
                ({}, USER_API_KEY, origin_app.INSTALLATION_REQUIRED),
                ({"installation_id": "ins_missing"}, _pem(ed_key), "not_installed"),
                ({"installation_id": held_by_org}, _pem(ed_key), "holder_elsewhere")]:
            with pytest.raises(origin_app.OriginAppError) as exc:
                origin_app.install(db, app_id="app_1", origin_installation_id="oin_1",
                                   secret=secret, transport=origin.transport, now=NOW, **kw)
            assert exc.value.code == code
            assert not isinstance(exc.value, origin_app.OriginTestMintFailed)
        with pytest.raises(ValueError, match="project_id"):
            _install(db, ed_key, origin, grants=[{"repo_url": REPO}])
        db.commit()
    assert origin.calls == []
    assert _saved()[1] == []


def test_origins_error_text_never_carries_the_app_jwt_and_is_bounded(ed_key):
    origin = Origin(ed_key.public_key(), status=401,
                    error=lambda signed: {"message": f"rejected {signed} " + "x" * 2000})
    with SessionLocal() as db:
        with pytest.raises(origin_app.OriginTestMintFailed) as exc:
            _install(db, ed_key, origin)
    [call] = origin.calls
    assert call["jwt"] not in exc.value.detail and call["jwt"] not in exc.value.origin_error
    assert exc.value.origin_error.startswith("rejected [removed] x")
    assert len(exc.value.origin_error) <= origin_app.ORIGIN_ERROR_MAX


def test_the_route_refuses_a_failed_test_mint_naming_origins_error_and_saves_nothing(
        client, auth, ed_key, monkeypatch):
    origin = Origin(ed25519.Ed25519PrivateKey.generate().public_key()).install(monkeypatch)
    r = client.post(NEW_ROUTE, headers=auth, json={
        "app_id": "app_1", "origin_installation_id": "oin_1", "private_key": _pem(ed_key),
        "account_label": "acme", "grants": [{"project_id": "p1", "repo_url": REPO}]})
    assert r.status_code == 422, r.text
    assert r.json()["rule_id"] == "installation.origin_test_mint"
    assert BAD_SIGNATURE in r.json()["detail"]
    assert "nothing was saved" in r.json()["detail"]
    assert "PRIVATE KEY" not in r.text and origin.calls[0]["jwt"] not in r.text
    assert len(origin.calls) == 1
    assert _saved() == ([], [])
    view = client.get(SAVE_ROUTE, headers=auth).json()
    assert view["shelves"]["forge"] == []


def test_the_route_saves_the_installation_and_its_key_once_the_test_mint_succeeds(
        client, auth, ed_key, monkeypatch):
    origin = _live(ed_key.public_key()).install(monkeypatch)
    r = client.post(NEW_ROUTE, headers=auth, json={
        "app_id": "app_1", "origin_installation_id": "oin_1", "private_key": _pem(ed_key),
        "account_label": "acme", "grants": [{"project_id": "p1", "repo_url": REPO}]})
    assert r.status_code == 200, r.text
    assert "PRIVATE KEY" not in r.text and MINTED not in r.text
    [row] = r.json()["shelves"]["forge"]
    assert (row["connector"], row["holder"], row["account_label"]) == ("origin", "box", "acme")
    assert row["key_fingerprint"] == origin_app.fingerprint(ed_key)
    assert len(origin.calls) == 1
    [inst], [key] = _saved()
    assert key.installation_id == inst.id == row["id"]


def test_the_existing_installation_route_refuses_a_failed_test_mint_and_stores_no_key(
        client, auth, ed_key, monkeypatch):
    iid = _origin_install()
    Origin(ed_key.public_key(), status=401,
           error={"message": "app app_1 is not installed in this namespace"}).install(monkeypatch)
    r = client.post(ROUTE.format(iid), headers=auth, json={
        "app_id": "app_1", "origin_installation_id": "oin_1", "private_key": _pem(ed_key)})
    assert r.status_code == 422, r.text
    assert r.json()["rule_id"] == "installation.origin_test_mint"
    assert "app app_1 is not installed in this namespace" in r.json()["detail"]
    [inst], keys = _saved()
    assert keys == [] and inst.key_fingerprint is None


def test_a_plain_save_cannot_leave_a_box_held_origin_installation_no_test_mint_proved(
        client, auth, ed_key, monkeypatch):
    body = {"connector": "origin", "shelf": "forge", "account_label": "acme", "holder": "box"}
    r = client.post(SAVE_ROUTE, headers=auth, json=body)
    assert r.status_code == 422, r.text
    assert r.json()["rule_id"] == "installation.origin_test_mint"
    assert NEW_ROUTE in r.json()["detail"]
    assert _saved() == ([], [])
    # A keyless row that already exists is not rewritten into "installed" either.
    keyless = _origin_install()
    r = client.post(SAVE_ROUTE, headers=auth, json={**body, "installation_id": keyless})
    assert r.status_code == 422, r.text
    # Once the test mint proved the key, the same save edits the installation.
    _live(ed_key.public_key()).install(monkeypatch)
    r = client.post(NEW_ROUTE, headers=auth, json={
        "app_id": "app_1", "origin_installation_id": "oin_1", "private_key": _pem(ed_key)})
    assert r.status_code == 200, r.text
    [iid] = [row["id"] for row in r.json()["shelves"]["forge"] if row["key_fingerprint"]]
    r = client.post(SAVE_ROUTE, headers=auth, json={
        **body, "account_label": "acme-renamed", "installation_id": iid})
    assert r.status_code == 200, r.text
    with SessionLocal() as db:
        assert db.get(Installation, iid).account_label == "acme-renamed"
        assert db.get(OriginAppKey, iid) is not None


# ---- the upload parses before Origin is asked (GRPH-2868) -------------------------------------

def _ssh(key, password: bytes | None = None) -> str:
    enc = (serialization.BestAvailableEncryption(password) if password
           else serialization.NoEncryption())
    return key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.OpenSSH,
                             enc).decode()


def _truncated(key) -> str:
    """The key file with half its body lost, as a cut-off paste leaves it."""
    first, body, last = _pem(key).strip().splitlines()
    return "\n".join([first, body[:len(body) // 2], last])


def _malformed_uploads() -> dict[str, tuple[str, str, str]]:
    """Uploads that do not parse as an Ed25519 private key: name -> (upload, code, the reason
    the refusal names)."""
    key = ed25519.Ed25519PrivateKey.generate()
    pem = _pem(key)
    body = pem.strip().splitlines()[1]
    malformed, not_a_key_file = origin_app.KEY_MALFORMED, origin_app.INSTALLATION_REQUIRED
    return {
        "truncated": (_truncated(key), malformed, "truncated or was altered"),
        "no END line": (pem.strip().rsplit("\n", 1)[0], malformed, "truncated or was altered"),
        "not base64": ("-----BEGIN PRIVATE KEY-----\n!!not a key!!\n-----END PRIVATE KEY-----",
                       malformed, "truncated or was altered"),
        "one byte changed": (pem.replace(body, body[:8] + ("A" if body[8] != "A" else "B")
                                         + body[9:]), malformed, "truncated or was altered"),
        "passphrase": (key.private_bytes(
            serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8,
            serialization.BestAvailableEncryption(b"pw")).decode(), malformed, "passphrase"),
        "passphrase, OpenSSH": (_ssh(key, b"pw"), malformed, "passphrase"),
        "public key": (key.public_key().public_bytes(
            serialization.Encoding.PEM,
            serialization.PublicFormat.SubjectPublicKeyInfo).decode(), malformed,
            "a public key, not the private key"),
        "RSA": (_pem(rsa.generate_private_key(public_exponent=65537, key_size=2048)),
                malformed, "an RSA key"),
        "EC": (_pem(ec.generate_private_key(ec.SECP256R1())), malformed, "an EC key"),
        "the body without its BEGIN and END lines": (body, not_a_key_file,
                                                     "no BEGIN and END lines"),
        "empty": ("", not_a_key_file, "no BEGIN and END lines"),
        "user API key": (USER_API_KEY, not_a_key_file, "does not act as the installation"),
        "team admin key": (TEAM_ADMIN_KEY, not_a_key_file, "does not act as the installation"),
    }


MALFORMED = _malformed_uploads()


def _key_lines(upload: str) -> list[str]:
    """The lines of an upload that carry key material: everything but the BEGIN/END lines."""
    return [ln for ln in upload.splitlines() if len(ln) >= 16 and not ln.startswith("-----")]


@pytest.mark.parametrize("name", sorted(MALFORMED))
def test_an_upload_that_does_not_parse_is_refused_as_malformed_and_origin_is_not_called(
        ed_key, name):
    """The acceptance, for a new installation and for one that already exists."""
    upload, code, reason = MALFORMED[name]
    origin = Origin(ed_key.public_key())
    existing = _origin_install()
    for kw in ({"grants": [{"project_id": "p1", "repo_url": REPO}]},
               {"installation_id": existing}):
        with SessionLocal() as db:
            with pytest.raises(origin_app.OriginAppError) as exc:
                origin_app.install(db, app_id="app_1", origin_installation_id="oin_1",
                                   secret=upload, transport=origin.transport, now=NOW, **kw)
            assert not db.new and not db.dirty
            db.commit()
        assert not isinstance(exc.value, origin_app.OriginTestMintFailed)
        assert exc.value.code == code
        assert "The key is malformed" in exc.value.detail
        assert "does not parse as" in exc.value.detail and "Ed25519" in exc.value.detail
        assert reason in exc.value.detail
        assert exc.value.origin_error == ""  # Origin said nothing: it was never asked
        assert not any(line in exc.value.detail for line in _key_lines(upload))
    assert origin.calls == []
    [inst], keys = _saved()
    assert inst.id == existing and keys == [] and inst.key_fingerprint is None


def test_a_malformed_upload_is_refused_before_anything_else_is_looked_at(ed_key):
    """The parse is the first check: with nothing else right about the request — no app id,
    an installation this box does not have, an identity Origin has rate-limited — the refusal
    is still that the key is malformed."""
    limited = Origin(ed_key.public_key(), status=429, headers={"Retry-After": "600"})
    with SessionLocal() as db:
        with pytest.raises(origin_app.OriginTestMintFailed):
            _install(db, ed_key, limited)
    origin = Origin(ed_key.public_key())
    with SessionLocal() as db:
        for kw in ({"app_id": "", "origin_installation_id": ""},
                   {"app_id": "app_1", "origin_installation_id": "oin_1",
                    "installation_id": "ins_missing"},
                   {"app_id": "app_1", "origin_installation_id": "oin_1"}):
            with pytest.raises(origin_app.OriginAppError) as exc:
                origin_app.install(db, secret=_truncated(ed_key), transport=origin.transport,
                                   now=NOW, **kw)
            assert exc.value.code == origin_app.KEY_MALFORMED
    assert origin.calls == [] and len(limited.calls) == 1


def test_once_the_key_parses_a_failed_test_mint_shows_origins_own_error_text(ed_key):
    """A well-formed key Origin does not know is not malformed: Origin is asked, and what the
    person reads is what Origin said."""
    origin = Origin(ed25519.Ed25519PrivateKey.generate().public_key())
    with SessionLocal() as db:
        with pytest.raises(origin_app.OriginTestMintFailed) as exc:
            _install(db, ed_key, origin)
    assert len(origin.calls) == 1
    assert exc.value.origin_error == BAD_SIGNATURE and BAD_SIGNATURE in exc.value.detail
    assert "malformed" not in exc.value.detail
    assert exc.value.code not in (origin_app.KEY_MALFORMED, origin_app.INSTALLATION_REQUIRED)


@pytest.mark.parametrize("encode", [
    _pem, _ssh,
    lambda key: _pem(key).replace("\n", "\r\n"),
    lambda key: "\ufeff" + _pem(key),
    lambda key: "Bag Attributes\n    friendlyName: origin-app\n" + _pem(key),
    lambda key: "\n\n  " + _pem(key) + "\n\n"],
    ids=["PKCS#8", "OpenSSH", "CRLF", "BOM", "text before BEGIN", "blank lines around"])
def test_an_ed25519_key_parses_in_the_encodings_a_person_uploads(ed_key, encode):
    """The check refuses what does not parse, and nothing that does."""
    origin = Origin(ed_key.public_key())
    with SessionLocal() as db:
        row = origin_app.install(db, app_id="app_1", origin_installation_id="oin_1",
                                 secret=encode(ed_key), transport=origin.transport, now=NOW,
                                 grants=[{"project_id": "p1", "repo_url": REPO}])
        db.commit()
        assert row.key_fingerprint == origin_app.fingerprint(ed_key)
    assert len(origin.calls) == 1


@pytest.mark.parametrize("name", ["truncated", "passphrase", "RSA", "user API key"])
def test_the_routes_refuse_a_malformed_upload_saying_so_and_never_ask_origin(
        client, auth, ed_key, monkeypatch, name):
    upload, code, reason = MALFORMED[name]
    origin = _live(ed_key.public_key()).install(monkeypatch)
    existing = _origin_install()
    for route, extra in ((NEW_ROUTE, {"account_label": "acme",
                                      "grants": [{"project_id": "p1", "repo_url": REPO}]}),
                         (ROUTE.format(existing), {})):
        r = client.post(route, headers=auth, json={
            "app_id": "app_1", "origin_installation_id": "oin_1", "private_key": upload,
            **extra})
        assert r.status_code == 422, r.text
        detail = r.json()["detail"]
        assert "The key is malformed" in detail and reason in detail
        assert "Origin was not asked, and nothing was saved." in detail
        assert not any(line in r.text for line in _key_lines(upload))
        # A key file that does not parse is malformed input; a credential that is no key
        # file is the policy refusal GRPH-2864 named.
        assert r.json().get("rule_id") == (
            "installation.origin_installation_required"
            if code == origin_app.INSTALLATION_REQUIRED else None)
    assert origin.calls == []
    [inst], keys = _saved()
    assert inst.id == existing and keys == [] and inst.key_fingerprint is None


def test_the_route_shows_origins_error_text_once_the_key_parses(client, auth, ed_key,
                                                                 monkeypatch):
    origin = Origin(ed25519.Ed25519PrivateKey.generate().public_key()).install(monkeypatch)
    r = client.post(NEW_ROUTE, headers=auth, json={
        "app_id": "app_1", "origin_installation_id": "oin_1", "private_key": _pem(ed_key),
        "account_label": "acme", "grants": [{"project_id": "p1", "repo_url": REPO}]})
    assert r.status_code == 422, r.text
    assert BAD_SIGNATURE in r.json()["detail"]
    assert "malformed" not in r.json()["detail"]
    assert len(origin.calls) == 1
    assert _saved() == ([], [])


# ---- the rate limit ---------------------------------------------------------------------------

def test_a_rate_limit_is_origin_rate_limited_with_the_reset_and_no_call_before_it(ed_key):
    limited = Origin(ed_key.public_key(), status=429, headers={"Retry-After": "120"},
                     error={"message": "too many token requests"})
    reset = NOW + timedelta(seconds=120)
    with SessionLocal() as db:
        with pytest.raises(origin_app.OriginTestMintFailed) as exc:
            _install(db, ed_key, limited)
        assert exc.value.code == "origin_rate_limited" and exc.value.reset_at == reset
        assert "origin_rate_limited until 2026-12-24T12:02:00Z" in exc.value.detail
        assert "too many token requests" in exc.value.detail
        assert origin_app.rate_limited_until("app_1", "oin_1", now=NOW) == reset

        # Inside the reset no call is made for that identity — not even with another key.
        working = Origin(ed_key.public_key())
        other_key = ed25519.Ed25519PrivateKey.generate()
        for key in (ed_key, other_key):
            with pytest.raises(origin_app.OriginTestMintFailed) as again:
                origin_app.install(db, app_id="app_1", origin_installation_id="oin_1",
                                   secret=_pem(key), transport=working.transport,
                                   now=reset - timedelta(seconds=1))
            assert again.value.code == "origin_rate_limited" and again.value.reset_at == reset
        assert working.calls == [] and len(limited.calls) == 1
        # Another identity is not held back, and this one is asked again at the reset.
        origin_app.exchange("app_2", "oin_1", ed_key, transport=working.transport, now=NOW)
        assert len(working.calls) == 1
        origin_app.install(db, app_id="app_1", origin_installation_id="oin_1",
                           secret=_pem(ed_key), transport=working.transport, now=reset)
        db.commit()
    assert len(working.calls) == 2
    assert len(_saved()[1]) == 1


@pytest.mark.parametrize("headers,after", [
    ({"X-RateLimit-Reset": str(int((NOW + timedelta(minutes=5)).timestamp()))},
     timedelta(minutes=5)),
    ({"Retry-After": "Thu, 24 Dec 2026 12:03:00 GMT"}, timedelta(minutes=3)),
    ({}, origin_app.RATE_LIMIT_DEFAULT),
    ({"Retry-After": "soon"}, origin_app.RATE_LIMIT_DEFAULT),
])
def test_the_reset_is_origins_and_a_minute_when_origin_names_none(ed_key, headers, after):
    limited = Origin(ed_key.public_key(), status=429, headers=headers, error={})
    with pytest.raises(origin_app.OriginAppError) as exc:
        origin_app.exchange("app_1", "oin_1", ed_key, transport=limited.transport, now=NOW)
    assert exc.value.code == "origin_rate_limited" and exc.value.reset_at == NOW + after


def test_a_forbidden_answer_with_no_budget_left_is_a_rate_limit_not_a_rejection(ed_key):
    limited = Origin(ed_key.public_key(), status=403, error={"message": "secondary limit"},
                     headers={"X-RateLimit-Remaining": "0", "Retry-After": "30"})
    with pytest.raises(origin_app.OriginAppError) as exc:
        origin_app.exchange("app_1", "oin_1", ed_key, transport=limited.transport, now=NOW)
    assert exc.value.code == "origin_rate_limited"
    assert exc.value.reset_at == NOW + timedelta(seconds=30)


def test_a_rate_limited_box_mint_answers_rate_limited_with_the_reset_and_stops_calling(ed_key):
    iid = _stored(ed_key)
    limited = Origin(ed_key.public_key(), status=429, headers={"Retry-After": "600"}, error={})
    with SessionLocal() as db:
        first = sync.installation_token(db, installation_id=iid, repo=REPO,
                                        transport=limited.transport)
        second = sync.installation_token(db, installation_id=iid, repo=REPO,
                                         transport=limited.transport)
    for out in (first, second):
        assert (out.status, out.reason, out.forge, out.holder) == (
            "refused", "rate_limited", "origin", "box")
        assert out.token is None and "origin_rate_limited until" in out.detail
    assert first.reset_at == second.reset_at and first.reset_at.endswith("Z")
    assert len(limited.calls) == 1  # the second mint made no Origin call


# ---- after a failed test mint (GRPH-2867) ---------------------------------------------------


def _key_body(key) -> str:
    """The base64 body of a PEM private key: the part that is the secret, whatever wraps it."""
    return "".join(line for line in _pem(key).splitlines() if not line.startswith("-----"))


def _rows_holding(text: str) -> list[str]:
    """Every committed row, in every table, whose values carry `text` anywhere."""
    from sqlalchemy import select

    from app.db import Base
    hits = []
    with SessionLocal() as db:
        for table in Base.metadata.sorted_tables:
            for row in db.execute(select(table)).all():
                if text in repr(tuple(row)):
                    hits.append(table.name)
    return hits


def test_after_a_failed_test_mint_the_box_holds_no_copy_and_a_retry_is_its_own_attempt(
        client, auth, monkeypatch):
    """The acceptance: a failed test mint leaves no copy of the uploaded key on the box —
    no installation, no key row, no event, no refusal that quotes it. The retry carries the
    key uploaded for it, is judged alone, and the key it stores is that one."""
    first, second = ed25519.Ed25519PrivateKey.generate(), ed25519.Ed25519PrivateKey.generate()
    origin = _live(second.public_key()).install(monkeypatch)  # Origin holds the second's half
    attempt = {"app_id": "app_1", "origin_installation_id": "oin_1", "account_label": "acme"}

    r = client.post(NEW_ROUTE, headers=auth, json={**attempt, "private_key": _pem(first)})
    assert r.status_code == 422, r.text
    assert r.json()["rule_id"] == "installation.origin_test_mint"
    assert _key_body(first) not in r.text
    assert _saved() == ([], [])
    assert _rows_holding(_key_body(first)) == []
    assert _rows_holding(origin_app.fingerprint(first)) == []

    r = client.post(NEW_ROUTE, headers=auth, json={**attempt, "private_key": _pem(second)})
    assert r.status_code == 200, r.text
    assert len(origin.calls) == 2
    [inst], [key] = _saved()
    assert inst.key_fingerprint == key.key_fingerprint == origin_app.fingerprint(second)
    assert _rows_holding(_key_body(first)) == []  # the failed attempt left nothing behind


@pytest.mark.parametrize("missing", ["app_id", "origin_installation_id"])
def test_an_install_missing_an_id_is_refused_without_echoing_the_key(
        client, auth, ed_key, monkeypatch, missing):
    """Request validation's 422 echoes the whole body; the install's own refusal names what is
    missing and quotes nothing the person sent."""
    origin = _live(ed_key.public_key()).install(monkeypatch)
    body = {"app_id": "app_1", "origin_installation_id": "oin_1", "private_key": _pem(ed_key)}
    del body[missing]
    r = client.post(NEW_ROUTE, headers=auth, json=body)
    assert r.status_code == 422, r.text
    assert _key_body(ed_key) not in r.text and "PRIVATE KEY" not in r.text
    assert "app id" in r.json()["detail"]
    assert origin.calls == []
    assert _saved() == ([], [])


# ---- a timeout or a 5xx is not a rejection (GRPH-2869) -----------------------------------------

UNREACHED = "Origin could not be reached"

#: Every way Origin gives no verdict: it does not answer, or a server in front of it fails.
NO_VERDICT = [
    {"raises": httpx.ConnectTimeout("slow")},
    {"raises": httpx.ReadTimeout("slow")},
    {"raises": httpx.ConnectError("refused")},
    {"status": 500, "error": {"message": "internal error"}},
    {"status": 502, "error": "<html><body>Bad Gateway</body></html>"},
    {"status": 503, "error": {"detail": "upstream timeout"}},
    {"status": 504, "error": "gateway timeout"},
]
#: Origin answered and said no. Each carries the text Origin gave.
REJECTIONS = [
    ({"status": 401, "error": {"message": "app app_1 is not installed in this namespace"}},
     "app app_1 is not installed in this namespace"),
    ({"status": 403, "error": {"error": "app suspended"}}, "app suspended"),
    ({"status": 404, "error": {"error": {"message": "installation oin_1 not found"}}},
     "installation oin_1 not found"),
    ({"status": 422, "error": "no such app"}, "no such app"),
]


@pytest.mark.parametrize("origin_kw", NO_VERDICT)
def test_a_timeout_or_a_5xx_says_origin_could_not_be_reached_and_to_try_again(ed_key, origin_kw):
    origin = Origin(ed_key.public_key(), **origin_kw)
    with SessionLocal() as db:
        with pytest.raises(origin_app.OriginTestMintFailed) as exc:
            _install(db, ed_key, origin)
        db.commit()
    assert exc.value.code == origin_app.UNREACHABLE == "origin_unreachable"
    assert exc.value.detail.startswith(UNREACHED) and exc.value.detail.endswith("Try again.")
    # Not worded as a rejection: nothing Origin "said", "refused" or "answered <status>.".
    assert "Origin said" not in exc.value.detail and "refused" not in exc.value.detail
    assert _saved() == ([], [])


@pytest.mark.parametrize("origin_kw,said", REJECTIONS)
def test_a_rejection_shows_origins_error_text_and_never_says_unreachable(ed_key, origin_kw, said):
    origin = Origin(ed_key.public_key(), **origin_kw)
    with SessionLocal() as db:
        with pytest.raises(origin_app.OriginTestMintFailed) as exc:
            _install(db, ed_key, origin)
        db.commit()
    assert exc.value.code in ("origin_refused", "origin_error")
    assert exc.value.origin_error == said and f'Origin said: "{said}".' in exc.value.detail
    assert UNREACHED not in exc.value.detail and "Try again" not in exc.value.detail


def test_a_5xx_keeps_what_the_server_said_on_the_record_and_out_of_the_sentence(ed_key):
    origin = Origin(ed_key.public_key(), status=503, error={"detail": "upstream timeout"})
    with SessionLocal() as db:
        with pytest.raises(origin_app.OriginTestMintFailed) as exc:
            _install(db, ed_key, origin)
    assert exc.value.origin_error == "upstream timeout"
    assert exc.value.detail == "Origin could not be reached (it answered 503). Try again."


@pytest.mark.parametrize("origin_kw", [{"raises": httpx.ReadTimeout("slow")},
                                       {"status": 503, "error": {"detail": "upstream timeout"}}])
def test_the_route_says_origin_could_not_be_reached_which_is_not_the_rejections_message(
        client, auth, ed_key, monkeypatch, origin_kw):
    """The acceptance. The same form, the same key: a timeout or a 5xx is told to try again,
    and a rejection is shown Origin's error text. Neither message contains the other's."""
    attempt = {"app_id": "app_1", "origin_installation_id": "oin_1",
               "private_key": _pem(ed_key), "account_label": "acme"}
    with monkeypatch.context() as patch:  # undone, so the second Origin below is the one asked
        origin = _live(ed_key.public_key(), **origin_kw).install(patch)
        r = client.post(NEW_ROUTE, headers=auth, json=attempt)
    assert r.status_code == 422, r.text
    unreached = r.json()["detail"]
    assert r.json()["rule_id"] == "installation.origin_test_mint"
    assert unreached.startswith(UNREACHED) and "Try again." in unreached
    assert "Nothing was saved" in unreached
    assert "The test token mint failed" not in unreached and "Origin said" not in unreached
    assert "PRIVATE KEY" not in r.text and origin.calls[0]["jwt"] not in r.text
    assert len(origin.calls) == 1 and _saved() == ([], [])

    said = "app app_1 is not installed in this namespace"
    origin = _live(ed_key.public_key(), status=401, error={"message": said}).install(monkeypatch)
    r = client.post(NEW_ROUTE, headers=auth, json=attempt)
    assert r.status_code == 422, r.text
    assert len(origin.calls) == 1
    rejected = r.json()["detail"]
    assert rejected.startswith("The test token mint failed") and said in rejected
    assert UNREACHED not in rejected and "Try again" not in rejected
    assert _saved() == ([], [])


def test_the_existing_installation_route_says_origin_could_not_be_reached_and_stores_no_key(
        client, auth, ed_key, monkeypatch):
    iid = _origin_install()
    _live(ed_key.public_key(), raises=httpx.ConnectTimeout("slow")).install(monkeypatch)
    r = client.post(ROUTE.format(iid), headers=auth, json={
        "app_id": "app_1", "origin_installation_id": "oin_1", "private_key": _pem(ed_key)})
    assert r.status_code == 422, r.text
    assert r.json()["detail"].startswith(UNREACHED) and "Try again." in r.json()["detail"]
    [inst], keys = _saved()
    assert keys == [] and inst.key_fingerprint is None


def test_a_box_held_mint_origin_could_not_reach_is_unknown_not_refused(ed_key):
    """A drain's token call: a 5xx is `unknown` naming `origin_unreachable`, as a timeout is;
    a rejection is `refused`."""
    iid = _stored(ed_key)
    with SessionLocal() as db:
        for origin_kw in ({"status": 503, "error": {"detail": "upstream timeout"}},
                          {"raises": httpx.ReadTimeout("slow")}):
            out = sync.installation_token(db, installation_id=iid, repo=REPO,
                                          transport=Origin(ed_key.public_key(),
                                                           **origin_kw).transport)
            assert (out.status, out.reason) == ("unknown", "origin_unreachable"), out
            assert out.detail.startswith(UNREACHED) and out.token is None
        out = sync.installation_token(
            db, installation_id=iid, repo=REPO,
            transport=Origin(ed_key.public_key(), status=401).transport)
    assert (out.status, out.reason) == ("refused", "origin_refused"), out
