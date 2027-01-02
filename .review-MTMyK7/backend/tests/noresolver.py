"""The suite does not ask the runner's resolver for a name (GRPH-2387).

Measured on SQLite shard 3/3 at 5ebb18df with `socket.getaddrinfo` counted: 1,633 real
lookups in the one shard. Nearly all were the machine hostname, asked for twice at every app
start (`tls_names.interface_addresses`), on the event-loop thread; the rest were tests that
named a host which does not exist (`ollama.local`, `gb.invalid`, `api.github.com` from a
test that stubbed half of a client) and waited for the resolver to say so — 5.01s for one
of them. On a box whose resolver is slow or absent each of those waits for the resolver's
own timeout, so the suite's time depended on the network of the machine it ran on.

Two things here, both installed by `conftest.py`:

- `guarded_getaddrinfo` replaces `socket.getaddrinfo` for the whole process. `localhost`
  and loopback literals pass through to the real one (Postgres on `localhost`, the stub
  servers on 127.0.0.1); any other host raises `ResolverRefused` naming it. That is
  deliberately NOT an `OSError`: most callers swallow an `OSError` as "no network" and carry
  on, which is how these lookups went unnoticed. A refusal that is swallowed anyway is still
  recorded, and conftest's `_no_name_resolution` fails the test that made it (`take()`).
- The app's own lookups go through one seam, `tls_names.lookup`: the machine hostname at app
  start, and a request `Host` the first time it is seen. `install()` replaces it with
  `no_lookup`: no addresses. The stub carries the real function as `__wrapped__`;
  `test_tls_names.py` restores it and runs it against a fake resolver.

What this does not see: a `socket.connect(("name", port))` on a raw socket resolves inside C
and never calls `socket.getaddrinfo`. `socket.create_connection`, asyncio, httpx, urllib and
smtplib all go through it.
"""
from __future__ import annotations

import ipaddress
import socket

_REAL_GETADDRINFO = socket.getaddrinfo
_refused: list[str] = []


class ResolverRefused(RuntimeError):
    """A test asked the real resolver for a name."""


def resolver_free(host) -> bool:
    """True when resolving `host` asks no resolver: no host, `localhost`, a loopback literal.

    Not `*.localhost`: the app treats it as loopback, but whether a resolver answers it
    without asking the network is the platform's choice."""
    if host is None:  # passive / any-address
        return True
    if isinstance(host, bytes):
        host = host.decode("ascii", "replace")
    name = str(host).strip("[]").split("%", 1)[0].lower().rstrip(".")
    if name in ("", "localhost"):
        return True
    try:
        ip = ipaddress.ip_address(name)
    except ValueError:
        return False
    return ip.is_loopback or ip.is_unspecified


def guarded_getaddrinfo(host, *args, **kwargs):
    if not resolver_free(host):
        _refused.append(str(host))
        raise ResolverRefused(
            f"the test suite asked the real resolver for {host!r} (GRPH-2387): stub the lookup "
            "or the client that makes it; only localhost and loopback literals resolve here")
    return _REAL_GETADDRINFO(host, *args, **kwargs)


def no_lookup(name: str) -> list[str]:
    """`tls_names.lookup` for the suite: no name resolves. `__wrapped__` is the real one."""
    return []


def install() -> None:
    """Idempotent: pytest can load conftest more than once."""
    socket.getaddrinfo = guarded_getaddrinfo
    from app.services import tls_names

    if tls_names.lookup is not no_lookup:
        no_lookup.__wrapped__ = tls_names.lookup
        tls_names.lookup = no_lookup


def take() -> list[str]:
    """The hosts refused since the last call, each once, and forget them."""
    hosts = sorted(set(_refused))
    _refused.clear()
    return hosts


def describe(hosts: list[str]) -> str:
    return (f"the test asked the real resolver for {hosts} (GRPH-2387). The lookup was refused "
            "and something swallowed the refusal; stub the lookup or the client that makes it. "
            "See tests/noresolver.py.")
