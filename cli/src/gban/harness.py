"""`gban harness serve` — the host-side bridge to a local harness (GRPH-P106 Bridge).

This module holds the bridge's **token and port** half (GRPH-2052):

- A per-bridge token, minted at install and handed to the server as the credential's key.
  Every request is checked against it BEFORE anything else happens — a request without it
  never reaches a harness, so a port somebody forwards to the internet by hand is still
  guarded.
- A health call that answers only with the token, so `gban doctor` can tell "our bridge is
  running" from "something else holds the port". Process presence alone cannot: any
  process can listen on a port.
- A bind that never moves: if the port is taken, the bridge exits naming the port and the
  process holding it.
"""
from __future__ import annotations

import errno
import hmac
import json
import secrets
import shutil
import socket
import subprocess  # nosec B404 - fixed argv, no shell
import sys
import urllib.error
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

from gban import config

#: Chosen not to clash with what docker-compose.yml publishes (5432, 8000, 8080); the same
#: default the machine report probes (GRPH-2040 `machine.BRIDGE_DEFAULT_PORT`).
DEFAULT_PORT = 18765
DEFAULT_HOST = "127.0.0.1"
#: The health route's answer carries this, so a stranger answering 200 is not "ours".
SERVICE = "gban-harness"
HEALTH_PATH = "/health"


# --------------------------------------------------------------------------- token


def state_path() -> Path:
    return config.home() / "harness.json"


def _state() -> dict:
    return config._read(state_path())


def stored_token() -> str:
    return str(_state().get("token") or "")


def stored_port() -> int:
    try:
        return int(_state().get("port") or DEFAULT_PORT)
    except (TypeError, ValueError):
        return DEFAULT_PORT


def mint_token(port: int | None = None) -> str:
    """A fresh token, stored owner-only. Called at install; the value becomes the
    `local_harness` credential's key on the server."""
    token = "gbh_" + secrets.token_urlsafe(32)
    payload = _state()
    payload["token"] = token
    if port is not None:
        payload["port"] = int(port)
    config._write(state_path(), payload)
    return token


def ensure_token(port: int | None = None) -> str:
    return stored_token() or mint_token(port)


def authorized(header: str | None, token: str) -> bool:
    """`Authorization: Bearer <token>`, compared in constant time. An empty configured
    token authorizes nothing — a bridge with no token is not an open bridge."""
    if not token or not header:
        return False
    scheme, _, value = header.strip().partition(" ")
    if scheme.lower() != "bearer":
        return False
    return hmac.compare_digest(value.strip().encode(), token.encode())


# --------------------------------------------------------------------------- port


class PortTaken(RuntimeError):
    def __init__(self, port: int, holder: str):
        self.port, self.holder = port, holder
        super().__init__(f"port {port} is already in use by {holder}; the bridge does not "
                         f"move to another port — stop that process or configure another port")


def port_holder(port: int) -> str:
    """Who is listening on `port`, as `<command> (pid N)`, or why we cannot say."""
    lsof = shutil.which("lsof")
    if lsof:
        try:
            done = subprocess.run([lsof, "-nP", f"-iTCP:{port}", "-sTCP:LISTEN", "-Fpc"],  # nosec B603
                                  capture_output=True, text=True, timeout=10)
        except (OSError, subprocess.SubprocessError):
            done = None
        if done is not None and done.stdout:
            pid = cmd = ""
            for row in done.stdout.splitlines():
                if row.startswith("p") and not pid:
                    pid = row[1:]
                elif row.startswith("c") and not cmd:
                    cmd = row[1:]
            if pid:
                return f"{cmd or 'unknown command'} (pid {pid})"
    return "another process (could not identify it: lsof found no listener it can name)"


def bind(host: str, port: int, handler) -> ThreadingHTTPServer:
    """The server, bound — or `PortTaken` naming the holder. Never a fallback port."""
    try:
        return _Server((host, port), handler)
    except OSError as exc:
        if exc.errno in (errno.EADDRINUSE, getattr(errno, "WSAEADDRINUSE", -1)):
            raise PortTaken(port, port_holder(port)) from exc
        raise


class _Server(ThreadingHTTPServer):
    # The default (True on POSIX) lets a second bind on macOS steal a port held by a
    # listener on a different address; a taken port must read as taken.
    allow_reuse_address = False
    daemon_threads = True


# --------------------------------------------------------------------------- serve


def make_handler(token: str, routes: dict | None = None):
    """A handler that refuses anything without the token before any route runs.

    `routes` maps (method, path) to `fn(body: dict) -> (status, payload)` — the request
    handling half of the bridge plugs in here. Health is built in.
    """
    table = dict(routes or {})

    class Handler(BaseHTTPRequestHandler):
        server_version = SERVICE

        def log_message(self, fmt, *args):  # quiet: a service log is not a terminal
            return

        def _send(self, status: int, payload: dict) -> None:
            body = json.dumps(payload).encode()
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def _dispatch(self, method: str) -> None:
            # FIRST: the token. Nothing below this line runs for an unauthenticated caller.
            if not authorized(self.headers.get("Authorization"), token):
                self._send(401, {"error": {"type": "unauthorized",
                                           "message": "missing or wrong bridge token"}})
                return
            path = self.path.split("?", 1)[0]
            if method == "GET" and path == HEALTH_PATH:
                self._send(200, {"service": SERVICE, "ok": True})
                return
            fn = table.get((method, path))
            if fn is None:
                self._send(404, {"error": {"type": "not_found", "message": path}})
                return
            body: dict = {}
            length = int(self.headers.get("Content-Length") or 0)
            if length:
                try:
                    body = json.loads(self.rfile.read(length) or b"{}")
                except ValueError:
                    self._send(400, {"error": {"type": "bad_request", "message": "not JSON"}})
                    return
            status, payload = fn(body)
            self._send(status, payload)

        def do_GET(self):
            self._dispatch("GET")

        def do_POST(self):
            self._dispatch("POST")

    return Handler


def serve(host: str = DEFAULT_HOST, port: int | None = None, token: str | None = None,
          routes: dict | None = None, stream=None) -> int:
    """Run the bridge until interrupted. Exit 1, naming the port and its holder, when the
    port is taken; exit 1 when no token is configured."""
    stream = stream or sys.stderr
    port = stored_port() if port is None else port
    token = stored_token() if token is None else token
    if not token:
        print("gban harness: no bridge token — install the bridge first (it mints one)",
              file=stream)
        return 1
    try:
        server = bind(host, port, make_handler(token, routes))
    except PortTaken as exc:
        print(f"gban harness: {exc}", file=stream)
        return 1
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()
    return 0


# --------------------------------------------------------------------------- health

RUNNING, NOT_RUNNING, TAKEN, BAD_TOKEN = "running", "not_running", "taken", "bad_token"


def _is_ours(status: int, raw: bytes) -> bool:
    try:
        got = json.loads(raw or b"{}")
    except ValueError:
        return False
    if not isinstance(got, dict):
        return False
    if status == 200:
        return got.get("service") == SERVICE and got.get("ok") is True
    # Our own 401 shape: a bridge that is ours but holds a different token.
    err = got.get("error")
    return status == 401 and isinstance(err, dict) and err.get("type") == "unauthorized"


def health(port: int, token: str, host: str = DEFAULT_HOST, timeout: float = 3.0) -> str:
    """What is on `port`: our bridge (RUNNING), nothing (NOT_RUNNING), our bridge with a
    token that does not match ours (BAD_TOKEN), or something else (TAKEN).

    Only a token-authenticated health answer is RUNNING. A listener that answers anything
    else — a different HTTP server, a raw TCP socket, garbage — is TAKEN."""
    req = urllib.request.Request(  # noqa: S310 - fixed http URL built here, never a caller scheme
        f"http://{host}:{port}{HEALTH_PATH}",
        headers={"Authorization": f"Bearer {token}"})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:  # nosec B310 - http only
            return RUNNING if _is_ours(resp.status, resp.read()) else TAKEN
    except urllib.error.HTTPError as exc:
        body = exc.read() if hasattr(exc, "read") else b""
        if exc.code == 401 and _is_ours(401, body):
            return BAD_TOKEN
        return TAKEN
    except urllib.error.URLError as exc:
        reason = getattr(exc, "reason", None)
        if isinstance(reason, ConnectionRefusedError) or (
                isinstance(reason, OSError) and reason.errno == errno.ECONNREFUSED):
            return NOT_RUNNING
        return TAKEN if _listening(host, port) else NOT_RUNNING
    except (OSError, ValueError):
        # Connected but the reply was not HTTP (a raw socket, a protocol mismatch).
        return TAKEN if _listening(host, port) else NOT_RUNNING


def _listening(host: str, port: int, timeout: float = 1.0) -> bool:
    try:
        with socket.create_connection((host, port), timeout=timeout):
            return True
    except OSError:
        return False


def external_addresses() -> list[str]:
    """This machine's non-loopback IPv4 addresses that another machine could dial: the
    default-route interface and whatever the hostname resolves to."""
    found: list[str] = []
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
            s.connect(("192.0.2.1", 9))  # TEST-NET-1; UDP connect sends nothing
            found.append(s.getsockname()[0])
    except OSError:
        pass
    try:
        for info in socket.getaddrinfo(socket.gethostname(), None, socket.AF_INET):
            found.append(info[4][0])
    except OSError:
        pass
    out: list[str] = []
    for addr in found:
        # Filtering it OUT of a list of dialable addresses, never binding to it.
        if addr.startswith("127.") or addr == "0.0.0.0" or addr in out:  # nosec B104
            continue
        out.append(addr)
    return out


def reachable_from_outside(port: int) -> list[str]:
    """The external addresses on which `port` accepts a connection."""
    return [a for a in external_addresses() if _listening(a, port)]
