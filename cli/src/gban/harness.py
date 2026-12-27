"""`gban harness serve` — the host-side bridge to a local harness (GRPH-P106 Bridge).

This module holds the bridge's **token and port** half (GRPH-2052) and its **service and
binding** half (GRPH-2054):

- A per-bridge token, minted at install and handed to the server as the credential's key.
  Every request is checked against it BEFORE anything else happens — a request without it
  never reaches a harness, so a port somebody forwards to the internet by hand is still
  guarded.
- A health call that answers only with the token, so `gban doctor` can tell "our bridge is
  running" from "something else holds the port". Process presence alone cannot: any
  process can listen on a port.
- A bind that never moves: if the port is taken, the bridge exits naming the port and the
  process holding it.
- Loopback and the Docker host gateway, never a public interface. On Docker Desktop (macOS,
  Windows) `host.docker.internal` already reaches the host's loopback, so the bridge binds
  loopback only; on Linux it binds loopback plus the Docker bridge address (host-only),
  re-resolved on every start. A wildcard, a LAN or a Wi-Fi address is refused before any
  socket is opened — configured or passed, it does not start.
- A user-level service (launchd / systemd, like the code map service) that restarts the
  bridge whenever it exits non-zero, so an address that is not up yet (Docker restarting,
  an interface change) recovers on the next try without a person.

And its **request handling** half (GRPH-2053): `POST /v1/chat/completions` runs the named
harness once in print mode (tools off, empty directory, no session) through a small adapter
per harness, one request at a time per harness behind a short queue (a full queue answers 503 busy),
and answers a chat completion with usage
only when the harness reported it — or a typed provider error, never an empty answer.
"""
from __future__ import annotations

import contextlib
import errno
import hmac
import ipaddress
import json
import os
import plistlib
import shlex
import secrets
import shutil
import socket
import subprocess  # nosec B404 - fixed argv, no shell
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

from gban import config, output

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
    """A fresh token, stored owner-only. Called at install, or by `serve` when none is
    stored (GRPH-2097); the value becomes the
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
        cls = _Server6 if ":" in host else _Server
        return cls((host, port), handler)
    except OSError as exc:
        if exc.errno in (errno.EADDRINUSE, getattr(errno, "WSAEADDRINUSE", -1)):
            raise PortTaken(port, port_holder(port)) from exc
        raise


class _Server(ThreadingHTTPServer):
    # The default (True on POSIX) lets a second bind on macOS steal a port held by a
    # listener on a different address; a taken port must read as taken.
    allow_reuse_address = False
    daemon_threads = True


class _Server6(_Server):
    address_family = socket.AF_INET6


# --------------------------------------------------------------------------- binding


class Refused(RuntimeError):
    """The bridge will not start bound as asked; says which address and why."""


#: Addresses that mean "every interface". Refused by name, never bound.
WILDCARDS = frozenset({"", "0.0.0.0", "::", "*", "[::]", "0:0:0:0:0:0:0:0"})  # nosec B104


def _on_linux(platform: str | None = None) -> bool:
    return (platform or sys.platform).startswith("linux")


def _cmd_out(argv: list[str]) -> str:
    exe = shutil.which(argv[0])
    if not exe:
        return ""
    try:
        done = subprocess.run([exe, *argv[1:]], capture_output=True, text=True,  # nosec B603
                              timeout=10, check=False)
    except (OSError, subprocess.SubprocessError):
        return ""
    return done.stdout if done.returncode == 0 else ""


def docker_gateway(run=_cmd_out) -> str:
    """The Docker bridge's host-side address on Linux (`docker0`, what `host-gateway`
    maps `host.docker.internal` to), or "" when Docker has no bridge up right now.

    Read fresh each call — the bridge calls it on every start, so a Docker restart that
    moved the bridge is picked up by the next start rather than pinned at install."""
    out = run(["ip", "-4", "-o", "addr", "show", "dev", "docker0"])
    for word in out.split():
        if "/" in word:
            addr = word.split("/", 1)[0]
            if _ipv4(addr):
                return addr
    out = run(["docker", "network", "inspect", "bridge", "--format",
               "{{range .IPAM.Config}}{{.Gateway}} {{end}}"])
    for word in out.split():
        if _ipv4(word):
            return word
    return ""


def _ipv4(text: str) -> bool:
    try:
        return isinstance(ipaddress.ip_address(text), ipaddress.IPv4Address)
    except ValueError:
        return False


def _loopback(host: str) -> bool:
    if host == "localhost":
        return True
    try:
        return ipaddress.ip_address(host.strip("[]")).is_loopback
    except ValueError:
        return False


def configured_hosts() -> list[str]:
    got = _state().get("hosts")
    if isinstance(got, str):
        got = [got]
    return [str(h).strip() for h in got] if isinstance(got, list) else []


def bind_hosts(hosts: list[str] | None = None, platform: str | None = None,
               gateway=docker_gateway) -> list[str]:
    """The addresses to bind, checked. `hosts` (or the configured `hosts`) when given,
    otherwise the platform default: loopback on Docker Desktop, loopback plus the Docker
    bridge address on Linux.

    Raises `Refused` for a wildcard, for any address that is neither loopback nor the
    Docker gateway, and on Linux when the gateway cannot be resolved for a default bind
    (the service retries; Docker may not be up yet)."""
    linux = _on_linux(platform)
    wanted = [h for h in (hosts if hosts else configured_hosts())]
    gw = ""
    if not wanted:
        wanted = [DEFAULT_HOST]
        if linux:
            gw = gateway()
            if not gw:
                raise Refused("no Docker bridge address (docker0) on this machine right now, "
                              "so the server's container cannot reach the bridge; the service "
                              "retries until Docker is up. To bind loopback only, configure "
                              "hosts=[\"127.0.0.1\"]")
            wanted.append(gw)
    out: list[str] = []
    for raw in wanted:
        host = "127.0.0.1" if raw == "localhost" else raw.strip()
        if host in WILDCARDS:
            raise Refused(f"refusing to bind {raw or '(empty)'}: that is every interface, "
                          f"including LAN and Wi-Fi. The bridge binds loopback and the Docker "
                          f"gateway only")
        if not _loopback(host):
            if linux and not gw:
                gw = gateway()
            if not (linux and gw and host == gw):
                where = (f"the Docker gateway here is {gw}" if gw else
                         "there is no Docker gateway to bind" if linux else
                         "on Docker Desktop host.docker.internal already reaches loopback")
                raise Refused(f"refusing to bind {host}: not loopback and not the Docker "
                              f"gateway ({where}). The bridge never listens on a LAN or "
                              f"public interface")
        if host not in out:
            out.append(host)
    return out


# --------------------------------------------------------------------------- serve


def _route(table: dict, method: str, path: str):
    """(fn, path params) for a request: an exact route first, then a `{param}` template."""
    fn = table.get((method, path))
    if fn is not None:
        return fn, {}
    parts = path.strip("/").split("/")
    for (m, pattern), candidate in table.items():
        if m != method or "{" not in pattern:
            continue
        want = pattern.strip("/").split("/")
        if len(want) != len(parts):
            continue
        params = {}
        for w, got in zip(want, parts):
            if w.startswith("{") and w.endswith("}"):
                if not got:
                    break
                params[w[1:-1]] = urllib.parse.unquote(got)
            elif w != got:
                break
        else:
            return candidate, params
    return None, {}


# A body the bridge will not use is still read before it answers, up to this many bytes.
DRAIN_LIMIT = 1 << 20


def make_handler(token: str, routes: dict | None = None):
    """A handler that refuses anything without the token before any route runs.

    `routes` maps (method, path) to `fn(body: dict) -> (status, payload)` — the request
    handling half of the bridge plugs in here. Health is built in. A path segment written
    `{name}` matches any one segment, and its value reaches `fn` as `body[name]`.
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
            for name, value in self._busy_headers(payload):
                self.send_header(name, value)
            self.end_headers()
            self.wfile.write(body)

        def _dispatch(self, method: str) -> None:
            # FIRST: the token. Nothing below this line runs for an unauthenticated caller.
            if not authorized(self.headers.get("Authorization"), token):
                self._drain()
                self._send(401, {"error": {"type": "unauthorized",
                                           "message": "missing or wrong bridge token"}})
                return
            path = self.path.split("?", 1)[0]
            if method == "GET" and path == HEALTH_PATH:
                self._drain()
                self._send(200, {"service": SERVICE, "ok": True})
                return
            fn, params = _route(table, method, path)
            if fn is None:
                self._drain()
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
            if params:
                body = {**(body if isinstance(body, dict) else {}), **params}
            status, payload = fn(body)
            self._send(status, payload)

        def _drain(self) -> None:
            """Read and discard a body we will not use, before answering (GRPH-2231).

            Closing a socket that still holds unread request bytes makes the kernel send
            RST instead of FIN; on Windows the client then sees WinError 10053/10054 in
            place of our answer. At most DRAIN_LIMIT bytes are read — an unauthenticated
            caller does not get to make us read without end — and past that the
            connection is closed anyway."""
            try:
                length = int(self.headers.get("Content-Length") or 0)
            except ValueError:
                length = 0
            if length > DRAIN_LIMIT:
                self.close_connection = True
                return
            while length > 0:
                chunk = self.rfile.read(min(length, 65536))
                if not chunk:
                    break
                length -= len(chunk)

        def _busy_headers(self, payload: dict) -> list[tuple[str, str]]:
            err = payload.get("error") if isinstance(payload, dict) else None
            if isinstance(err, dict) and err.get("type") == BUSY:
                return [("Retry-After", str(BUSY_RETRY_AFTER))]
            return []

        def do_GET(self):
            self._dispatch("GET")

        def do_POST(self):
            self._dispatch("POST")

    return Handler


def serve(host: str | None = None, port: int | None = None, token: str | None = None,
          routes: dict | None = None, stream=None, hosts: list[str] | None = None,
          platform: str | None = None, gateway=docker_gateway, ready=None,
          out=None) -> int:
    """Run the bridge until interrupted, on every address `bind_hosts` allows.

    With no stored token it mints one first (GRPH-2097) — the same `ensure_token`, state
    file and mode `install` uses — and says so on `out` (stdout), naming the state file and
    never the token. The UI names `gban harness serve` as the way to start the bridge, so it
    must work on a machine that never ran `install`.

    Exit 1 — and the service starts it again — when an explicit token is empty, an address
    is refused, the port is taken (naming its holder) or an address cannot be bound yet.
    `ready(servers)` is called once everything is bound (tests stop the bridge with it)."""
    stream = stream or sys.stderr
    explicit_port = port
    port = stored_port() if port is None else port
    if token is None:
        token = stored_token()
        if not token:
            token = ensure_token(explicit_port)
            output.progress(f"gban harness: minted a new bridge token, stored in {state_path()}",
                            out or sys.stdout)
    if not token:
        output.fail("gban harness serve did not start.", "no bridge token",
                    output.Step("gban harness install", "install the bridge, which mints one"),
                    stream=stream)
        return 1
    try:
        addrs = bind_hosts([host] if host else hosts, platform=platform, gateway=gateway)
    except Refused as exc:
        output.fail("gban harness serve did not start.", str(exc),
                    "fix what it names, then start the bridge again", stream=stream)
        return 1
    handler = make_handler(token, chat_routes() if routes is None else routes)
    servers: list[ThreadingHTTPServer] = []
    try:
        for addr in addrs:
            servers.append(bind(addr, port, handler))
    except PortTaken as exc:
        output.fail("gban harness serve did not start.", str(exc),
                    "stop what holds the port, or install the bridge on another one",
                    stream=stream)
        _close(servers)
        return 1
    except OSError as exc:
        # EADDRNOTAVAIL: the gateway went away between resolving and binding. Exit non-zero
        # and let the service retry; never fall back to another address.
        output.fail("gban harness serve did not start.",
                    f"cannot bind {addr}:{port}: {exc.strerror or exc}",
                    "the service tries again; check that the address is up", stream=stream)
        _close(servers)
        return 1
    output.progress(f"gban harness: listening on {', '.join(f'{a}:{port}' for a in addrs)}",
                    stream)
    threads = [threading.Thread(target=s.serve_forever, daemon=True) for s in servers[1:]]
    for t in threads:
        t.start()
    if ready is not None:
        ready(servers)
    try:
        servers[0].serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        _close(servers, serving=True)
    return 0


def _close(servers, serving: bool = False) -> None:
    """Close every bound socket. `serving`: the extra servers run `serve_forever` in a
    thread and must be stopped first (shutdown on one that never served would block)."""
    for i, s in enumerate(servers):
        if serving and i:
            s.shutdown()
        s.server_close()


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


def reachable_from_outside(port: int, platform: str | None = None) -> list[str]:
    """The external addresses on which `port` accepts a connection. The Docker gateway is
    host-only and bound on purpose on Linux, so it is never counted as outside."""
    gw = docker_gateway() if _on_linux(platform) else ""
    return [a for a in external_addresses() if a != gw and _listening(a, port)]


# --------------------------------------------------------------------------- service
#
# Installed the same way as the code map service (`codemap_service`): one user-level unit, a
# launchd LaunchAgent on macOS, a systemd user service on Linux. Unlike the code map it is a
# long-running server, so the supervisor keeps it alive: it starts at login and is started
# again whenever it exits non-zero — an address not up yet, a taken port, a Docker restart
# that moved the bridge. The token never goes in the unit: `serve` reads it from the
# owner-only state file.

LABEL = "dev.graphban.harness"
UNIT = "gban-harness.service"
RESTART_SECONDS = 10


def service_kind(platform: str | None = None) -> str:
    platform = platform or sys.platform
    if platform == "darwin":
        if shutil.which("launchctl"):
            return "launchd"
        raise Refused("no launchctl on PATH")
    if platform.startswith("linux"):
        if shutil.which("systemctl"):
            return "systemd"
        raise Refused("no systemctl on PATH; this box has no systemd to hand a unit to")
    raise Refused(f"no user-level service manager supported on {platform} "
                  "(launchd and systemd only); run `gban harness serve` by hand")


def unit_path(kind: str) -> Path:
    if kind == "launchd":
        return Path.home() / "Library" / "LaunchAgents" / f"{LABEL}.plist"
    return Path.home() / ".config" / "systemd" / "user" / UNIT


def log_paths() -> tuple[Path, Path]:
    return config.home() / "harness.out.log", config.home() / "harness.err.log"


def _gban_argv() -> list[str]:
    running = Path(sys.argv[0])
    if running.name.startswith("gban") and running.is_file() and os.access(running, os.X_OK):
        return [str(running.resolve())]
    found = shutil.which("gban")
    if found:
        return [str(Path(found).resolve())]
    return [sys.executable, "-m", "gban.cli"]


def serve_argv(gban: list[str] | None = None) -> list[str]:
    return [*(gban or _gban_argv()), "harness", "serve"]


def render_launchd(argv: list[str], path_env: str) -> bytes:
    out, err = log_paths()
    job = {
        "Label": LABEL,
        "ProgramArguments": argv,
        "RunAtLoad": True,
        # Started again whenever it exits non-zero (could not bind); a clean stop stays down.
        "KeepAlive": {"SuccessfulExit": False},
        "ThrottleInterval": RESTART_SECONDS,
        "StandardOutPath": str(out),
        "StandardErrorPath": str(err),
        "EnvironmentVariables": {"PATH": path_env},
    }
    return plistlib.dumps(job, sort_keys=True)


def render_systemd(argv: list[str], path_env: str) -> str:
    out, err = log_paths()
    return f"""[Unit]
Description=Graphban harness bridge (loopback and the Docker gateway only)
After=network-online.target
Wants=network-online.target
# Never give up: a Docker bridge that is down for an hour is retried for an hour.
StartLimitIntervalSec=0

[Service]
Type=simple
Environment=PATH={path_env}
ExecStart={' '.join(shlex.quote(a) for a in argv)}
Restart=on-failure
RestartSec={RESTART_SECONDS}
StandardOutput=append:{out}
StandardError=append:{err}

[Install]
WantedBy=default.target
"""


def _svc_run(cmd: list[str], timeout: float = 20.0) -> tuple[int, str]:
    exe = shutil.which(cmd[0])
    if not exe:
        return 1, f"{cmd[0]} not on PATH"
    try:
        done = subprocess.run([exe, *cmd[1:]], capture_output=True, text=True,  # nosec B603
                              timeout=timeout, check=False)
    except (OSError, subprocess.SubprocessError) as exc:
        return 1, str(exc)
    return done.returncode, (done.stdout + done.stderr).strip()


def _gui_domain() -> str:
    getuid = getattr(os, "getuid", None)
    return f"gui/{getuid() if getuid else 0}"


def install(port: int | None = None, hosts: list[str] | None = None, kind: str = "",
            path_env: str | None = None, gban: list[str] | None = None,
            run=_svc_run, platform: str | None = None,
            gateway=docker_gateway) -> tuple[Path, list[str]]:
    """Mint (or keep) the token, store port and hosts, write and load the unit.

    The hosts are checked here as well as at every start, so a wildcard or a LAN address
    is refused at install rather than discovered as a crash loop. On Linux the gateway is
    NOT required at install: Docker may be down, and the service retries."""
    kind = kind or service_kind(platform)
    path_env = os.environ.get("PATH", "") if path_env is None else path_env
    if not path_env.strip():
        raise Refused("PATH is empty in this shell; the unit would not find the harness. "
                      "Run the install from a shell with your normal PATH")
    if hosts:
        bind_hosts(hosts, platform=platform, gateway=gateway)
    ensure_token(port)
    payload = _state()
    if port is not None:
        payload["port"] = int(port)
    if hosts:
        payload["hosts"] = list(hosts)
    else:
        payload.pop("hosts", None)
    config._write(state_path(), payload)
    argv = serve_argv(gban)
    unit = unit_path(kind)
    unit.parent.mkdir(parents=True, exist_ok=True)
    config.home().mkdir(parents=True, exist_ok=True)
    token = stored_token()
    data = render_launchd(argv, path_env) if kind == "launchd" else render_systemd(argv, path_env).encode()
    if token and token in data.decode("utf-8", "replace"):
        raise Refused("refusing to write a unit that contains the bridge token itself")
    unit.write_bytes(data)
    warnings: list[str] = []
    if kind == "launchd":
        run(["launchctl", "bootout", f"{_gui_domain()}/{LABEL}"])
        code, out = run(["launchctl", "bootstrap", _gui_domain(), str(unit)])
        if code != 0:  # bootout is asynchronous; one retry
            code, out = run(["launchctl", "bootstrap", _gui_domain(), str(unit)])
    else:
        run(["systemctl", "--user", "daemon-reload"])
        code, out = run(["systemctl", "--user", "enable", "--now", UNIT])
        if code == 0:
            # A reinstall over a running bridge must pick up a new port or hosts.
            run(["systemctl", "--user", "restart", UNIT])
    if code != 0:
        warnings.append(f"the service manager did not accept the unit: {out}")
    return unit, warnings


def uninstall(kind: str = "", run=_svc_run, platform: str | None = None) -> list[str]:
    """Stop and remove the unit. The token stays: the server's credential still holds it,
    and a reinstall should not silently break it."""
    kind = kind or service_kind(platform)
    if kind == "launchd":
        run(["launchctl", "bootout", f"{_gui_domain()}/{LABEL}"])
    else:
        run(["systemctl", "--user", "disable", "--now", UNIT])
    removed = []
    unit = unit_path(kind)
    if unit.exists():
        unit.unlink()
        removed.append(str(unit))
    if kind == "systemd":
        run(["systemctl", "--user", "daemon-reload"])
    return removed


def installed(kind: str = "", platform: str | None = None) -> bool:
    try:
        return unit_path(kind or service_kind(platform)).exists()
    except Refused:
        return False


#: What the setup step and the wizard row say when no harness CLI is on this computer
#: (GRPH-2120, GRPH-2125): one wording, so the terminal and the browser agree.
NO_HARNESS = "No locally installed harness detected"
#: How to add one after the install, in the summary beside NO_HARNESS.
ADD_LATER_WORDS = "none to offer yet"
ADD_LATER = ("install Claude Code or Grok on this computer and sign in, then run "
             "`gban harness install` (or `gban setup` again) — the server offers it from then on")
#: The command that fixes a harness that is installed but not signed in. Taken from what
#: each CLI says when it is signed out (fixtures/harness/*_not_signed_in.json).
SIGN_IN = {"claude": "run `claude` and type `/login`",
           "grok": "run `grok login` (`grok login --device-code` without a browser)"}


def wait_healthy(port: int, token: str, timeout: float = 15.0, check=None,
                 sleep=time.sleep, clock=time.monotonic) -> str:
    """Poll `health` until the just-loaded service answers, or `timeout` passes. Returns the
    last state. Only NOT_RUNNING is waited on: TAKEN and BAD_TOKEN will not change by
    waiting."""
    check = check or health
    end = clock() + timeout
    while True:
        state = check(port, token)
        if state != NOT_RUNNING or clock() >= end:
            return state
        sleep(0.5)


# --------------------------------------------------------------------------- requests
#
# The request-handling half (GRPH-2053). `POST /v1/chat/completions` takes an
# OpenAI-compatible request whose `model` names the harness, runs that harness ONCE in
# print mode with tools off and no repository (D4), and answers a chat completion.
#
# Stateless: every request is a fresh one-shot run in a fresh empty directory. Nothing —
# no session, no conversation, no context window — is carried from one request to the
# next; the server sends the whole message list every time.
#
# Usage is for the metering display only. It is copied from the harness's own report and
# is ABSENT when the harness reports none — never zeros, never a character-count estimate.

COMPLETIONS_PATH = "/v1/chat/completions"
DEFAULT_TIMEOUT = 120.0  # seconds; the server's call timeout for this provider sits above it
JSON_HINT = ("Respond with a single valid JSON object and nothing else: no prose, no "
             "markdown fences.")

#: Error types a provider error carries. `usage_limit` and `timeout` are distinct from a
#: broken harness on purpose: a person acts differently on each.
#: `busy` is the bridge's own queue being full (GRPH-2059): temporary, retryable.
USAGE_LIMIT, TIMEOUT, HARNESS_ERROR, NOT_SIGNED_IN, UNAVAILABLE, BUSY = (
    "usage_limit", "timeout", "harness_error", "not_signed_in", "harness_unavailable", "busy")
_STATUS = {USAGE_LIMIT: 429, TIMEOUT: 504, HARNESS_ERROR: 502, NOT_SIGNED_IN: 401,
           UNAVAILABLE: 503, BUSY: 503}


class HarnessError(RuntimeError):
    """A provider error, typed. Never an empty answer."""

    def __init__(self, kind: str, message: str):
        super().__init__(message)
        self.kind = kind

    @property
    def status(self) -> int:
        return _STATUS.get(self.kind, 502)

    def payload(self) -> dict:
        return {"error": {"type": self.kind, "message": str(self)}}


def configured_timeout() -> float:
    try:
        value = float(_state().get("timeout") or DEFAULT_TIMEOUT)
    except (TypeError, ValueError):
        return DEFAULT_TIMEOUT
    return value if value > 0 else DEFAULT_TIMEOUT


def _text_of(content) -> str:
    """A message's text: a string, or the text parts of an OpenAI content list."""
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        return "\n".join(str(p.get("text") or "") for p in content
                         if isinstance(p, dict) and p.get("type") == "text")
    return ""


def split_messages(body: dict) -> tuple[str, str]:
    """(system, prompt) from an OpenAI-compatible request.

    System messages join into the system prompt. One user message is the prompt as is;
    a longer exchange is rendered as a labelled transcript, since a print-mode run takes
    one prompt. A JSON-mode `response_format` appends a JSON-only instruction."""
    messages = body.get("messages")
    if not isinstance(messages, list) or not messages:
        raise HarnessError("bad_request", "messages must be a non-empty list")
    system, turns = [], []
    for m in messages:
        if not isinstance(m, dict):
            raise HarnessError("bad_request", "each message must be an object")
        role, text = str(m.get("role") or "user"), _text_of(m.get("content"))
        if role in ("system", "developer"):
            system.append(text)
        else:
            turns.append((role, text))
    if not turns:
        raise HarnessError("bad_request", "no user message")
    if len(turns) == 1 and turns[0][0] == "user":
        prompt = turns[0][1]
    else:
        prompt = "\n\n".join(f"{r.capitalize()}: {t}" for r, t in turns)
    fmt = body.get("response_format")
    if isinstance(fmt, dict) and fmt.get("type") in ("json_object", "json_schema"):
        prompt = f"{prompt}\n\n{JSON_HINT}"
    return "\n\n".join(s for s in system if s), prompt


def _usage(raw) -> dict | None:
    """The harness's own token report as OpenAI `usage`, or None. Only integers the
    harness actually printed; a missing count is not a zero."""
    if not isinstance(raw, dict):
        return None
    def num(*keys):
        for k in keys:
            v = raw.get(k)
            if isinstance(v, int) and not isinstance(v, bool) and v >= 0:
                return v
        return None
    prompt = num("prompt_tokens", "input_tokens")
    completion = num("completion_tokens", "output_tokens")
    if prompt is None or completion is None:
        return None
    # Claude reports cached input separately; it was still read as prompt.
    for extra in ("cache_read_input_tokens", "cache_creation_input_tokens"):
        v = raw.get(extra)
        if isinstance(v, int) and not isinstance(v, bool) and v > 0:
            prompt += v
    return {"prompt_tokens": prompt, "completion_tokens": completion,
            "total_tokens": prompt + completion}


def _vendor_limit(name: str, stdout: str, stderr: str) -> str:
    """gbfleet's usage-limit detection (VendorLimit's source), not a second copy. When
    gbfleet is not installed beside gban, nothing is called a usage limit."""
    try:
        from gbfleet.adapters import ADAPTERS  # type: ignore[import-not-found]
    except ImportError:
        return ""
    impl = ADAPTERS.get(name)
    reader = getattr(impl, "account_limit", None)
    if reader is None:
        return ""
    try:
        return reader(stdout, stderr) or ""
    except Exception:  # noqa: BLE001 — a vendor reader's crash is not a verdict
        return ""


def _error_fields(got: dict) -> list[str]:
    """Error text from a harness's JSON result: Claude's `result` when `is_error`, Grok's
    `message` when `type` is `error`, or a string/object `error`."""
    out = []
    if got.get("is_error") is True:
        out.append(str(got.get("result") or got.get("error") or "reported an error"))
    elif got.get("type") == "error":
        out.append(str(got.get("message") or got.get("error") or "reported an error"))
    elif got.get("error"):
        err = got["error"]
        out.append(str(err.get("message") or err) if isinstance(err, dict) else str(err))
    return [t.strip() for t in out if t.strip()]


class HarnessAdapter:
    """One harness behind one interface: build the argv, parse the output, classify the
    error. `system_flag` is the harness's own system-prompt flag; without one the system
    prompt is prepended to the prompt."""

    name: str = ""
    binary: str = ""
    system_flag: str = ""

    def find(self) -> str:
        """The binary, as gbfleet's adapter resolves it (the named vendor on PATH)."""
        binary = self.binary
        try:
            from gbfleet.adapters import ADAPTERS  # type: ignore[import-not-found]
            binary = getattr(ADAPTERS.get(self.name), "binary", "") or binary
        except ImportError:
            pass
        found = shutil.which(binary)
        if not found:
            raise HarnessError(UNAVAILABLE, f"{binary!r} is not on PATH")
        return found

    def argv(self, binary: str, system: str, prompt_file: Path) -> list[str]:
        raise NotImplementedError

    def stdin(self, prompt: str) -> str | None:
        return None

    #: A run that needs its own HOME (a harness that loads the user's skills, MCP servers,
    #: plugins and hooks from HOME whatever its flags say) gets a fresh empty one.
    isolate_home: bool = False

    def env(self, home: Path) -> dict | None:
        """The environment for one run, given its empty HOME; None keeps the caller's."""
        return None

    def prompt(self, system: str, prompt: str) -> str:
        if system and not self.system_flag:
            return f"{system}\n\n{prompt}"
        return prompt

    def parse(self, stdout: str) -> tuple[str, dict | None]:
        """(text, usage) from a successful run. Output with no text answer is a harness
        error, never coerced into something that looks like one."""
        try:
            got = json.loads(stdout)
        except ValueError:
            raise HarnessError(HARNESS_ERROR, f"{self.name} printed no JSON result") from None
        if not isinstance(got, dict):
            raise HarnessError(HARNESS_ERROR, f"{self.name} printed no JSON object")
        if _error_fields(got):
            raise self.classify(0, stdout, "")
        text = None
        for key in ("result", "text", "content", "response"):
            if key in got:
                text = got[key]
                break
        if not isinstance(text, str) or not text.strip():
            raise HarnessError(HARNESS_ERROR, f"{self.name} returned no text answer")
        return text, _usage(got.get("usage"))

    #: Error text this harness was CAPTURED printing when signed out (see the fixtures in
    #: cli/tests/fixtures/harness/). Matched as a prefix of an error field or stderr line —
    #: never of an answer. Empty means nothing this harness says is called "not signed in".
    signed_out: tuple[str, ...] = ()

    def errors(self, stdout: str, stderr: str) -> list[str]:
        """The error texts a run printed: JSON error fields on stdout, then stderr lines.
        An answer's text is not among them, so an answer that mentions a login is not
        mistaken for a signed-out harness."""
        texts = []
        try:
            got = json.loads(stdout)
        except ValueError:
            got = None
        if isinstance(got, dict):
            texts.extend(_error_fields(got))
        texts.extend(line.strip() for line in (stderr or "").splitlines() if line.strip())
        return texts

    def signed_out_message(self, stdout: str, stderr: str) -> str:
        for text in self.errors(stdout, stderr):
            if any(text.startswith(p) for p in self.signed_out):
                return text.splitlines()[0]
        return ""

    def classify(self, code: int, stdout: str, stderr: str) -> HarnessError:
        """usage limit (gbfleet's detection) > not signed in (a captured fixture's text) >
        harness error. Nothing unrecognised is guessed to be either: a generic 401, a
        network error or a crash is a harness error; a hang is a timeout (run_harness)."""
        limit = _vendor_limit(self.name, stdout, stderr)
        if limit:
            return HarnessError(USAGE_LIMIT, limit)
        signed_out = self.signed_out_message(stdout, stderr)
        if signed_out:
            return HarnessError(NOT_SIGNED_IN, f"{self.name} is not signed in: {signed_out}")
        said = self.errors(stdout, stderr)
        tail = (said[0].splitlines()[:1] if said else
                (stdout or "").strip().splitlines()[-1:]) or [""]
        return HarnessError(HARNESS_ERROR, f"{self.name} exited {code}: {tail[0][:300]}")


class ClaudeHarness(HarnessAdapter):
    name, binary, system_flag = "claude", "claude", "--system-prompt"
    #: Captured from claude 2.1.332 signed out: exit 1, stderr empty, a JSON result with
    #: `is_error: true` and `result` exactly this (fixtures/harness/claude_not_signed_in.json).
    signed_out = ("Not logged in · Please run /login",)

    def argv(self, binary, system, prompt_file):
        # Prompt on stdin; tools off, no MCP servers, no settings, no saved session (D4).
        return [binary, "--print", "--output-format", "json", "--tools", "",
                "--strict-mcp-config", "--setting-sources", "",
                "--no-session-persistence",
                *([self.system_flag, system] if system else [])]

    def stdin(self, prompt):
        return prompt


class GrokHarness(HarnessAdapter):
    name, binary, system_flag = "grok", "grok", "--system-prompt-override"
    #: Captured from grok 1.0.89 signed out: exit 1, `{"type": "error", "message": "Not
    #: signed in. ..."}` on stdout and `Error: Not signed in. ...` on stderr
    #: (fixtures/harness/grok_not_signed_in.json).
    signed_out = ("Not signed in.", "Error: Not signed in.")

    #: Grok 1.0.89 loads the user's MCP servers, skills, plugins and hooks from HOME even
    #: in an empty directory, and with them it read a skill instead of answering (`max turns
    #: reached`) — so it runs with an empty HOME and only the sign-in file pointed at
    #: (GRPH-2092).
    isolate_home = True

    def argv(self, binary, system, prompt_file):
        # --prompt-file keeps the prompt off argv; one turn, no subagents, no web, no
        # built-in tools; low reasoning effort (measured: 17–26s instead of 60–141s).
        return [binary, "--prompt-file", str(prompt_file), "--output-format", "json",
                "--max-turns", "1", "--no-subagents", "--disable-web-search",
                "--tools", "", "--reasoning-effort", "low",
                *([self.system_flag, system] if system else [])]

    #: The variable the platform's home lookup reads: Windows resolves the home directory
    #: from USERPROFILE and ignores HOME; POSIX reads HOME.
    HOME_VAR = "USERPROFILE" if os.name == "nt" else "HOME"

    @classmethod
    def auth_path(cls) -> str:
        """The user's sign-in file: the caller's GROK_AUTH_PATH, else ~/.grok/auth.json
        under the real home. A missing file is simply signed out — grok says so itself."""
        given = os.environ.get("GROK_AUTH_PATH", "").strip()
        if given:
            return given
        real = os.environ.get(cls.HOME_VAR, "").strip() or str(Path.home())
        return str(Path(real) / ".grok" / "auth.json")

    def env(self, home):
        # Both HOME and USERPROFILE point at the empty dir, so neither platform's lookup
        # reaches the user's config.
        return {**os.environ, "HOME": str(home), "USERPROFILE": str(home),
                "GROK_AUTH_PATH": self.auth_path()}


HARNESS_ADAPTERS: dict[str, HarnessAdapter] = {a.name: a for a in (ClaudeHarness(), GrokHarness())}
#: What a credential may name as its model. Codex is detected, never offered (D6).
_ALIASES = {"claude": "claude", "claude-code": "claude", "grok": "grok", "grok-cli": "grok"}


def adapter_for(model) -> HarnessAdapter:
    name = _ALIASES.get(str(model or "").strip().lower())
    if name is None:
        raise HarnessError("bad_request",
                           f"unknown harness {model!r}; known: {', '.join(HARNESS_ADAPTERS)}")
    return HARNESS_ADAPTERS[name]


def _exec(argv: list[str], stdin: str | None, cwd: str, timeout: float,
          env: dict | None = None) -> tuple[int, str, str]:
    done = subprocess.run(  # nosec B603 - fixed argv from an adapter, no shell
        argv, input=stdin if stdin is not None else "", capture_output=True, text=True, env=env,
        # The harness prints UTF-8 (Claude's sign-in text carries a '·'); the locale
        # default (cp1252 on Windows) would garble it past the captured fixture's text.
        encoding="utf-8", errors="replace", cwd=cwd, timeout=timeout, check=False)
    return done.returncode, done.stdout or "", done.stderr or ""


def run_harness(adapter: HarnessAdapter, system: str, prompt: str,
                timeout: float | None = None, run=_exec) -> tuple[str, dict | None]:
    """One fresh print-mode run in a fresh empty directory, removed afterwards. An adapter
    that isolates HOME also gets a fresh empty HOME, removed afterwards; any other runs
    with the caller's environment unchanged."""
    timeout = configured_timeout() if timeout is None else timeout
    binary = adapter.find()
    text = adapter.prompt(system, prompt)
    with contextlib.ExitStack() as stack:
        cwd = stack.enter_context(tempfile.TemporaryDirectory(prefix="gban-harness-"))
        extra = {}
        if adapter.isolate_home:
            home = stack.enter_context(tempfile.TemporaryDirectory(prefix="gban-harness-home-"))
            extra["env"] = adapter.env(Path(home))
        prompt_file = Path(cwd) / ".prompt"
        prompt_file.write_text(text)
        try:
            code, out, err = run(adapter.argv(binary, system if adapter.system_flag else "",
                                              prompt_file),
                                 adapter.stdin(text), cwd, timeout, **extra)
        except subprocess.TimeoutExpired:
            raise HarnessError(TIMEOUT, f"{adapter.name} did not answer within "
                                        f"{timeout:g}s") from None
        except OSError as exc:
            raise HarnessError(UNAVAILABLE, f"{adapter.name} could not start: {exc}") from None
    if code != 0:
        raise adapter.classify(code, out, err)
    limit = _vendor_limit(adapter.name, out, err)
    if limit:
        raise HarnessError(USAGE_LIMIT, limit)
    return adapter.parse(out)


def completion(model: str, text: str, usage: dict | None) -> dict:
    """An OpenAI chat completion. `finish_reason` is set by the bridge: every call is
    one-shot. `usage` is present only when the harness reported it."""
    out = {"id": "chatcmpl-" + secrets.token_hex(12), "object": "chat.completion",
           "created": int(time.time()), "model": model,
           "choices": [{"index": 0, "finish_reason": "stop",
                        "message": {"role": "assistant", "content": text}}]}
    if usage is not None:
        out["usage"] = usage
    return out


#: How many requests one harness holds at once: the one running plus those waiting behind
#: it (GRPH-2059). A request beyond that is refused `busy` (503) at once rather than queued
#: behind minutes of one-shot runs: the server treats busy as a temporary unavailability
#: and retries, so an unbounded queue would only hide a backlog inside its timeout.
QUEUE_DEPTH = 4
#: Seconds a busy reply suggests waiting (`Retry-After`). A one-shot run takes seconds.
BUSY_RETRY_AFTER = 2


class HarnessQueue:
    """A short queue per harness: at most `depth` admitted requests, one running at a time.

    Admission is decided without waiting, so a full queue answers busy immediately."""

    def __init__(self, depth: int = QUEUE_DEPTH):
        self.depth = depth
        self._run = threading.Lock()
        self._count = threading.Lock()
        self.admitted = 0

    def admit(self) -> bool:
        with self._count:
            if self.admitted >= self.depth:
                return False
            self.admitted += 1
            return True

    def leave(self) -> None:
        with self._count:
            self.admitted -= 1


_QUEUES: dict[str, HarnessQueue] = {name: HarnessQueue() for name in HARNESS_ADAPTERS}


def busy(name: str, depth: int) -> HarnessError:
    return HarnessError(BUSY, f"{name} already holds {depth} requests; try again shortly")


def handle_completion(body: dict, timeout: float | None = None, run=_exec) -> tuple[int, dict]:
    """The route. One request at a time per harness, a short queue behind it, and a busy
    (503) reply beyond that — never a wait without bound and never a stub answer."""
    try:
        adapter = adapter_for(body.get("model"))
        system, prompt = split_messages(body)
        queue = _QUEUES[adapter.name]
        if not queue.admit():
            raise busy(adapter.name, queue.depth)
        try:
            with queue._run:
                text, usage = run_harness(adapter, system, prompt, timeout=timeout, run=run)
        finally:
            queue.leave()
    except HarnessError as exc:
        return (400 if exc.kind == "bad_request" else exc.status), exc.payload()
    return 200, completion(str(body.get("model")), text, usage)


#: The machine report's probe (GRPH-P106 Detection, `machine._probe_bridge`).
PROBE_PATH = "/v1/harnesses/{name}/probe"
#: The web Test button asks the bridge for the same run as `gban harness test` (GRPH-2763).
TEST_PATH = "/v1/harnesses/{name}/test"
#: A probe is one tiny answer; it gives up well before the report's own wait on it.
PROBE_TIMEOUT = 30.0
PROBE_PROMPT = "Reply with the single word: ok"


def handle_probe(body: dict, timeout: float | None = None, run=_exec) -> tuple[int, dict]:
    """Whether harness `body["name"]` can answer: one minimal print-mode run through its
    adapter, in the same per-harness slot as a request (never a second harness process
    beside one). `available` on a text answer, `not_signed_in` only when the classifier
    says so, `error` with the classified detail otherwise. Always 200: the state is the
    answer, and an unknown or unoffered name is an `error`, not a missing route."""
    name = str(body.get("name") or "")
    adapter = HARNESS_ADAPTERS.get(name)
    if adapter is None:
        return 200, {"state": "error",
                     "detail": f"{name!r} is not a harness this bridge offers; "
                               f"offered: {', '.join(HARNESS_ADAPTERS)}"}
    queue = _QUEUES[adapter.name]
    try:
        if not queue.admit():
            raise busy(adapter.name, queue.depth)
        try:
            with queue._run:
                run_harness(adapter, "", PROBE_PROMPT,
                            timeout=PROBE_TIMEOUT if timeout is None else timeout, run=run)
        finally:
            queue.leave()
    except HarnessError as exc:
        state = "not_signed_in" if exc.kind == NOT_SIGNED_IN else "error"
        return 200, {"state": state, "detail": f"{exc.kind}: {exc}"[:300]}
    return 200, {"state": "available", "detail": ""}


def chat_routes() -> dict:
    return {("POST", COMPLETIONS_PATH): handle_completion, ("GET", PROBE_PATH): handle_probe,
            ("POST", TEST_PATH): handle_harness_test}


# --------------------------------------------------------------------------- `gban harness test` (GRPH-2762)


#: The bridge already gives up at 30s. A test that runs longer is `error`, never `available`.
TEST_TIMEOUT = PROBE_TIMEOUT
#: One short round trip. Not a seated child instruction and not a bench.
TEST_PROMPT = "Reply with the single word: ok. Do not use tools."
_TEST_DIR = "harness-tests"
_NAME_OK = set("abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789._-")


class TestCouldNotStart(Exception):
    """The test never reached the harness: no home, or the spawn was refused."""


def no_reply_reason(timeout: float) -> str:
    """Part 6. The default limit is the bridge's 30s, and the sentence says so."""
    shown = int(timeout) if float(timeout).is_integer() else timeout
    return f"no reply in {shown:g} s"


def _result(state: str, reply: str, seconds: float, detail: str) -> dict:
    return {"state": state, "reply": reply, "seconds": round(seconds, 3),
            "detail": detail[:300]}


def _first_line(text: str) -> str:
    for line in (text or "").splitlines():
        if line.strip():
            return line.strip()
    return ""


def format_test_result(result: dict) -> str:
    """The line a person reads: state, the reply's first line, and the time — or the error."""
    if result.get("state") == "available":
        return f"available  {result.get('reply') or ''}  {float(result.get('seconds') or 0):.2f}s"
    return f"{result.get('state') or 'error'}  {result.get('detail') or ''}".rstrip()


def _public(stored: dict) -> dict:
    return _result(str(stored.get("state") or "error"), str(stored.get("reply") or ""),
                   float(stored.get("seconds") or 0), str(stored.get("detail") or ""))


def _safe_name(name: str) -> str | None:
    text = str(name or "").strip()
    if not text or len(text) > 64 or any(ch not in _NAME_OK for ch in text):
        return None
    return text


def _pid_alive(pid: int) -> bool:
    if pid <= 0:
        return False
    try:
        os.kill(pid, 0)
    except OSError:
        return False
    return True


# A visible lock with no pid file is a holder interrupted mid-rmtree (the pid
# is already unlinked, the token is not) or a directory the old mkdir-first
# code left behind. Stealing it in that first moment races the holder still
# deleting the token. After this many seconds nobody is coming back for it.
_PIDLESS_GRACE_S = 3.0


def _lock_holder_dead(lock: Path) -> bool:
    """True when nobody is still running this test.

    A missing pid file counts only once the directory is older than
    `_PIDLESS_GRACE_S`. Before that it is the teardown window. Treating it
    as dead makes the joiner give up while the steal still refuses, and the
    test reports that it could not take the lock."""
    if not lock.exists():
        return True
    return _pid_observed_dead(lock, _read_pid_text(lock))


def _pid_text_dead(text: str | None) -> bool:
    """True when `text` names a pid that is not running.

    None is not dead. The text has no age, and a missing read is how a second
    caller used to steal a live holder whose pid file was not written yet.
    A pidless lock becomes dead through `_pidless_stale`, which can see the
    directory's mtime."""
    if text is None:
        return False
    try:
        pid = int(text.strip() or "0")
    except ValueError:
        return True
    return not _pid_alive(pid)


def _pidless_stale(lock: Path) -> bool:
    """True when `lock` has sat without a pid file longer than the grace."""
    try:
        age = time.time() - lock.stat().st_mtime
    except OSError:
        return False
    return age > _PIDLESS_GRACE_S


def _pid_observed_dead(lock: Path, text: str | None) -> bool:
    """The holder named by `text` is gone. A missing pid needs the grace."""
    if text is None:
        return _pidless_stale(lock)
    return _pid_text_dead(text)


def _read_pid_text(lock: Path) -> str | None:
    try:
        return (lock / "pid").read_text(encoding="utf-8")
    except OSError:
        return None


def _lock_token(lock: Path) -> str | None:
    try:
        text = (lock / "token").read_text(encoding="utf-8").strip()
    except OSError:
        return None
    # None, not "": bandit B105 reads `token = ""` as a hardcoded password.
    return text or None


def _result_token(path: Path) -> str | None:
    text = str(config._read(path).get("token") or "").strip()
    return text or None


def _result_for_token(path: Path, token: str | None) -> dict | None:
    if not token:
        return None
    got = config._read(path)
    if got.get("token") != token or not got.get("state"):
        return None
    return _public(got)


def _claim(lock: Path, token: str) -> bool:
    """Publish `lock` with its pid and token already inside. False if the name is taken.

    Renaming a private directory into place is what makes the lock visible.
    mkdir of the lock path itself left a window with no pid file, and a
    concurrent test treated that window as a dead holder."""
    staging = lock.with_name(f".{lock.name}.{os.getpid()}.{uuid.uuid4().hex}")
    try:
        staging.mkdir()
        (staging / "pid").write_text(str(os.getpid()), encoding="utf-8")
        (staging / "token").write_text(token, encoding="utf-8")
        os.rename(staging, lock)
        return True
    except OSError:
        return False
    finally:
        shutil.rmtree(staging, ignore_errors=True)


def _restore_lock(grave: Path, lock: Path) -> None:
    try:
        os.rename(grave, lock)
    except OSError:
        shutil.rmtree(grave, ignore_errors=True)


def _take_dead(lock: Path) -> bool:
    """Remove a dead holder's lock. False if a live holder has the name.

    The directory is renamed aside and deleted only when its pid is still the
    dead one that was read. A lock a new holder claimed in between is put back.
    A directory with no pid file is dead only after `_PIDLESS_GRACE_S`: the
    publish and teardown window stays, and a leftover older than that is taken.
    """
    if not lock.exists():
        return True
    pid_text = _read_pid_text(lock)
    if not _pid_observed_dead(lock, pid_text):
        return False
    grave = lock.with_name(f".{lock.name}.{os.getpid()}.{uuid.uuid4().hex}.dead")
    try:
        os.rename(lock, grave)
    except OSError:
        return False
    grave_pid = _read_pid_text(grave)
    if grave_pid != pid_text or not _pid_observed_dead(grave, grave_pid):
        _restore_lock(grave, lock)
        return False
    shutil.rmtree(grave, ignore_errors=True)
    return True


def _try_lock(lock: Path, token: str) -> bool:
    """Take `lock`, or steal it when the holder is gone. False means a live holder."""
    if _claim(lock, token):
        return True
    if not _take_dead(lock):
        return False
    return _claim(lock, token)


def _join_running(lock: Path, result_path: Path, timeout: float) -> dict | None:
    """The result of the test that holds `lock`, or None when that holder is gone
    and wrote nothing — the caller then starts its own. A holder that outlives
    `timeout` is `no reply`, not a second spawn.

    The token is read into a local as soon as the lock publishes it. The holder
    writes the result before it removes the lock, so a joiner that has the token
    still returns that result after the directory is gone. A joiner that never
    saw the token returns a result only when the file's token changed after it
    arrived — that is the run it just missed, not the previous one left on disk.
    """
    deadline = time.monotonic() + timeout + 1.0
    token = _lock_token(lock)
    # None, not "": bandit B105 reads `token = ""` as a hardcoded password.
    prior = None if token else _result_token(result_path)
    while time.monotonic() < deadline:
        if not token:
            token = _lock_token(lock)
        done = _result_for_token(result_path, token)
        if done is not None:
            return done
        if not lock.exists() or _lock_holder_dead(lock):
            if not token:
                token = _lock_token(lock)
            done = _result_for_token(result_path, token)
            if done is not None:
                return done
            if not token:
                appeared = _result_token(result_path)
                if appeared and appeared != prior:
                    return _result_for_token(result_path, appeared)
            return None
        time.sleep(0.02)
    done = _result_for_token(result_path, token)
    if done is not None:
        return done
    return _result("error", "", timeout, no_reply_reason(timeout))


def _wait_run(adapter, prompt: str, home: Path, timeout: float) -> str:
    """`adapter.run` or TimeoutExpired when it is still going at `timeout`.

    A fake that never returns, and a real process that ignores its own deadline,
    both end here. The caller turns that into `no reply`, never `available`."""
    box: dict = {}

    def target() -> None:
        try:
            box["text"] = adapter.run(prompt, home, timeout)
        except BaseException as exc:  # noqa: BLE001 — handed back to the caller
            box["exc"] = exc

    thread = threading.Thread(target=target, daemon=True)
    thread.start()
    thread.join(timeout)
    if thread.is_alive():
        raise subprocess.TimeoutExpired(getattr(adapter, "name", "harness"), timeout)
    if "exc" in box:
        raise box["exc"]
    return str(box.get("text") or "")


def _run_once(name: str, adapter, timeout: float) -> dict:
    started = time.monotonic()
    try:
        home_cm = tempfile.TemporaryDirectory(prefix="gban-harness-test-")
    except OSError as exc:
        return _result("error", "", 0.0, f"test could not start: {exc}")
    try:
        with home_cm as home:
            if adapter is None:
                adapter = adapter_for_test(name)
            text = _wait_run(adapter, TEST_PROMPT, Path(home), timeout)
    except TestCouldNotStart as exc:
        reason = str(exc).strip() or "spawn refused"
        if not reason.startswith("test could not start:"):
            reason = f"test could not start: {reason}"
        return _result("error", "", time.monotonic() - started, reason)
    except subprocess.TimeoutExpired:
        return _result("error", "", time.monotonic() - started, no_reply_reason(timeout))
    except OSError as exc:
        return _result("error", "", time.monotonic() - started, f"test could not start: {exc}")
    except HarnessError as exc:
        state = "not_signed_in" if exc.kind == NOT_SIGNED_IN else "error"
        return _result(state, "", time.monotonic() - started, str(exc))
    elapsed = time.monotonic() - started
    reply = _first_line(text)
    if not reply:
        return _result("error", "", elapsed, f"{name} returned no text answer")
    return _result("available", reply, elapsed, reply)


def run_harness_test(name: str, *, adapter=None, timeout: float | None = None) -> dict:
    """One short prompt through `name`, in a fresh temporary home.

    A second call for the same name, while the first is still running, prints that
    run's result instead of starting another. Different names run side by side:
    each has its own home and its own lock. `adapter` is what a test substitutes.
    The default is `adapter_for_test` — the fleet adapter, in this home."""
    timeout = TEST_TIMEOUT if timeout is None else float(timeout)
    safe = _safe_name(name)
    if safe is None:
        return _result("error", "", 0.0, f"test could not start: bad harness name {name!r}")
    root = config.home() / _TEST_DIR
    try:
        root.mkdir(parents=True, exist_ok=True)
    except OSError as exc:
        return _result("error", "", 0.0, f"test could not start: {exc}")
    lock = root / f"{safe}.lock"
    result_path = root / f"{safe}.json"
    for _ in range(2):
        token = uuid.uuid4().hex
        if not _try_lock(lock, token):
            joined = _join_running(lock, result_path, timeout)
            if joined is not None:
                return joined
            continue
        try:
            outcome = _run_once(safe, adapter, timeout)
            try:
                config._write(result_path, {**outcome, "token": token})
            except OSError:
                pass
            return outcome
        finally:
            shutil.rmtree(lock, ignore_errors=True)
    return _result("error", "", 0.0, "test could not start: could not take the test lock")


def _answer_text(stdout: str) -> str:
    """The reply a one-shot printed: a JSON result's text when that is what came
    back, otherwise the raw output. Empty stays empty — it is not an answer."""
    raw = (stdout or "").strip()
    if not raw:
        return ""
    try:
        got = json.loads(raw)
    except ValueError:
        got = None
    if isinstance(got, dict):
        for key in ("result", "text", "content", "response"):
            value = got.get(key)
            if isinstance(value, str) and value.strip():
                return value
    return raw


def _discard_seat(path: Path, home: Path) -> None:
    """Remove the seat file this test wrote. Never a path outside the test home
    or the temp directory — a vendor config in the operator's home is not ours."""
    try:
        resolved = path.resolve()
        roots = {home.resolve(), Path(tempfile.gettempdir()).resolve()}
    except OSError:
        return
    if not any(resolved == root or root in resolved.parents for root in roots):
        return
    try:
        path.unlink()
    except OSError:
        pass


def _run_prompt_in_home(adapter: HarnessAdapter, prompt: str, home: Path,
                        timeout: float) -> str:
    """The bridge's one-shot, with `home` as its working directory.

    Used only when gbfleet is not installed, so there is no fleet adapter to ask.
    Grok still gets an empty HOME (it loads the operator's skills from HOME); every
    other harness keeps the caller's environment, which is where its login lives."""
    binary = adapter.find()
    text = adapter.prompt("", prompt)
    prompt_file = home / ".prompt"
    prompt_file.write_text(text, encoding="utf-8")
    env = adapter.env(home) if adapter.isolate_home else None
    try:
        # Looked up at call time so a test can replace `_exec`.
        code, out, err = _exec(adapter.argv(binary, "", prompt_file), adapter.stdin(text),
                               str(home), timeout, env)
    except subprocess.TimeoutExpired:
        raise
    except OSError as exc:
        raise TestCouldNotStart(str(exc)) from exc
    if code != 0:
        raise adapter.classify(code, out, err)
    parsed, _usage = adapter.parse(out)
    return parsed


def _load_fleet():
    """The fleet pieces a child is started with, or ImportError when gbfleet is absent.

    Absent is not "no harnesses": claude and grok still have the bridge one-shot.
    It is "this machine cannot start a child", which the other names report as such."""
    from gbfleet.adapters import ADAPTERS, AdapterError  # type: ignore[import-not-found]
    from gbfleet.seat import Seat  # type: ignore[import-not-found]
    from gbfleet import seat as seat_mod  # type: ignore[import-not-found]
    from gbfleet.spawn import inherited_environment  # type: ignore[import-not-found]
    from gbfleet.worktree import Worktree  # type: ignore[import-not-found]
    return ADAPTERS, AdapterError, Seat, seat_mod.write, inherited_environment, Worktree


class ChildPrompt:
    """One short prompt the way a fleet child of `name` is started.

    Same adapter: `launch` builds the argv. Same isolated home: a fresh directory
    is the worktree, and the environment is the one `inherited_environment` would
    hand that launch — the operator's login stays, the bridge's directory and any
    running child's worktree are not this cwd."""

    def __init__(self, name: str):
        self.name = name

    def run(self, prompt: str, home: Path, timeout: float) -> str:
        try:
            adapters, adapter_error, seat_cls, write_seat, environment, worktree_cls = _load_fleet()
        except ImportError:
            bridge = HARNESS_ADAPTERS.get(self.name)
            if bridge is None:
                raise TestCouldNotStart(
                    "gbfleet is not installed, so this harness cannot be started "
                    "the way a child is") from None
            return _run_prompt_in_home(bridge, prompt, home, timeout)
        impl = adapters.get(self.name)
        if impl is None:
            raise TestCouldNotStart(f"no adapter named {self.name!r}")
        binary_name = getattr(impl, "binary", "") or self.name
        binary = shutil.which(binary_name)
        if not binary:
            raise TestCouldNotStart(f"{binary_name!r} is not on PATH")
        prompt_path = home / "prompt.txt"
        prompt_path.write_text(prompt, encoding="utf-8")
        seat = seat_cls(code="harness-test", server_url="http://127.0.0.1:9", api_key="harness-test")
        tree = worktree_cls(path=home, branch="harness-test", repo=home)
        try:
            launch = impl.launch(seat, tree, prompt_path, Path(binary))
        except adapter_error as exc:
            raise TestCouldNotStart(str(exc)) from exc
        except OSError as exc:
            raise TestCouldNotStart(str(exc)) from exc
        seat_path = Path(getattr(launch, "seat_path", home / "seat"))
        try:
            try:
                write_seat(seat_path, getattr(launch, "config", {}) or {},
                           getattr(launch, "seat_format", "json"))
            except OSError as exc:
                raise TestCouldNotStart(str(exc)) from exc
            stdin = None
            stdin_file = getattr(launch, "stdin_file", None)
            if stdin_file is not None:
                try:
                    stdin = Path(stdin_file).read_text(encoding="utf-8")
                except OSError as exc:
                    raise TestCouldNotStart(str(exc)) from exc
            try:
                env = environment(launch)
            except OSError as exc:
                raise TestCouldNotStart(str(exc)) from exc
            try:
                code, out, err = _exec(list(launch.argv), stdin, str(home), timeout, env)
            except subprocess.TimeoutExpired:
                raise
            except OSError as exc:
                raise TestCouldNotStart(str(exc)) from exc
        finally:
            _discard_seat(seat_path, home)
        if code != 0:
            detail = _first_line(err) or _first_line(out) or f"exited {code}"
            raise HarnessError(HARNESS_ERROR, f"{self.name} exited {code}: {detail[:300]}")
        text = _answer_text(out)
        if not text.strip():
            raise HarnessError(HARNESS_ERROR, f"{self.name} returned no text answer")
        return text


def adapter_for_test(name: str) -> ChildPrompt:
    """The adapter `gban harness test` runs. A test replaces this."""
    return ChildPrompt(name)


def handle_harness_test(body: dict) -> tuple[int, dict]:
    """One `gban harness test` for `body["name"]`, answered as JSON.

    `tested_at` is when this bridge finished it. The box stores that separately from
    the time the reply arrived, so a result that sat on the machine does not read as
    if it had just run."""
    name = str((body or {}).get("name") or "")
    result = run_harness_test(name)
    tested_at = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
    return 200, {**result, "name": name, "tested_at": tested_at}


def uninstalled_install(name: str) -> str | None:
    """The install command when `name` is on the roster and its binary is not on PATH.

    None when the roster does not name it — that is not "not installed", and the test
    still runs so the failure says why it could not start — or when the binary is there.
    An empty install command is still a command to name (`no install command`), because
    a missing line must not read as a harness that was tested."""
    from gban import machine

    entry = next((row for row in (machine.roster().get("entries") or [])
                  if row.get("name") == name), None)
    if entry is None:
        return None
    binary = str(entry.get("binary") or name)
    if shutil.which(binary):
        return None
    return str(entry.get("install") or "").strip() or "no install command"


def _print_result(result: dict, *, as_json: bool) -> None:
    if as_json:
        output.machine(json.dumps({k: result[k]
                                   for k in ("state", "reply", "seconds", "detail")}))
    else:
        first, _, rest = format_test_result(result).partition("\n")
        output.say(first, details=output.rows([rest]), stream=sys.stdout)


def test_command(name: str, *, server: str | None = None, project: str | None = None,
                 as_json: bool = False) -> int:
    """Print the test, remember it, and send it. A box that cannot be reached is an
    UNKNOWN line naming that server; the result stays for the next machine report.

    A harness the roster names that is not on PATH exits non-zero, names the install
    command, and does not start a test: no home, no lock, no process, no report."""
    from gban import doctor, machine

    install = uninstalled_install(name)
    if install is not None:
        result = _result("error", "", 0.0, f"{name} is not installed — {install}")
        _print_result(result, as_json=as_json)
        return 1
    result = run_harness_test(name)
    _print_result(result, as_json=as_json)
    for line in machine.publish_test(name, result, server=server, project=project):
        output.progress(doctor.render([line]), sys.stdout)
    return 0 if result["state"] == "available" else 1


# --------------------------------------------------------------------------- list (GRPH-2764)


#: The order a person reads tiers in. A tier the catalog has never named still prints,
#: after these, so a new word is not dropped.
_TIER_ORDER = ("cheap", "frontier", "s")


def _forget_probe_cache() -> None:
    """Drop the display cache so the next detect asks the bridge again.

    A missing file is already fresh. A file that cannot be removed stays, and the
    detect that follows shows that cached state — this does not pretend it was cleared."""
    from gban import machine

    path = config.home() / machine.PROBE_CACHE_FILE
    try:
        path.unlink(missing_ok=True)
    except OSError:
        pass


def _order_harnesses(rows: list[dict]) -> list[dict]:
    """Installed first, in roster order, then the ones that are not. Not-installed
    coming last is the reading the command exists to give; roster order within each
    group is the list's own order, not an alphabetical re-sort."""
    return [row for row in rows if row.get("installed")] + [
        row for row in rows if not row.get("installed")]


def _tier_cells(body) -> list[dict] | None:
    """The cells, or None when this body is not a tier map.

    None is not an empty list. The catalog always has cells, so a reply without a
    `cells` list was not read. An empty list is a map that names no cell."""
    if not isinstance(body, dict) or not isinstance(body.get("cells"), list):
        return None
    return [cell for cell in body["cells"] if isinstance(cell, dict)]


def _tiers_served(name: str, cells: list[dict]) -> list[dict]:
    """The tiers `name` serves, cheap then frontier then s.

    `effective_model` is what the fleet will run. A cell that names no tier is not a
    service. The first cell for a tier wins: a second one would make the line depend
    on which copy the reply listed last."""
    found: dict[str, str] = {}
    for cell in cells:
        if cell.get("harness") != name:
            continue
        tier = cell.get("tier")
        if not isinstance(tier, str) or not tier.strip() or tier in found:
            continue
        model = cell.get("effective_model")
        if not isinstance(model, str):
            raw = cell.get("model")
            model = raw if isinstance(raw, str) else ""
        found[tier] = model
    order = [tier for tier in _TIER_ORDER if tier in found]
    order += sorted(tier for tier in found if tier not in _TIER_ORDER)
    return [{"tier": tier, "model": found[tier]} for tier in order]


def _format_tiers(name: str, served: list[dict] | None) -> str:
    """None means the map was not read. An empty list means it was, and this
    harness serves no tier. Those two readings are not the same line."""
    if served is None:
        return "tier map not read"
    if not served:
        return "serves no tier"
    parts = []
    for row in served:
        model = row["model"]
        parts.append(f"{row['tier']} · {name}:{model}" if model else f"{row['tier']} · {name}")
    return ", ".join(parts)


def _format_harness_line(row: dict, tier_text: str) -> str:
    """One harness: name, version or "not installed", state with the time of its
    last test, the tier it serves, and — only when it is not installed — the
    install command."""
    name = str(row.get("name") or "")
    if row.get("installed"):
        version = str(row.get("version") or "").strip() or "version not reported"
        head = f"{name}  {version}"
    else:
        head = f"{name}  not installed"
    state = str(row.get("state") or "not_tested")
    tested = row.get("tested_at")
    if isinstance(tested, str) and tested.strip():
        state_text = f"{state}  tested {tested.strip()}"
    else:
        state_text = state
    line = f"{head}  {state_text}  {tier_text}"
    if not row.get("installed"):
        install = str(row.get("install") or "").strip() or "no install command"
        line = f"{line}  {install}"
    return line


def _read_tier_map(url: str, project: str) -> tuple[list[dict] | None, str]:
    """`(cells, reason)`. `cells` is None when the map was not read, and `reason`
    says why. An empty list was read and names nothing."""
    from gban import machine
    from gban.client import NoSession, Refused, Unreachable

    if not url:
        return None, "no server configured"
    if not project:
        return None, "no project configured"
    try:
        client = machine.authenticated(url, act="harness list")
        body = client.call(
            "GET", "/api/fleet/tier-map?project_id=" + urllib.parse.quote(project, safe=""))
    except NoSession as exc:
        return None, str(exc)
    except Refused as exc:
        return None, str(exc.detail or exc)
    except Unreachable as exc:
        return None, str(exc)
    except Exception as exc:  # noqa: BLE001 — the list still prints; the map is unread
        return None, f"{type(exc).__name__}: {exc}"
    cells = _tier_cells(body)
    if cells is None:
        return None, "the server's reply was not a tier map"
    return cells, ""


def list_command(*, server: str | None = None, project: str | None = None,
                 rescan: bool = False, as_json: bool = False) -> int:
    """Print one line per roster harness on this machine.

    Installed harnesses come first. Each line names the version or "not installed",
    the state and the time of the last test, and the tier this harness serves on the
    current project. A tier map that was not read is that fact, not "serves no tier".
    Not-installed lines end with the install command.

    `--rescan` drops the probe cache, detects again, and sends a harness report.
    The report is `harness_only`: this command did not run the doctor, and posting
    `lines=[]` without that flag would store `unknown` and hide FAIL lines."""
    from gban import doctor, machine

    if rescan:
        _forget_probe_cache()
    chosen = machine.roster()
    rows = _order_harnesses(machine._harnesses(chosen))
    url = config.resolve(server, config.URL_ENV, "url")
    project_id = config.resolve(project, config.PROJECT_ENV, "project") or ""
    report_notes: list[dict] = []
    if rescan:
        if not url:
            report_notes = [machine._unreported("(no server configured)", "no server configured")]
        else:
            report_notes = machine.send(
                url, project_id, [], probe_offered=True, harness_only=True)
    cells, why = _read_tier_map(url, project_id)
    rendered: list[str] = []
    public: list[dict] = []
    for row in rows:
        # None travels into the line. An empty list would say this harness serves
        # nothing, which is the reassuring reading of a map nobody read.
        served = None if cells is None else _tiers_served(str(row.get("name") or ""), cells)
        tier_text = _format_tiers(str(row.get("name") or ""), served)
        rendered.append(_format_harness_line(row, tier_text))
        public.append({
            "name": row.get("name") or "",
            "installed": bool(row.get("installed")),
            "version": row.get("version") or "",
            "state": row.get("state") or "",
            "tested_at": row.get("tested_at") or "",
            "install": row.get("install") or "",
            "tiers": served,
        })
    notes: list[dict] = []
    if cells is None:
        where = url or "(no server configured)"
        notes.append(doctor._line(
            "ledger", doctor.UNKNOWN, "tier map",
            f"could not read the tier map from {where}: {why}"))
    notes.extend(report_notes)
    payload = {
        "harnesses": public,
        "roster": {"source": chosen["source"], "version": chosen["version"],
                   "note": chosen["note"]},
        "tier_map": {"read": cells is not None, "reason": why},
        "report": [{"status": note["status"], "name": note["name"],
                    "detail": note.get("detail", "")} for note in notes],
    }
    if as_json:
        output.machine(json.dumps(payload, indent=1, sort_keys=True))
    else:
        human = [chosen["note"], *rendered]
        if notes:
            human.append(doctor.render(notes))
        output.say(human[0], details=output.rows(human[1:]), stream=sys.stdout)
    return 0
