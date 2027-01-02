"""The outside reviewer's proxy (GRPH-3053, P149): the one way out of its network.

An outside review runs in a container on a network with no route to anything
(`outside_container`). This file, run as a script in a second container on that network and
an ordinary one, is the only door: a small CONNECT/HTTP proxy that lets through named
`host:port` pairs — the model provider, Graphban, and the package sites a project admin
listed — and nothing else. A listed name that resolves to a local network address is refused
as well (except Graphban's own, which may live on the builder's network), and the proxy
connects to the address it checked, so a second lookup cannot swap in a local one.

It is a network door of its own (`tests/test_client.py` pins the set) because it is not the
supervisor: it runs only inside the proxy container, as `nobody`, with no credential in its
environment — no Graphban key, no model token, no seat. It never talks to Graphban for
itself; it relays bytes for the reviewer. The supervisor imports the pure rules from here
(`proxy_decision`, `split_target`) and never calls `serve_proxy`.

Standard library only, and no import from `gbfleet`: the proxy container mounts this one
file into a bare Python image.
"""
from __future__ import annotations

import ipaddress
import os
import socket
import threading
from typing import Callable, Iterable

PROXY_PORT = 3128


def split_url(raw: str) -> tuple[str, str, int | None, str]:
    """`(scheme, host, port or None, path-and-query)` of an absolute URL, read by hand: no
    request library is imported here or by the supervisor's side of the container."""
    scheme, _, rest = raw.strip().partition("://")
    cut = min((i for i in (rest.find(c) for c in "/?#") if i >= 0), default=len(rest))
    authority, tail = rest[:cut].rpartition("@")[2], rest[cut:].partition("#")[0]
    if authority.startswith("["):  # [v6]:port
        host, _, after = authority[1:].partition("]")
        port = after.lstrip(":")
    else:
        host, sep, port = authority.rpartition(":")
        if not sep:
            host, port = authority, ""
    if tail.startswith("?"):
        tail = "/" + tail
    return scheme.lower(), host.lower(), int(port) if port.isdigit() else None, tail


def split_target(text: str, default_port: int = 443) -> tuple[str, int]:
    raw = text.strip()
    if "://" in raw:
        scheme, host, port, _rest = split_url(raw)
        return host, port or (80 if scheme == "http" else 443)
    if raw.startswith("["):  # [v6]:port
        host, _, rest = raw[1:].partition("]")
        return host.lower(), int(rest.lstrip(":") or default_port)
    host, sep, port = raw.rpartition(":")
    if sep and port.isdigit() and host:
        return host.lower(), int(port)
    return raw.lower(), default_port


def is_local_address(ip: str) -> bool:
    """A loopback, private, link-local, shared or otherwise non-public address."""
    try:
        addr = ipaddress.ip_address(ip.split("%")[0])
    except ValueError:
        return True  # unreadable is not public
    if isinstance(addr, ipaddress.IPv6Address) and addr.ipv4_mapped:
        addr = addr.ipv4_mapped
    return not addr.is_global or addr.is_multicast


def proxy_decision(host: str, port: int, allowed: Iterable[str], *,
                   exempt: Iterable[str] = (),
                   resolve: Callable[[str, int], list[str]] | None = None) -> tuple[str, str]:
    """`(ip to connect to, "")` when the proxy lets `host:port` through, else `("", why)`.

    Allowed only when the pair is listed by NAME, and — unless it is in `exempt` (Graphban's
    own address) — every address the name resolves to is public. The proxy connects to the
    address it checked, so a second lookup cannot swap in a local one."""
    target = f"{host.lower()}:{port}"
    if target not in {t.lower() for t in allowed}:
        return "", f"{target} is not on the outside review's allow list"
    resolve = resolve or _resolve
    try:
        ips = resolve(host, port)
    except OSError as exc:
        return "", f"{target} did not resolve ({type(exc).__name__})"
    if not ips:
        return "", f"{target} did not resolve"
    if target in {t.lower() for t in exempt}:
        return ips[0], ""
    local = [ip for ip in ips if is_local_address(ip)]
    if local:
        return "", f"{target} resolves to a local network address ({local[0]}), which is refused"
    return ips[0], ""


def _resolve(host: str, port: int) -> list[str]:
    return list(dict.fromkeys(
        str(info[4][0]) for info in socket.getaddrinfo(host, port, type=socket.SOCK_STREAM)))


# ---- the proxy itself (runs inside the proxy container) ------------------------------------

def _pipe(a: socket.socket, b: socket.socket) -> None:
    try:
        while (chunk := a.recv(65536)):
            b.sendall(chunk)
    except OSError:
        pass
    finally:
        for s in (a, b):
            try:
                s.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass


def _handle(conn: socket.socket, allowed: list[str], exempt: list[str]) -> None:
    head = b""
    while b"\r\n\r\n" not in head and len(head) < 65536:
        chunk = conn.recv(4096)
        if not chunk:
            conn.close()
            return
        head += chunk
    line, _, rest = head.partition(b"\r\n")
    try:
        method, target, version = line.decode("latin-1").split(" ", 2)
    except ValueError:
        conn.close()
        return
    if method.upper() == "CONNECT":
        host, port = split_target(target)
        forward = b""
    else:
        _scheme, host, named, path = split_url(target)
        port = named or 80
        forward = f"{method} {path or '/'} {version}\r\n".encode("latin-1") + rest
    ip, why = proxy_decision(host, port, allowed, exempt=exempt)
    if not ip:
        conn.sendall(f"HTTP/1.1 403 Forbidden\r\nContent-Length: {len(why)}\r\n\r\n{why}"
                     .encode())
        conn.close()
        return
    try:
        up = socket.create_connection((ip, port), timeout=30)
    except OSError:
        conn.sendall(b"HTTP/1.1 502 Bad Gateway\r\nContent-Length: 0\r\n\r\n")
        conn.close()
        return
    up.settimeout(None)
    if forward:
        up.sendall(forward)
    else:
        conn.sendall(b"HTTP/1.1 200 Connection established\r\n\r\n")
    threading.Thread(target=_pipe, args=(up, conn), daemon=True).start()
    _pipe(conn, up)


def serve_proxy(port: int = PROXY_PORT, *, allowed: list[str], exempt: list[str]) -> None:
    srv = socket.create_server(("0.0.0.0", port))  # nosec B104 - only on the reviewer's network
    while True:
        conn, _ = srv.accept()
        threading.Thread(target=_handle, args=(conn, allowed, exempt), daemon=True).start()


if __name__ == "__main__":  # the proxy container: `python -I outside_proxy.py proxy`
    import sys

    if sys.argv[1:] == ["proxy"]:
        def _list(name: str) -> list[str]:
            return [t for t in os.environ.get(name, "").split(",") if t]
        serve_proxy(allowed=_list("GBFLEET_PROXY_ALLOW"), exempt=_list("GBFLEET_PROXY_EXEMPT"))
