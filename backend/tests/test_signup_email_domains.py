"""GRPH-2102: a NEW account email must not be a reserved placeholder domain.

example.com/.net/.org (and subdomains) and the .example/.test/.invalid/.localhost TLDs
are reserved by RFC 2606 / RFC 6761 and cannot receive mail, so an account on one can
never get a reset, invite or alert. The suite runs with ``ALLOW_PLACEHOLDER_EMAILS=true``
(conftest) so its ~112 ``@example.com`` sign-ups keep working; every test here turns the
check back ON to prove the default blocks.

The check applies where a person types a new account email — sign-up, org and platform
invites, and registering with an invite (the accept-by-registering path) — and never on
login, so an account that already exists on such a domain still signs in. Server-
provisioned accounts (bootstrap's ``operator@example.com``) are not typed by anyone and
are not checked.
"""
import uuid

import pytest
from sqlalchemy import select

from app.models import User

SEED_PW = "graphban"
ADMIN_EMAIL = "alex@ascme-labs.com"

BLOCKED = [
    ("a@example.com", "example.com"),
    ("a@EXAMPLE.org", "example.org"),
    ("a@mail.example.net", "mail.example.net"),
    ("a@corp.example", "corp.example"),
    ("a@box.test", "box.test"),
    ("a@x.invalid", "x.invalid"),
    ("a@host.localhost", "host.localhost"),
]
ALLOWED = ["a@ascme-labs.com", "a@examples.com"]


@pytest.fixture(autouse=True)
def _check_on(monkeypatch):
    """The default, which the suite's conftest turns off."""
    from app.config import settings

    monkeypatch.setattr(settings, "allow_placeholder_emails", False)
    return settings


@pytest.fixture(autouse=True)
def _clear_outbox():
    from app.services.email import outbox

    outbox.clear()
    yield
    outbox.clear()


def _login(client, email, password=SEED_PW):
    r = client.post("/api/auth/login", json={"email": email, "password": password})
    assert r.status_code == 200, r.text
    return {"Authorization": f"Bearer {r.json()['access_token']}"}


def _register(client, email, handle=None, **extra):
    return client.post("/api/auth/register", json={"accept_license": True,
        "name": "Ann Example", "handle": handle or "u" + uuid.uuid4().hex[:8],
        "email": email, "password": "sup3rsecret", **extra,
    })


def _messages(r) -> str:
    detail = r.json()["detail"]
    if isinstance(detail, str):
        return detail
    return " ".join(d.get("msg", "") for d in detail)


def _user_count(email: str) -> int:
    from app.db import SessionLocal

    with SessionLocal() as s:
        return len(s.scalars(select(User).where(User.email.ilike(email))).all())


# ---- the pure check --------------------------------------------------------------------
def test_is_placeholder_email_matches_whole_labels_only():
    from app.security.emails import is_placeholder_email

    for addr, _ in BLOCKED:
        assert is_placeholder_email(addr), addr
    for addr in ALLOWED + ["a@myexample.com", "a@example.co", "a@test.com", "a@testing.io"]:
        assert not is_placeholder_email(addr), addr


# ---- sign-up ---------------------------------------------------------------------------
@pytest.mark.parametrize("addr,domain", BLOCKED)
def test_signup_refuses_placeholder_domain(client, addr, domain):
    r = _register(client, addr)
    assert r.status_code == 422, r.text
    msg = _messages(r).lower()
    # `email-validator` refuses some of the set first with its own special-use message;
    # either way the refusal names the domain.
    assert domain in msg, msg
    assert _user_count(addr) == 0


def test_signup_refusal_says_what_to_do(client):
    r = _register(client, "a@example.com")
    assert r.status_code == 422
    msg = _messages(r)
    assert "example.com" in msg
    assert "use an email address that can receive mail" in msg


@pytest.mark.parametrize("addr", ALLOWED)
def test_signup_allows_real_and_lookalike_domains(client, addr):
    r = _register(client, addr)
    assert r.status_code == 201, r.text
    assert _user_count(addr) == 1


def test_flag_on_allows_placeholder_signup(client, _check_on, monkeypatch):
    monkeypatch.setattr(_check_on, "allow_placeholder_emails", True)
    r = _register(client, "a@example.com")
    assert r.status_code == 201, r.text


# ---- login is never checked -----------------------------------------------------------
def test_existing_placeholder_account_still_logs_in(client):
    from app.db import SessionLocal
    from app.security.passwords import hash_password

    with SessionLocal() as s:
        s.add(User(id="u_" + uuid.uuid4().hex[:8], name="Old Timer", handle="oldtimer",
                   email="old@example.com", initials="OT",
                   password_hash=hash_password("sup3rsecret")))
        s.commit()
    headers = _login(client, "old@example.com", "sup3rsecret")
    me = client.get("/api/auth/me", headers=headers)
    assert me.status_code == 200
    assert me.json()["email"] == "old@example.com"


# ---- org invites: create, and accept by registering -----------------------------------
@pytest.fixture()
def hosted(monkeypatch):
    from app.config import settings

    monkeypatch.setattr(settings, "hosted_mode", True)
    monkeypatch.setattr(settings, "platform_admin_emails", ADMIN_EMAIL)
    return settings


def _org(client, headers):
    r = client.post("/api/orgs", json={"name": "Acme"}, headers=headers)
    assert r.status_code == 201, r.text
    return r.json()


def test_org_invite_create_refuses_placeholder(client, hosted):
    alex = _login(client, ADMIN_EMAIL)
    org = _org(client, alex)
    r = client.post(f"/api/orgs/{org['id']}/invites", json={"email": "x@example.org"}, headers=alex)
    assert r.status_code == 422, r.text
    assert "example.org" in _messages(r)

    r = client.post(f"/api/orgs/{org['id']}/invites", json={"email": "x@ascme-labs.com"},
                    headers=alex)
    assert r.status_code == 201, r.text


def test_org_invite_accept_by_registering_refuses_placeholder(client, hosted, monkeypatch):
    """An invite that already names a placeholder address (made with the flag on, or before
    this check existed) cannot be redeemed into a new account; a real address can."""
    from app.services.email import outbox

    alex = _login(client, ADMIN_EMAIL)
    org = _org(client, alex)
    monkeypatch.setattr(hosted, "allow_placeholder_emails", True)
    assert client.post(f"/api/orgs/{org['id']}/invites", json={"email": "x@example.com"},
                       headers=alex).status_code == 201
    monkeypatch.setattr(hosted, "allow_placeholder_emails", False)
    token = outbox[-1].text.rsplit("/invite/", 1)[1].split()[0]
    r = _register(client, "x@example.com", invite_token=token)
    assert r.status_code == 422, r.text
    assert "example.com" in _messages(r)
    assert _user_count("x@example.com") == 0

    assert client.post(f"/api/orgs/{org['id']}/invites", json={"email": "y@ascme-labs.com"},
                       headers=alex).status_code == 201
    token = outbox[-1].text.rsplit("/invite/", 1)[1].split()[0]
    r = _register(client, "y@ascme-labs.com", invite_token=token)
    assert r.status_code == 201, r.text


# ---- platform invites ------------------------------------------------------------------
def test_platform_invite_create_refuses_placeholder(client, hosted):
    alex = _login(client, ADMIN_EMAIL)
    r = client.post("/api/admin/invites", json={"email": "new@mail.example.net"}, headers=alex)
    assert r.status_code == 422, r.text
    assert "mail.example.net" in _messages(r)
    r = client.post("/api/admin/invites", json={"email": "new@ascme-labs.com"}, headers=alex)
    assert r.status_code == 201, r.text


def test_platform_invite_accept_by_registering_refuses_placeholder(client, hosted, monkeypatch):
    from app.services.email import outbox

    alex = _login(client, ADMIN_EMAIL)
    monkeypatch.setattr(hosted, "allow_placeholder_emails", True)
    assert client.post("/api/admin/invites", json={"email": "co@example.com"},
                       headers=alex).status_code == 201
    monkeypatch.setattr(hosted, "allow_placeholder_emails", False)
    token = outbox[-1].text.rsplit("/invite/", 1)[1].split()[0]
    r = _register(client, "co@example.com", invite_token=token)
    assert r.status_code == 422, r.text
    assert _user_count("co@example.com") == 0

    assert client.post("/api/admin/invites", json={"email": "co@ascme-labs.com"},
                       headers=alex).status_code == 201
    token = outbox[-1].text.rsplit("/invite/", 1)[1].split()[0]
    assert _register(client, "co@ascme-labs.com", invite_token=token).status_code == 201


# ---- account email change --------------------------------------------------------------
def test_no_path_changes_an_account_email(client):
    """There is no email-change endpoint: PATCH /auth/me forbids `email` outright, so no
    existing account can be moved ONTO a placeholder domain, nor off a real one."""
    alex = _login(client, ADMIN_EMAIL)
    for addr in ("a@example.com", "a@ascme-labs.org"):
        r = client.patch("/api/auth/me", json={"email": addr}, headers=alex)
        assert r.status_code == 422, r.text
    assert client.get("/api/auth/me", headers=alex).json()["email"] == ADMIN_EMAIL


# ---- server-provisioned accounts are not checked --------------------------------------
@pytest.fixture()
def empty_db(client):
    from app.db import Base, SessionLocal

    session = SessionLocal()
    for table in reversed(Base.metadata.sorted_tables):
        session.execute(table.delete())
    session.commit()
    try:
        yield session
    finally:
        session.close()


def test_bootstrap_still_provisions_operator_at_example_com(client, empty_db, monkeypatch):
    from app import bootstrap

    monkeypatch.setattr(bootstrap.settings, "seed_on_start", False)
    out = bootstrap.provision(empty_db, project_name="My Repo", password="sup3rsecret")
    assert out["provisioned"] is True
    assert bootstrap.DEFAULT_EMAIL == "operator@example.com"
    assert _user_count("operator@example.com") == 1
    _login(client, "operator@example.com", "sup3rsecret")
