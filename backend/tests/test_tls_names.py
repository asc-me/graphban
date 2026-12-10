"""The box certificate's name allowlist (GRPH-1634)."""
import pytest

from app.db import SessionLocal
from app.models import TlsName
from app.services import tls_names

# Before the autouse fixture below replaces it for every test in this file.
_INTERFACE_ADDRESSES = tls_names.interface_addresses


@pytest.fixture()
def db(client):
    s = SessionLocal()
    s.query(TlsName).delete()
    s.commit()
    try:
        yield s
    finally:
        s.close()


@pytest.fixture(autouse=True)
def fake_net(monkeypatch):
    monkeypatch.setattr(tls_names, "interface_addresses", lambda: ["100.101.102.103"])
    # conftest stubs `lookup` to "no addresses" for the suite (GRPH-2387). These tests are the
    # ones about the real one, so it is put back and given the fake resolver below.
    monkeypatch.setattr(tls_names, "lookup", tls_names.lookup.__wrapped__)
    # Fake only the names under test: the patch is process-wide, and the Postgres driver
    # resolves `localhost` through the same function.
    real = tls_names.socket.getaddrinfo
    fake = {"box.example.org": "100.101.102.103", "bank.com": "93.184.216.34"}

    def getaddrinfo(name, *a, **k):
        if name in fake:
            return [(2, 1, 6, "", (fake[name], 0))]
        return real(name, *a, **k)

    monkeypatch.setattr(tls_names.socket, "getaddrinfo", getaddrinfo)


def names(db):
    return {n.name for n in tls_names.list_names(db)}


def test_public_name_never_added(db):
    assert tls_names.add_seen_host(db, "bank.com") is False
    assert tls_names.add_seen_host(db, "bank.com:443") is False
    assert names(db) == set()


@pytest.mark.parametrize("host", ["ubuntu-srv.lan", "10.0.0.5", "nas", "Printer.Local:8080",
                                  "x.home.arpa", "svc.internal", "169.254.1.2", "fd00::1",
                                  "[fd00::2]:443"])
def test_local_names_added(db, host):
    assert tls_names.add_seen_host(db, host) is True
    assert tls_names.allowed(db, host)


def test_name_resolving_to_box_added(db):
    assert tls_names.add_seen_host(db, "box.example.org") is True
    row = db.get(TlsName, "box.example.org")
    assert (row.source, row.origin) == ("auto", "seen as Host")


@pytest.mark.parametrize("host", ["localhost", "127.0.0.1", "::1", "[::1]:80", "foo.localhost"])
def test_loopback_never_added(db, host):
    assert tls_names.add_seen_host(db, host) is False
    with pytest.raises(tls_names.NameRefused):
        tls_names.add_operator(db, host)
    assert names(db) == set()


def test_seed_auto_names_has_hostname_and_addresses_no_loopback(db, monkeypatch):
    monkeypatch.setattr(tls_names.socket, "gethostname", lambda: "Ubuntu-Srv")
    tls_names.seed_auto_names(db)
    assert names(db) == {"ubuntu-srv", "100.101.102.103"}
    assert db.get(TlsName, "100.101.102.103").origin == "network address"


def test_33rd_name_refused_and_removal_rules(db):
    for i in range(32):
        tls_names.add_operator(db, f"host{i}.lan")
    with pytest.raises(tls_names.NameRefused, match="maximum of 32"):
        tls_names.add_operator(db, "one-more.lan")
    assert tls_names.add_seen_host(db, "another.lan") is False  # full, silently
    assert tls_names.remove_operator(db, "host3.lan") is True
    tls_names.add_seen_host(db, "auto.lan")
    with pytest.raises(tls_names.NameRefused, match="automatic"):
        tls_names.remove_operator(db, "auto.lan")
    assert tls_names.allowed(db, "auto.lan")


@pytest.mark.parametrize("host", ["192.0.2.10", "198.18.0.1", "100.64.0.1", "8.8.8.8",
                                  "2001:db8::1"])
def test_non_rfc1918_addresses_not_added_from_host(db, host):
    assert tls_names.add_seen_host(db, host) is False


# ---- the resolver seam (GRPH-2387) -------------------------------------------------------
#
# Sabotage: make `lookup` return [] and the first test fails; drop `lookup(gethostname())`
# from `interface_addresses` and the second fails; make `resolves_to_box` call
# `socket.getaddrinfo` itself again and the third fails.

def _resolver(monkeypatch, answers):
    asked = []

    def getaddrinfo(name, *a, **k):
        asked.append(name)
        if name in answers:
            return answers[name]
        raise OSError("no such name")

    monkeypatch.setattr(tls_names.socket, "getaddrinfo", getaddrinfo)
    return asked


def test_the_real_lookup_asks_the_resolver_and_a_failed_one_is_no_addresses(monkeypatch):
    asked = _resolver(monkeypatch, {"ubuntu-srv": [
        (2, 1, 6, "", ("192.168.1.20", 0)), (30, 1, 6, "", ("fe80::1%en0", 0, 0, 4))]})
    assert tls_names.lookup("ubuntu-srv") == ["192.168.1.20", "fe80::1"]  # zone id dropped
    assert tls_names.lookup("elsewhere") == []
    assert asked == ["ubuntu-srv", "elsewhere"]


def test_interface_addresses_asks_for_the_machine_hostname(monkeypatch):
    """What an app start costs: one lookup of the hostname per call, and nothing else."""
    asked = _resolver(monkeypatch, {"ubuntu-srv": [(2, 1, 6, "", ("192.168.1.20", 0)),
                                                   (2, 1, 6, "", ("127.0.1.1", 0))]})
    monkeypatch.setattr(tls_names.socket, "gethostname", lambda: "ubuntu-srv")
    found = _INTERFACE_ADDRESSES()
    assert "192.168.1.20" in found and "127.0.1.1" not in found
    assert asked == ["ubuntu-srv"]


def test_a_seen_host_is_resolved_through_the_seam(db, monkeypatch):
    """THE CALL: `resolves_to_box` asks `lookup`, so the suite's one stub covers the request
    Host middleware as well as the app start."""
    asked = []
    monkeypatch.setattr(tls_names, "lookup",
                        lambda name: asked.append(name) or ["100.101.102.103"])
    assert tls_names.add_seen_host(db, "anything.example.org") is True
    assert asked == ["anything.example.org"]
