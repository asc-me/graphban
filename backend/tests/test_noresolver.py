"""The suite does not ask the runner's resolver for a name (GRPH-2387).

See tests/noresolver.py for what that cost: 1,633 real lookups in one SQLite shard, and
single tests that waited five seconds for a resolver to say a made-up host does not exist.

The claims, and the sabotage that turns each red:

- A lookup of anything but `localhost` or a loopback literal is refused, naming the host.
  Make `resolver_free` return True and `test_a_real_name_is_refused_and_named` fails.
- Loopback still resolves, through the real resolver call. Make `guarded_getaddrinfo` refuse
  everything and `test_localhost_and_loopback_literals_still_resolve` fails (so does every
  test that talks to a stub server).
- An app start asks for nothing. Drop the `tls_names.lookup = no_lookup` line from
  `install()` and `test_an_app_start_asks_the_resolver_for_nothing` fails: the machine
  hostname is asked for again, twice per start.
- THE CALL: conftest installs the guard and judges every test. Drop `noresolver.install()`
  from `pytest_configure`, or the body of `_no_name_resolution`, in tests/conftest.py and
  `test_conftest_fails_the_test_that_asks_the_resolver` fails.

That inner pytest passes `--confcutdir`: without it, collection walks every entry of each
directory above its rootdir, which was 16 of this test's 17.5 seconds (GRPH-2393; the
measurement is in tests/test_stubserver.py). Drop the flag and the test fails on the
conftest it plants a directory above that rootdir.
"""
from __future__ import annotations

import os
import socket
import subprocess
import sys
import textwrap
from pathlib import Path

import pytest

from app.services import tls_names
from tests import noresolver

BACKEND = Path(__file__).resolve().parent.parent


def test_a_real_name_is_refused_and_named():
    with pytest.raises(noresolver.ResolverRefused, match="'nowhere.example'"):
        socket.getaddrinfo("nowhere.example", 443)
    with pytest.raises(noresolver.ResolverRefused, match="api.github.com"):
        socket.create_connection(("api.github.com", 443), timeout=1)
    # Not an OSError: `except OSError` is how a caller says "no network" and carries on.
    assert not issubclass(noresolver.ResolverRefused, OSError)
    # Recorded for conftest's verdict; taken here, or this test would be failed by it.
    assert noresolver.take() == ["api.github.com", "nowhere.example"]
    assert noresolver.take() == []


@pytest.mark.parametrize("host", [None, "", "localhost", "LOCALHOST.", "127.0.0.1", "127.0.1.1",
                                  "::1", "[::1]", "0.0.0.0", "::", b"localhost"])
def test_names_that_ask_no_resolver(host):
    assert noresolver.resolver_free(host) is True


@pytest.mark.parametrize("host", ["testserver", "gb.invalid", "ollama.local", "api.github.com",
                                  "host.docker.internal", "foo.localhost", "10.0.0.5",
                                  "192.168.1.20", "2001:db8::1", "c", b"example.com"])
def test_names_that_are_refused(host):
    """A non-loopback literal asks no resolver either, but nothing in the suite has a reason
    to reach one: it is refused with the names."""
    assert noresolver.resolver_free(host) is False


def test_localhost_and_loopback_literals_still_resolve():
    assert socket.getaddrinfo is noresolver.guarded_getaddrinfo
    assert {i[4][0] for i in socket.getaddrinfo("127.0.0.1", 80)} == {"127.0.0.1"}
    assert {i[4][0] for i in socket.getaddrinfo("localhost", 80)} & {"127.0.0.1", "::1"}
    assert noresolver.take() == []


@pytest.fixture()
def asked(monkeypatch):
    """Every host `socket.getaddrinfo` is asked for, before the guard judges it. The machine
    is given a hostname no loopback rule would let through."""
    hosts: list = []
    guarded = socket.getaddrinfo

    def counting(host, *a, **k):
        hosts.append(host)
        return guarded(host, *a, **k)

    monkeypatch.setattr(socket, "getaddrinfo", counting)
    monkeypatch.setattr(socket, "gethostname", lambda: "ci-runner-7.corp.example")
    return hosts


def test_an_app_start_asks_the_resolver_for_nothing(asked, client):
    """`client` starts the app after `asked` is counting. Before GRPH-2387 each start looked
    the machine hostname up twice (`seed_auto_names`, and the box certificate's names)."""
    assert tls_names.lookup is noresolver.no_lookup
    assert client.get("/health").status_code == 200
    assert [h for h in asked if not noresolver.resolver_free(h)] == []


def test_a_request_host_seen_for_the_first_time_asks_the_resolver_for_nothing(asked, client):
    """The box-certificate middleware offers each new Host to the name allowlist, and a
    dotted public name is checked by resolving it."""
    r = client.get("/health", headers={"Host": "first-seen.graphban.example"})
    assert r.status_code == 200
    assert [h for h in asked if not noresolver.resolver_free(h)] == []


def test_conftest_fails_the_test_that_asks_the_resolver(tmp_path):
    """THE CALL. The guard is only worth anything if conftest installs it and judges each
    test: a real pytest process, this repository's conftest, and four tests."""
    # Nothing above the inner rootdir is the inner run's business. This conftest fails the
    # run if it is ever loaded, which is what dropping `--confcutdir` does (GRPH-2393).
    (tmp_path / "conftest.py").write_text(
        "raise RuntimeError('the inner pytest looked above its --confcutdir')\n")
    root = tmp_path / "inner"
    root.mkdir()
    case = root / "test_resolver_case.py"
    case.write_text(textwrap.dedent('''
        import socket


        def test_asks_and_lets_the_refusal_out():
            socket.getaddrinfo("let-out.example", 443)


        def test_asks_and_swallows_the_refusal():
            try:
                socket.getaddrinfo("swallowed.example", 443)
            except Exception:
                pass


        def test_the_one_after_them_starts_clean():
            from tests import noresolver

            assert noresolver.take() == []


        def test_loopback_is_not_a_lookup():
            assert socket.getaddrinfo("127.0.0.1", 80)
    '''))
    env = dict(os.environ)
    # Its own database and no xdist worker identity: this is a second, serial pytest.
    env["DATABASE_URL"] = f"sqlite:///{tmp_path / 'inner.db'}"
    for name in ("PYTEST_XDIST_WORKER", "PYTEST_XDIST_WORKER_COUNT", "GRAPHBAN_TEST_SHARD",
                 "GB_SCHEMA_PROBE_DIR", "GB_STACKDUMP_DIR", "PYTEST_CURRENT_TEST"):
        env.pop(name, None)
    run = subprocess.run(
        [sys.executable, "-m", "pytest", "-q", "-p", "tests.conftest", "-p", "no:cacheprovider",
         "-p", "no:xdist", "--rootdir", str(root), "--confcutdir", str(root),
         "-c", os.devnull, str(case)],
        cwd=BACKEND, env=env, capture_output=True, text=True, timeout=240)
    out = run.stdout + run.stderr
    assert run.returncode == 1, out
    assert "1 failed" in out and "3 passed" in out and "2 errors" in out, out
    # The one that let it out fails in its body, on the refusal, naming the host ...
    assert "ResolverRefused" in out and "'let-out.example'" in out, out
    # ... and the one that swallowed it is failed by conftest, naming its host.
    assert "ERROR" in out and "test_asks_and_swallows_the_refusal" in out, out
    assert "the test asked the real resolver for ['swallowed.example']" in out, out
