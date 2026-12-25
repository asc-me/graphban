"""Running code from outside (GRPH-3053, P149): the throwaway container an outside review runs in.

A pull request handed in with `request_review` was built somewhere else, so its tests are code
nobody here has read. A git worktree is not enough isolation for that (owner decision,
2026-12-25): the whole reviewer runs in a container that holds only the checkout, its
review-only seat (the enrolment code and a Graphban key limited to that seat) and a model access
token. It has no home folder, no GitHub login and no Docker socket. If the code is hostile, the
most it can take is that seat and that token, and both can be revoked: the seat is revoked when
the review ends, and the token lasts hours.

The network (measured before the build on Docker 29.1.3):

- The reviewer sits on a network made with `docker network create --internal -o
  com.docker.network.bridge.gateway_mode_ipv4=isolated`. With `isolated` the host has no
  address on it, so the router, the host's SSH and the local network are unreachable. The mode
  needs Docker 28 or later; an older daemon refuses the review rather than run it on plain
  `--internal`, which leaves the host reachable at the gateway.
- The one way out is a small CONNECT/HTTP proxy container (`serve_proxy`, this file run as a
  script) on that network and an ordinary one. It allows named `host:port` pairs only: the model
  provider, Graphban, and the package sites a signed-in project admin listed on the rule
  `review.outside_review`. A listed name that resolves to a local address is refused too, except
  Graphban's own, which may live on the builder's network.

The credentials, both passed by NAME (`-e NAME`, value in the docker client's environment) so
neither is ever on argv:

- the model access token, as `CLAUDE_CODE_OAUTH_TOKEN`. The refresh token stays on the host: a
  copy that refreshes could sign out the other drains there. A token that expires before the
  review's time limit refuses the review, and the item says why.
- the Graphban key, as `GBFLEET_API_KEY`: `gbfleet up` refuses to start without one, and the
  seat file holds the enrolment code only. It is a key that can do no more than this one
  review-only seat (`OutsideReview.seat_key`, GRPH-3087), never the watcher's own, which can mint
  seats. A review with no such key is refused before any container is made, and a command
  that would carry the watcher's key is refused by `refuse_exposure`.

Everything here but `run_outside_review` and `serve_proxy` is a pure function, so the rules are
tested without a container runtime. This module imports only the standard library at the top:
the proxy container runs it with a bare Python image.
"""
from __future__ import annotations

import ipaddress
import json
import os
import re
import shutil
import socket
import subprocess
import threading
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Callable, Iterable
from urllib.parse import urlsplit

#: The tag `request_review` files an outside item with (backend `outside_review`).
OUTSIDE_TAG = "outside-review"
#: The flag a watcher must be started with before it starts a reviewer for an outside item.
ALLOW_FLAG = "--allow-outside-review"
#: `gateway_mode_ipv4=isolated` arrived in Docker 28.
MIN_DOCKER_MAJOR = 28
#: How long one outside review may run before its container is killed.
REVIEW_TIME_LIMIT_SEC = 3600
#: An access token must outlive the time limit by this much, for the last calls and the verdict.
TOKEN_MARGIN_SEC = 300
#: The model provider the reviewer may reach. Outside review runs the Claude adapter only: the
#: container is handed one access token, and this is the one provider it belongs to.
MODEL_TARGETS = ("api.anthropic.com:443",)
OUTSIDE_ADAPTERS = ("claude",)
#: The model credential's variable, passed by name.
TOKEN_ENV = "CLAUDE_CODE_OAUTH_TOKEN"  # nosec B105 - a variable name, not its value
#: The Graphban key's variable (`gbfleet.cli.API_KEY_ENV`), passed by name. Inside the container
#: it holds the key limited to the review seat; on the host it holds the watcher's own.
KEY_ENV = "GBFLEET_API_KEY"  # nosec B105 - a variable name, not its value
#: The image the reviewer runs in: `gbfleet` and its Python, nothing of the host's. Built by the
#: operator (docs/fleet-adapters.md); the `claude` binary is mounted read-only into it.
DEFAULT_IMAGE = "gbfleet-outside-reviewer:latest"
PROXY_IMAGE = "python:3.12-alpine"
PROXY_PORT = 3128
#: Where the host's Docker answers for its own address on an ordinary network.
HOST_ALIAS = "host.docker.internal"
_LOCAL_NAMES = ("localhost", "127.0.0.1", "::1", "0.0.0.0")  # nosec B104 - names recognised as this host, never bound

#: Host paths (relative to the home folder) no container mount may reach: logins and keys.
_SECRET_DIRS = (".ssh", ".config/gh", ".claude", ".docker", ".aws", ".gnupg", ".config/gcloud",
                ".kube", ".netrc", ".git-credentials")
#: Variables that carry a host login or reach the host's Docker. None is ever passed to the
#: container with `-e`.
_LOGIN_ENV = ("GH_TOKEN", "GITHUB_TOKEN", "GH_ENTERPRISE_TOKEN", "ANTHROPIC_API_KEY",
              "GRAPHBAN_API_KEY", "SSH_AUTH_SOCK", "DOCKER_HOST")
#: Of those, what the docker CLIENT on the host still needs to find its daemon (a rootless or
#: remote Docker is named by DOCKER_HOST, and an `ssh://` one signs in with SSH_AUTH_SOCK). They
#: stay in the client's environment for every docker call and are never named by `-e`.
_CLIENT_ENV = ("DOCKER_HOST", "SSH_AUTH_SOCK")


class OutsideRefused(Exception):
    """A reason no outside reviewer is started. Its text is what the item says."""


def is_outside(row: dict) -> bool:
    return OUTSIDE_TAG in (row.get("tags") or [])


# ---- preflight -----------------------------------------------------------------------------

def runtime_problem(*, which: Callable[[str], str | None] = shutil.which,
                    run: Callable[..., subprocess.CompletedProcess] = subprocess.run) -> str:
    """Why this machine cannot run an outside review's container, or "" when it can."""
    docker = which("docker")
    if not docker:
        return ("no container runtime on this machine (`docker` is not on PATH): an outside "
                "review runs only in a container, so none was started")
    try:
        got = run([docker, "version", "--format", "{{.Server.Version}}"],
                  capture_output=True, text=True, timeout=20)
    except (OSError, subprocess.SubprocessError) as exc:
        return f"the container runtime did not answer ({type(exc).__name__}), so no review started"
    if got.returncode != 0 or not (got.stdout or "").strip():
        return ("the container runtime is installed but its daemon did not answer "
                f"(`docker version` exited {got.returncode}), so no review started")
    version = got.stdout.strip()
    m = re.match(r"(\d+)\.", version)
    if not m or int(m.group(1)) < MIN_DOCKER_MAJOR:
        return (f"Docker {version} cannot isolate the reviewer's network from the host "
                f"(`gateway_mode_ipv4=isolated` needs Docker {MIN_DOCKER_MAJOR} or later), so "
                "no review started")
    return ""


@dataclass(frozen=True)
class AccessToken:
    """The model access token and when it expires (epoch seconds). Never the refresh token."""

    value: str
    expires_at: float

    def __repr__(self) -> str:  # never print the value
        return f"AccessToken(expires_at={self.expires_at})"


def credentials_path() -> Path:
    return Path(os.path.expanduser("~")) / ".claude" / ".credentials.json"


def load_access_token(path: Path | None = None) -> AccessToken:
    """The access token and its expiry from the Claude sign-in on this host.

    Only `accessToken` and `expiresAt` are read; `refreshToken` is left where it is."""
    src = path or credentials_path()
    try:
        data = json.loads(src.read_text())
    except (OSError, ValueError) as exc:
        raise OutsideRefused(
            f"no Claude access token could be read from {src} ({type(exc).__name__}), so no "
            "outside review started") from None
    oauth = data.get("claudeAiOauth") if isinstance(data, dict) else None
    token = (oauth or {}).get("accessToken") if isinstance(oauth, dict) else None
    expires = (oauth or {}).get("expiresAt") if isinstance(oauth, dict) else None
    if not isinstance(token, str) or not token:
        raise OutsideRefused(f"{src} holds no Claude access token, so no outside review started")
    if not isinstance(expires, (int, float)):
        raise OutsideRefused(
            "the Claude access token has no recorded expiry, so whether it outlasts the review "
            "is unknown and no outside review started")
    # `expiresAt` is milliseconds; accept seconds too.
    at = float(expires) / 1000.0 if expires > 10_000_000_000 else float(expires)
    return AccessToken(token, at)


def token_problem(token: AccessToken, *, limit: int = REVIEW_TIME_LIMIT_SEC,
                  now: float | None = None) -> str:
    """Why `token` cannot carry a review of `limit` seconds, or ""."""
    now = time.time() if now is None else now
    left = token.expires_at - now
    need = limit + TOKEN_MARGIN_SEC
    if left < need:
        return (f"the Claude access token expires in {max(0, int(left)) // 60} min, before the "
                f"review's {limit // 60} min time limit; nothing in the container can renew it, "
                "so no review started — sign in again on the host and the next cycle starts it")
    return ""


# ---- the network ---------------------------------------------------------------------------

def _split_target(text: str, default_port: int = 443) -> tuple[str, int]:
    raw = text.strip()
    if "://" in raw:
        parts = urlsplit(raw)
        host = parts.hostname or ""
        port = parts.port or (80 if parts.scheme == "http" else 443)
        return host.lower(), port
    if raw.startswith("["):  # [v6]:port
        host, _, rest = raw[1:].partition("]")
        return host.lower(), int(rest.lstrip(":") or default_port)
    host, sep, port = raw.rpartition(":")
    if sep and port.isdigit() and host:
        return host.lower(), int(port)
    return raw.lower(), default_port


def server_target(server: str) -> tuple[str, str]:
    """`(host:port as the container reaches Graphban, host:port as this host does)`.

    A Graphban on this host (`localhost`) is reached through the proxy as `HOST_ALIAS`."""
    host, port = _split_target(server, 80 if server.startswith("http://") else 443)
    inside = HOST_ALIAS if host in _LOCAL_NAMES else host
    return f"{inside}:{port}", f"{host}:{port}"


def container_server_url(server: str) -> str:
    parts = urlsplit(server)
    host = parts.hostname or ""
    if host not in _LOCAL_NAMES:
        return server.rstrip("/")
    netloc = HOST_ALIAS + (f":{parts.port}" if parts.port else "")
    return parts._replace(netloc=netloc).geturl().rstrip("/")


def allowed_targets(server: str, package_sites: Iterable[str]) -> list[str]:
    """Every `host:port` the proxy lets the reviewer reach: the model provider, Graphban, and
    the listed package sites (port 443 when a site names none). Nothing else."""
    out: list[str] = list(MODEL_TARGETS)
    out.append(server_target(server)[0])
    for site in package_sites:
        if str(site).strip():
            h, p = _split_target(str(site))
            out.append(f"{h}:{p}")
    return list(dict.fromkeys(out))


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


def network_name(item: str) -> str:
    return "gbfleet-outside-" + re.sub(r"[^a-z0-9]+", "-", item.lower()).strip("-")


def network_create_argv(docker: str, net: str) -> list[str]:
    return [docker, "network", "create", "--internal",
            "-o", "com.docker.network.bridge.gateway_mode_ipv4=isolated", net]


def _hardening(user: str) -> list[str]:
    return ["--read-only", "--user", user, "--cap-drop", "ALL",
            "--security-opt", "no-new-privileges", "--pids-limit", "512",
            "--memory", "4g", "--cpus", "2", "--tmpfs", "/tmp:rw,nosuid,nodev,size=1g"]  # nosec B108 - a tmpfs inside the container, not a host temp path


def proxy_argv(docker: str, *, name: str, net: str, allowed: list[str], exempt: list[str],
               module: Path, image: str = PROXY_IMAGE) -> list[str]:
    return [docker, "run", "-d", "--rm", "--name", name, "--network", net,
            *_hardening("65534:65534"),
            "--add-host", f"{HOST_ALIAS}:host-gateway",
            "-v", f"{module}:/opt/gbfleet/outside_container.py:ro",
            "-e", f"GBFLEET_PROXY_ALLOW={','.join(allowed)}",
            "-e", f"GBFLEET_PROXY_EXEMPT={','.join(exempt)}",
            image, "python", "-I", "/opt/gbfleet/outside_container.py", "proxy"]


def reviewer_user(uid: int | None = None, gid: int | None = None) -> str:
    """The non-root `uid:gid` the reviewer runs as: this host user's, so it can read the seat
    file and write the checkout, and never root."""
    uid = os.getuid() if uid is None else uid
    gid = os.getgid() if gid is None else gid
    if uid == 0:
        raise OutsideRefused("the watcher runs as root, and the reviewer must not: start the "
                             "watcher as an ordinary user")
    return f"{uid}:{gid}"


def reviewer_argv(docker: str, *, name: str, net: str, proxy: str, checkout: Path,
                  seat_file: Path, claude_bin: Path, server: str, item: str, user: str,
                  model: str = "", image: str = DEFAULT_IMAGE) -> list[str]:
    """`docker run` for the reviewer. The model token and the Graphban key are passed by name;
    nothing of the home folder, no login and no Docker socket is mounted (`refuse_exposure`
    checks the result)."""
    proxy_url = f"http://{proxy}:{PROXY_PORT}"
    cmd = ["gbfleet", "up", "--repo", "/work", "--server", container_server_url(server),
           "--adapter", "claude", "--seats-file", "/run/gbfleet/seat",
           "--wave", f"review-{item}", "--max-workers", "1"]
    if model:
        cmd += ["--model", model]
    return [docker, "run", "--rm", "--name", name, "--network", net, *_hardening(user),
            "--tmpfs", "/home/reviewer:rw,nosuid,nodev,size=1g",
            "-e", "HOME=/home/reviewer",
            "-e", f"HTTPS_PROXY={proxy_url}", "-e", f"HTTP_PROXY={proxy_url}",
            "-e", f"https_proxy={proxy_url}", "-e", f"http_proxy={proxy_url}",
            "-e", "NO_PROXY=", "-e", TOKEN_ENV, "-e", KEY_ENV,
            "-v", f"{checkout}:/work:rw",
            "-v", f"{seat_file}:/run/gbfleet/seat:ro",
            "-v", f"{claude_bin}:/usr/local/bin/claude:ro",
            "-w", "/work", image, *cmd]


def docker_client_env(source: dict[str, str], *, token: str, seat_key: str) -> dict[str, str]:
    """The ONE environment every docker call of a review runs under.

    `source` (the watcher's own) minus the host's logins, so a `-e NAME` slipped into a
    command finds no value to carry — but with what the docker client needs to reach its
    daemon kept (`_CLIENT_ENV`), so the network, the proxy and the reviewer are all made on
    the same daemon. The two by-name credentials are set to the CONTAINER's values: the
    watcher's own `GBFLEET_API_KEY` is replaced by the seat's key, never inherited."""
    env = {k: v for k, v in source.items() if k not in _LOGIN_ENV or k in _CLIENT_ENV}
    env[TOKEN_ENV] = token
    env[KEY_ENV] = seat_key
    return env


def refuse_exposure(argv: list[str], *, home: Path, env: dict[str, str] | None = None,
                    watcher_key: str = "") -> None:
    """Raise when `argv` would hand the container the home folder, a login, the Docker socket,
    root, a credential's value on the command line, or the watcher's own Graphban key.

    `env` is the docker client's environment the command runs under: a credential passed by
    name takes its value from there, so the key it would carry is checked there too."""
    home = home.resolve()
    secrets = [home / d for d in _SECRET_DIRS]
    named: set[str] = set()
    for flag, value in zip(argv, argv[1:]):
        if flag in ("-v", "--volume", "--mount"):
            src = Path(value.split(":", 1)[0].replace("source=", "").split(",")[0]).resolve()
            if src == home or src in home.parents or src == Path("/"):
                raise OutsideRefused(f"the container would mount {src}, the home folder or above")
            if "docker.sock" in str(src) or str(src).startswith("/var/run/docker") \
                    or str(src).startswith("/run/docker"):
                raise OutsideRefused("the container would be handed the Docker socket")
            if any(src == s or s in src.parents for s in secrets):
                raise OutsideRefused(f"the container would mount {src}, which holds a login")
        if flag in ("-e", "--env"):
            key, eq, val = value.partition("=")
            if key in _LOGIN_ENV:
                raise OutsideRefused(f"the container would be handed {key}, a host login")
            if key in (TOKEN_ENV, KEY_ENV) and eq:
                raise OutsideRefused(f"{key}'s value would be on argv; pass it by name")
            if not eq:
                named.add(key)
        if flag == "--env-file":
            raise OutsideRefused("the container would be handed an --env-file")
        if flag == "--user" and value.split(":")[0] in ("0", "root"):
            raise OutsideRefused("the container would run as root")
        if flag == "--privileged" or value == "--privileged":
            raise OutsideRefused("the container would run privileged")
    if "--user" not in argv:
        raise OutsideRefused("the container has no --user, so it would run as root")
    if env is not None:
        joined = " ".join(argv)
        for key in (TOKEN_ENV, KEY_ENV):
            val = env.get(key)
            if val and val in joined:
                raise OutsideRefused(f"{key}'s value is on argv")
        if KEY_ENV in named:
            key_value = env.get(KEY_ENV) or ""
            if not key_value:
                raise OutsideRefused(
                    f"the container is given no {KEY_ENV}: `gbfleet up` would exit at once")
            if watcher_key and key_value == watcher_key:
                raise OutsideRefused(
                    f"the container would be handed the watcher's own {KEY_ENV}, which can "
                    "mint seats; it gets a key limited to its review seat or none")
    if watcher_key and watcher_key in " ".join(argv):
        raise OutsideRefused(f"the watcher's own {KEY_ENV} is on argv")


# ---- one review ----------------------------------------------------------------------------

@dataclass
class OutsideReview:
    """One review's inputs. `revoke` revokes the review-only seat; it runs however it ends."""

    item: str
    checkout: Path
    seat_file: Path
    server: str
    package_sites: list[str]
    revoke: Callable[[], None]
    model: str = ""
    image: str = DEFAULT_IMAGE
    limit: int = REVIEW_TIME_LIMIT_SEC
    claude_bin: Path | None = None
    credentials: Path | None = None
    #: The Graphban key the container holds: one that can do no more than this review-only
    #: seat (GRPH-3087). Empty refuses the review before any container.
    seat_key: str = ""
    #: The watcher's own key, so a command that would carry it is refused. Never passed on.
    watcher_key: str = ""
    revoked: bool = False

    def revoke_seat(self) -> None:
        if not self.revoked:
            self.revoked = True
            self.revoke()


def run_outside_review(job: OutsideReview, *,
                       run: Callable[..., subprocess.CompletedProcess] = subprocess.run,
                       which: Callable[[str], str | None] = shutil.which,
                       now: Callable[[], float] = time.time,
                       log: Callable[[str], None] = print) -> int:
    """Start the network, the proxy and the reviewer; wait; then remove them and revoke the
    seat. Raises `OutsideRefused` (nothing started; the seat is still revoked) before a
    container is made. Returns the reviewer's exit code (124 on the time limit)."""
    docker = which("docker") or "docker"
    net = network_name(job.item)
    proxy = f"{net}-proxy"
    reviewer = f"{net}-reviewer"
    made: list[list[str]] = []  # cleanup argv, run in reverse
    #: Every docker call below runs under this one environment, so the network, the proxy,
    #: the reviewer and the cleanup all talk to the same daemon (DOCKER_HOST stays in it).
    client_env: dict[str, str] = {k: v for k, v in os.environ.items()
                                  if k not in _LOGIN_ENV or k in _CLIENT_ENV}
    client_env.pop(KEY_ENV, None)  # the watcher's own key: not even in the client's env

    def drun(argv, **kw):
        return run(argv, env=client_env, **kw)

    try:
        if not job.seat_key:
            raise OutsideRefused(
                f"the reviewer's container was given no Graphban key limited to its review "
                f"seat; `gbfleet up` needs ${KEY_ENV} and the watcher's own is never handed "
                "over, so no review started")
        if (why := runtime_problem(which=which, run=drun)):
            raise OutsideRefused(why)
        token = load_access_token(job.credentials)
        if (why := token_problem(token, limit=job.limit, now=now())):
            raise OutsideRefused(why)
        claude = job.claude_bin or (Path(p) if (p := which("claude")) else None)
        if claude is None:
            raise OutsideRefused("no `claude` binary on this host to mount into the reviewer")
        user = reviewer_user()
        allowed = allowed_targets(job.server, job.package_sites)
        exempt = [server_target(job.server)[0]]
        home = Path(os.path.expanduser("~"))
        p_argv = proxy_argv(docker, name=proxy, net=net, allowed=allowed, exempt=exempt,
                            module=Path(__file__).resolve())
        r_argv = reviewer_argv(docker, name=reviewer, net=net, proxy=proxy,
                               checkout=job.checkout, seat_file=job.seat_file,
                               claude_bin=Path(claude).resolve(), server=job.server,
                               item=job.item, user=user, model=job.model, image=job.image)
        watcher_key = job.watcher_key or os.environ.get(KEY_ENV, "")
        client_env.update(docker_client_env(os.environ, token=token.value,
                                            seat_key=job.seat_key))
        refuse_exposure(r_argv, home=home, env=client_env, watcher_key=watcher_key)
        refuse_exposure(p_argv, home=home, env=client_env, watcher_key=watcher_key)

        _must(drun, network_create_argv(docker, net), "create the reviewer's network")
        made.append([docker, "network", "rm", net])
        _must(drun, p_argv, "start the proxy")
        made.append([docker, "rm", "-f", proxy])
        _must(drun, [docker, "network", "connect", "bridge", proxy], "connect the proxy out")
        made.append([docker, "rm", "-f", reviewer])
        log(f"outside review {job.item}: reviewer container {reviewer} started; it may reach "
            + ", ".join(allowed))
        try:
            got = drun(r_argv, timeout=job.limit, stdin=subprocess.DEVNULL)
            return int(got.returncode)
        except subprocess.TimeoutExpired:
            log(f"outside review {job.item}: the {job.limit // 60} min time limit passed; "
                "the reviewer was stopped")
            return 124
    finally:
        for argv in reversed(made):
            try:
                drun(argv, capture_output=True, text=True, timeout=60)
            except (OSError, subprocess.SubprocessError) as exc:
                log(f"outside review {job.item}: `{' '.join(argv[1:])}` failed: {exc}")
        try:
            job.revoke_seat()
        except Exception as exc:  # noqa: BLE001 - reported, never swallowed silently
            log(f"outside review {job.item}: the seat could not be revoked: {exc}")


def _must(run, argv: list[str], what: str) -> None:
    got = run(argv, capture_output=True, text=True, timeout=120)
    if got.returncode != 0:
        raise OutsideRefused(f"could not {what}: `{' '.join(argv[1:4])}` exited {got.returncode}: "
                             f"{(got.stderr or '').strip()[:200]}")


class ReviewThread:
    """A running outside review as `watch_reviews` holds a child: `poll()` is None while it
    runs, then its exit code. A refusal is reported through `refused` and exits 3."""

    def __init__(self, job: OutsideReview, *, refused: Callable[[str], None],
                 log: Callable[[str], None] = print, runner=run_outside_review) -> None:
        self.code: int | None = None

        def body() -> None:
            try:
                self.code = runner(job, log=log)
            except OutsideRefused as exc:
                refused(str(exc))
                self.code = 3
            except Exception as exc:  # noqa: BLE001 - a crash still ends the review
                log(f"outside review {job.item}: {type(exc).__name__}: {exc}")
                self.code = 1

        self._t = threading.Thread(target=body, name=f"outside-{job.item}", daemon=True)
        self._t.start()

    def poll(self) -> int | None:
        return None if self._t.is_alive() else self.code


# ---- the proxy (runs inside the proxy container) --------------------------------------------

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
        host, port = _split_target(target)
        forward = b""
    else:
        parts = urlsplit(target)
        host = (parts.hostname or "").lower()
        port = parts.port or 80
        path = (parts.path or "/") + (f"?{parts.query}" if parts.query else "")
        forward = f"{method} {path} {version}\r\n".encode("latin-1") + rest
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


if __name__ == "__main__":  # the proxy container: `python -I outside_container.py proxy`
    import sys

    if sys.argv[1:] == ["proxy"]:
        def _list(name: str) -> list[str]:
            return [t for t in os.environ.get(name, "").split(",") if t]
        serve_proxy(allowed=_list("GBFLEET_PROXY_ALLOW"), exempt=_list("GBFLEET_PROXY_EXEMPT"))
