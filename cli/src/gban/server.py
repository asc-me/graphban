"""`gban server install` — one command from `gban` to a running local Graphban (GRPH-P110).

The box it builds is a compose box exactly like ubuntu-srv (owner, 2026-12-02):

- `<root>/src` is a git clone of the public repo at the release tag — ubuntu-srv's
  `~/graphban-src`. Its HEAD is checked against the tag's commit read from the GitHub API
  before anything runs from it; a mismatch removes the clone and stops.
- `<root>/compose` is the compose directory `deploy.sh --local` syncs the tag into and builds —
  ubuntu-srv's `~/agentledger`. Its `.env` is the env file, and the only place ports live.
- `<root>/apply/apply.sock` is the compose update helper's socket
  (`scripts/graphban_compose_host.py`, run as a systemd user unit or a launchd LaunchAgent),
  so Settings → This box → Updates → Install works with no new updater code.

Three rules hold throughout:

- **No default secret, and no secret printed.** The env file is created once, at mode 600,
  with random values. Nothing here writes a secret to stdout or stderr.
- **The env file is never rewritten once it exists.** A re-run only APPENDS a generated secret
  that is missing, or a missing `WEB_PORT` / `API_PORT` / `WEB_HTTPS_PORT` with its default;
  every other byte,
  including the person's own edits, stays as it was.
- **This computer only.** The web, web HTTPS and API ports are published on 127.0.0.1 unless `--lan` is
  given; the database port is not published at all. The command never reaches another host.

The bind lives in `<root>/gban-compose.yml`, gban's own override, written on every run and kept
OUTSIDE the compose directory: `deploy.sh` syncs that directory with `--delete`. The env file
names it in `COMPOSE_FILE` (and the project in `COMPOSE_PROJECT_NAME`), so the helper's
`deploy.sh` run on an update builds the same project with the same bind as `gban` does.
"""
from __future__ import annotations

import base64
import json
import os
import plistlib
import secrets as secrets_mod
import shutil
import socket
import subprocess  # nosec B404 - fixed argv, no shell
import sys
import time
import urllib.error
import urllib.request
import webbrowser
from dataclasses import dataclass, field
from pathlib import Path

from gban import config, doctor as doctor_mod, harness as harness_mod, machine as machine_mod, playbooks, setup as setup_mod
from gban.client import TIMEOUT, NoSession, Refused, Unreachable, authenticated, pair_poll, pair_start
from gban.doctor import PASS, UNKNOWN, _line
from gban.output import Detail, Output, Problem, Step

ROOT_ENV = "GBAN_SERVER_HOME"
REPO = "asc-me/graphban"
REPO_URL = f"https://github.com/{REPO}.git"
API = f"https://api.github.com/repos/{REPO}"
LATEST_URL = f"{API}/releases/latest"
TAG_URL = f"{API}/releases/tags/{{tag}}"
COMMIT_URL = f"{API}/commits/{{tag}}"
#: The Compose project name. Not the repo's `agentledger`, so a developer's checkout stack on
#: the same laptop is never the one this command starts, stops or reads.
PROJECT = "graphban-local"
#: The Postgres volume: `<project>_<the compose file's frozen volume key>`.
VOLUME = f"{PROJECT}_agentledger_pgdata"
DEFAULT_WEB_PORT = 8080
DEFAULT_API_PORT = 8000
DEFAULT_HTTPS_PORT = 8443
HEALTH_TIMEOUT = 600.0  # a first deploy builds the images
PAIR_TIMEOUT = 10 * 60.0  # fallback for a server that omits expires_in
HELPER_WAIT = 10.0
DOCKER_URL = "https://docs.docker.com/get-docker/"
GIT_URL = "https://git-scm.com/downloads"
OVERRIDE = "gban-compose.yml"
INSTALLED = ".installed"  # written once the stack has been healthy
SECRET_NAMES = ("JWT_SECRET", "SECRET_ENCRYPTION_KEY", "POSTGRES_PASSWORD")
HELPER_LABEL = "dev.graphban.compose-host"
HELPER_UNIT = "graphban-compose-host.service"
NOT_SET_UP = ("server is up, this machine is not set up yet; re-run `gban server install` "
              "to continue")
RETRY = "re-run `gban server install` to retry"
REUSING = ("Reusing data from a previous install (use `gban server uninstall --delete-data` "
           "for a fresh start)")


class Stop(Exception):
    """The install stops here; `str()` is the one-line reason, and `code` the exit code."""

    def __init__(self, reason: str, code: int = 2):
        super().__init__(reason)
        self.code = code


@dataclass
class Options:
    version: str = ""
    lan: bool = False
    web_port: int = DEFAULT_WEB_PORT
    api_port: int = DEFAULT_API_PORT
    https_port: int = DEFAULT_HTTPS_PORT


@dataclass
class Result:
    code: int = 0
    lines: list[dict] = field(default_factory=list)
    web_url: str = ""
    version: str = ""
    root: str = ""
    bind: str = ""
    web_port: int = DEFAULT_WEB_PORT
    api_port: int = DEFAULT_API_PORT
    https_port: int = DEFAULT_HTTPS_PORT
    helper: str = ""
    #: The git checkout the install ran in, handed to `gban adopt` (GRPH-2440); "" outside one.
    adopt: str = ""


# ---- layout -----------------------------------------------------------------------------------


def root() -> Path:
    return Path(os.environ.get(ROOT_ENV) or (config.home() / "server"))


def src_dir(home: Path) -> Path:
    return home / "src"


def compose_dir(home: Path) -> Path:
    return home / "compose"


def env_path(home: Path) -> Path:
    return compose_dir(home) / ".env"


def apply_dir(home: Path) -> Path:
    return home / "apply"


def socket_path(home: Path) -> Path:
    return apply_dir(home) / "apply.sock"


# ---- seams the tests replace ------------------------------------------------------------------


def _which(name: str) -> str | None:
    return shutil.which(name)


def _run(argv: list[str], merged: bool = False, **kw) -> subprocess.CompletedProcess:
    """`merged` runs a step with stderr folded into stdout, so its output reads in the order it
    was written — a failed step's message (`_tail`) then shows the real error, not whichever
    stream happened to be non-empty (GRPH-2134)."""
    streams = {"stdout": subprocess.PIPE, "stderr": subprocess.STDOUT} if merged \
        else {"capture_output": True}
    return subprocess.run(argv, text=True, check=False, **streams, **kw)  # nosec B603


def _fetch_json(url: str) -> dict:
    """GitHub's API, https only (bandit B310: no file:// or custom scheme can reach urlopen)."""
    if not url.startswith("https://api.github.com/"):
        raise ValueError(f"refusing to fetch {url!r}: only the GitHub API over https")
    req = urllib.request.Request(url, headers={"Accept": "application/vnd.github+json",
                                               "User-Agent": "gban"})
    with urllib.request.urlopen(req, timeout=30) as resp:  # nosec B310 - https only, checked above
        return json.loads(resp.read().decode("utf-8"))


def _healthy(url: str) -> bool:
    if not url.startswith("http://127.0.0.1:"):
        return False  # our own loopback only (bandit B310)
    try:
        with urllib.request.urlopen(url, timeout=5) as resp:  # nosec B310 - loopback http, checked above
            return resp.status == 200
    except (urllib.error.URLError, OSError, ValueError):
        return False


def _open_browser(url: str) -> bool:
    try:
        return webbrowser.open(url)
    except webbrowser.Error:
        return False


def _port_free(port: int, host: str) -> bool:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        try:
            s.bind((host, port))
        except OSError:
            return False
    return True


def _socket_ready(path: Path) -> bool:
    return path.exists()


_svc_run = harness_mod._svc_run
_sleep = time.sleep
_clock = time.monotonic


def _platform() -> str:
    return sys.platform


# ---- 1. prerequisites -------------------------------------------------------------------------


def check_platform() -> None:
    plat = _platform()
    if plat != "darwin" and not plat.startswith("linux"):
        raise Stop(f"`gban server install` supports macOS and Linux; this is {plat}. "
                   "Run Graphban with Docker Compose from a clone instead (`start.sh`).")


def check_tools() -> None:
    """Docker, Compose and git, before anything is cloned."""
    if not _which("docker"):
        raise Stop(f"Docker is not installed. Install Docker Desktop (or Docker Engine with the "
                   f"Compose plugin) — {DOCKER_URL} — then run `gban server install` again.")
    if _run(["docker", "info", "--format", "{{.ServerVersion}}"]).returncode != 0:
        raise Stop("Docker is installed but not running. Start Docker, then run "
                   "`gban server install` again.")
    if _run(["docker", "compose", "version", "--short"]).returncode != 0:
        raise Stop(f"Docker Compose is missing (`docker compose version` failed). Install the "
                   f"Compose plugin — {DOCKER_URL} — then run `gban server install` again.")
    if not _which("git"):
        raise Stop(f"git is not installed. Install it — {GIT_URL} — then run "
                   "`gban server install` again.")


def _own_ports() -> set[int]:
    """Ports this install's own containers publish: those count as free (owner, 2026-12-03)."""
    got = _run(["docker", "compose", "-p", PROJECT, "ps", "--format", "json"])
    ports: set[int] = set()
    if got.returncode != 0:
        return ports
    for raw in (got.stdout or "").splitlines():
        raw = raw.strip()
        if not raw:
            continue
        try:
            rows = json.loads(raw)
        except ValueError:
            continue
        for row in rows if isinstance(rows, list) else [rows]:
            for pub in (row.get("Publishers") or []) if isinstance(row, dict) else []:
                if isinstance(pub, dict) and pub.get("PublishedPort"):
                    ports.add(int(pub["PublishedPort"]))
    return ports


def _docker_holder(port: int) -> str:
    """The running container publishing `port`, named with its compose project — or "".

    On Linux a published port belongs to a root `docker-proxy` (or to iptables alone), which
    `lsof` as the user cannot see; Docker itself can say who publishes it (GRPH-2135)."""
    got = _run(["docker", "ps", "--filter", f"publish={port}", "--format",
                '{{.Names}}\t{{.Label "com.docker.compose.project"}}'])
    if got.returncode != 0:
        return ""
    for raw in (got.stdout or "").splitlines():
        name, _, project = raw.strip().partition("\t")
        if name:
            project = project.strip()
            return (f"Docker container {name} (compose project {project})" if project
                    else f"Docker container {name}")
    return ""


def _holder(port: int) -> str:
    """lsof's name for the holder when it has one (`cmd (pid N)`), else Docker's."""
    named = harness_mod.port_holder(port)
    if "(pid " in named:
        return named
    return _docker_holder(port) or named


class PortTaken(Stop):
    """A port the install would publish is held by something else. `label` is the role (web,
    API, HTTPS), `flag` the `gban server install` flag that moves it."""

    def __init__(self, reason: str, label: str, port: int, flag: str, holder: str):
        super().__init__(reason)
        self.label, self.port, self.flag, self.holder = label, port, flag, holder


PORT_ROLES = (("web", "web_port", "--web-port"), ("API", "api_port", "--api-port"),
              ("HTTPS", "https_port", "--https-port"))
#: How far `free_port` looks past a taken port, in steps of 10 (8080, 8090, ... 8580).
PORT_SEARCH = 50


def taken_ports(web_port: int, api_port: int, lan: bool,
                https_port: int = DEFAULT_HTTPS_PORT) -> list[tuple[str, int, str, str]]:
    """Each port the install would publish that something else holds: (label, port, flag,
    holder). This install's own containers' ports count as free."""
    host = bind_host(lan)
    own = None
    taken = []
    ports = {"web_port": web_port, "api_port": api_port, "https_port": https_port}
    for label, key, flag in PORT_ROLES:
        port = ports[key]
        if _port_free(port, host):
            continue
        own = _own_ports() if own is None else own
        if port in own:
            continue
        taken.append((label, port, flag, _holder(port)))
    return taken


def free_port(port: int, lan: bool, avoid: set[int] = frozenset()) -> int | None:
    """The next free port after `port`, in steps of 10, skipping `avoid`; None if none is."""
    host = bind_host(lan)
    for step in range(1, PORT_SEARCH + 1):
        cand = port + 10 * step
        if cand > 65535:
            return None
        if cand not in avoid and _port_free(cand, host):
            return cand
    return None


def check_ports(web_port: int, api_port: int, lan: bool,
                https_port: int = DEFAULT_HTTPS_PORT) -> None:
    """Every port the override publishes, on every run (GRPH-2133: the web HTTPS port too)."""
    for label, port, flag, holder in taken_ports(web_port, api_port, lan, https_port):
        raise PortTaken(f"Port taken: the {label} port {port} is held by "
                        f"{holder or 'another program'}. Free it, or pass {flag} "
                        "<another port>.", label, port, flag, holder)


def will_read_ports_from_env() -> bool:
    """Whether an install now takes its ports from an env file already written (a re-run),
    rather than from its Options."""
    return env_path(root()).is_file()


# ---- 2/3. the release and the verified clone --------------------------------------------------


def _github(url: str, what: str) -> dict:
    try:
        return _fetch_json(url)
    except (urllib.error.URLError, OSError, ValueError) as exc:
        raise Stop(f"GitHub is not reachable ({what}: {exc}). `gban server install` needs "
                   "GitHub; there is no offline install.") from exc


def find_release(version: str) -> tuple[str, str]:
    """(tag, the tag's commit sha) for `version`, or the latest published release."""
    body = _github(TAG_URL.format(tag=version) if version else LATEST_URL,
                   f"release {version or 'latest'}")
    tag = str(body.get("tag_name") or "").strip()
    if not tag:
        raise Stop(f"GitHub returned no release for {version or 'latest'}")
    sha = str(_github(COMMIT_URL.format(tag=tag), f"commit of {tag}").get("sha") or "").strip()
    if len(sha) != 40:
        raise Stop(f"GitHub returned no commit for the tag {tag}")
    return tag, sha


def clone_verified(src: Path, tag: str, sha: str) -> None:
    """Clone the repo at `tag` into `src` and check HEAD is `sha`. On any failure the clone is
    removed and nothing is installed."""
    if src.exists():
        shutil.rmtree(src)  # a clone no install ever finished with
    got = _run(["git", "clone", "--quiet", "--branch", tag, REPO_URL, str(src)], merged=True)
    if got.returncode != 0:
        shutil.rmtree(src, ignore_errors=True)
        raise Stop(f"the clone of {REPO_URL} at {tag} failed:\n{_tail(got)}\n     "
                   "Nothing was installed.")
    head = _run(["git", "-C", str(src), "rev-parse", "HEAD"])
    have = (head.stdout or "").strip()
    if head.returncode != 0 or have != sha:
        shutil.rmtree(src, ignore_errors=True)
        raise Stop(f"the cloned HEAD {have or '(unreadable)'} is not the commit GitHub publishes "
                   f"for {tag} ({sha}). The clone was removed; nothing was installed.")


def installed_version(home: Path) -> str:
    path = compose_dir(home) / "backend" / "app" / "version.py"
    try:
        for line in path.read_text(encoding="utf-8").splitlines():
            if line.startswith("__version__"):
                return line.split("=", 1)[1].strip().strip("\"'")
    except OSError:
        pass
    return "unknown"


# ---- 5. the env file --------------------------------------------------------------------------


def _generate(name: str) -> str:
    if name == "SECRET_ENCRYPTION_KEY":  # a Fernet key: urlsafe base64 of 32 random bytes
        return base64.urlsafe_b64encode(os.urandom(32)).decode("ascii")
    return secrets_mod.token_urlsafe(48 if name == "JWT_SECRET" else 32)


def read_env(path: Path) -> dict[str, str]:
    out: dict[str, str] = {}
    try:
        text = path.read_text(encoding="utf-8")
    except OSError:
        return out
    for raw in text.splitlines():
        line = raw.strip()
        if line.startswith("export "):
            line = line[len("export "):]
        if line and not line.startswith("#") and "=" in line:
            key, value = line.split("=", 1)
            out[key.strip()] = value.strip().strip("\"'")
    return out


def env_ports(path: Path) -> tuple[int, int]:
    env = read_env(path)

    def num(key: str, default: int) -> int:
        try:
            return int(env.get(key, ""))
        except ValueError:
            return default
    return num("WEB_PORT", DEFAULT_WEB_PORT), num("API_PORT", DEFAULT_API_PORT)


def env_https_port(path: Path, default: int = DEFAULT_HTTPS_PORT) -> int:
    """`WEB_HTTPS_PORT` from the env file, or `default` when it is missing or not a number."""
    try:
        return int(read_env(path).get("WEB_HTTPS_PORT", ""))
    except ValueError:
        return default


def ensure_env(home: Path, opts: Options) -> list[str]:
    """Create the env file at mode 600, or append only what it lacks of the generated secrets
    and the three ports. Returns the names added. Never returns or prints a value."""
    path = env_path(home)
    ports = {"WEB_PORT": str(opts.web_port), "API_PORT": str(opts.api_port),
             "WEB_HTTPS_PORT": str(opts.https_port)}
    if not path.exists():
        compose = compose_dir(home)
        files = os.pathsep.join([str(compose / "docker-compose.yml"), str(home / OVERRIDE)])
        body = ("# Written once by `gban server install`. Yours to edit: gban never rewrites "
                "this file;\n# it only adds a generated secret, WEB_PORT, API_PORT or "
                "WEB_HTTPS_PORT that is missing. Ports live here.\n")
        body += "".join(f"{name}={_generate(name)}\n" for name in SECRET_NAMES)
        body += "".join(f"{k}={v}\n" for k, v in ports.items())
        body += (f"GRAPHBAN_APPLY_DIR={apply_dir(home)}\n"
                 f"COMPOSE_PROJECT_NAME={PROJECT}\n"
                 f"COMPOSE_FILE={files}\n")
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(body)
        os.chmod(path, 0o600)
        return [*SECRET_NAMES, *ports]
    text = path.read_text(encoding="utf-8")
    have = read_env(path)
    missing = [(n, _generate(n)) for n in SECRET_NAMES if n not in have]
    missing += [(k, v) for k, v in ports.items() if k not in have]
    if missing:
        with path.open("a", encoding="utf-8") as fh:
            if text and not text.endswith("\n"):
                fh.write("\n")
            fh.write("".join(f"{name}={value}\n" for name, value in missing))
    return [name for name, _ in missing]


# ---- 6/7. compose -----------------------------------------------------------------------------


def bind_host(lan: bool) -> str:
    return "0.0.0.0" if lan else "127.0.0.1"  # nosec B104 - all interfaces only with --lan


def override_text(lan: bool) -> str:
    """gban's own compose override: the bind, and what this install requires of the API (an
    encryption key and a strong JWT secret). Every other setting reaches the API through the
    base compose file. `!override` replaces the base file's port list rather than adding to it, which is the
    only way to take the all-interfaces binding away. Ports come from the env file."""
    host = bind_host(lan)
    return "\n".join([
        "# Written by `gban server install` on every run. Ports live in the env file.",
        "services:",
        "  db:",
        "    ports: !reset []",
        "  api:",
        "    environment:",
        "      SECRET_ENCRYPTION_KEY: ${SECRET_ENCRYPTION_KEY:?run gban server install}",
        "      REQUIRE_STRONG_SECRET: \"true\"",
        "      CORS_ORIGINS: ${CORS_ORIGINS:-http://localhost:${WEB_PORT:-8080}}",
        "    ports: !override",
        f"      - \"{host}:${{API_PORT:-8000}}:8000\"",
        "  web:",
        "    ports: !override",
        f"      - \"{host}:${{WEB_PORT:-8080}}:80\"",
        f"      - \"{host}:${{WEB_HTTPS_PORT:-8443}}:8443\"",
        "",
    ])


def compose_argv(home: Path, *act: str) -> list[str]:
    compose = compose_dir(home)
    return ["docker", "compose", "-p", PROJECT, "--project-directory", str(compose),
            "--env-file", str(env_path(home)), "-f", str(compose / "docker-compose.yml"),
            "-f", str(home / OVERRIDE), *act]


def _tail(got: subprocess.CompletedProcess, n: int = 5) -> str:
    """The last `n` lines of a step's output. A step run `merged` has it all on stdout, in order;
    otherwise both streams are kept — picking one (`stderr or stdout`) hid a Docker error on
    stdout behind git's progress line on stderr (GRPH-2134)."""
    out = "\n".join(s.strip() for s in (got.stdout, got.stderr) if s and s.strip())
    return "\n".join(out.splitlines()[-n:])


def deploy(home: Path, tag: str) -> None:
    """The clone's own `deploy.sh --local` into the compose directory — the path the update
    helper takes on every later update. It syncs the tag and runs `docker compose up --build`
    there, which reads COMPOSE_FILE / COMPOSE_PROJECT_NAME from the env file beside it."""
    src = src_dir(home)
    got = _run(["bash", str(src / "scripts" / "deploy.sh"), "--local", "--dir",
                str(compose_dir(home)), tag], cwd=str(src), merged=True)
    if got.returncode != 0:
        raise Stop(f"`deploy.sh --local` failed:\n{_tail(got)}\n     the stack is left in place: "
                   f"`gban server status`, and `{' '.join(compose_argv(home, 'logs'))}`", code=1)


def start_stack(home: Path) -> None:
    got = _run(compose_argv(home, "up", "-d"), merged=True)
    if got.returncode != 0:
        raise Stop(f"`docker compose up` failed:\n{_tail(got)}\n     see "
                   f"`{' '.join(compose_argv(home, 'logs'))}`", code=1)


def stack_present(home: Path) -> bool:
    got = _run(compose_argv(home, "ps", "-a", "-q"))
    return got.returncode == 0 and bool((got.stdout or "").strip())


def volume_present() -> bool:
    return _run(["docker", "volume", "inspect", VOLUME]).returncode == 0


def wait_health(api_port: int, timeout: float = HEALTH_TIMEOUT) -> bool:
    url = f"http://127.0.0.1:{api_port}/health"
    end = _clock() + timeout
    while True:
        if _healthy(url):
            return True
        if _clock() >= end:
            return False
        _sleep(2.0)


# ---- 8. the compose update helper -------------------------------------------------------------


def helper_kind() -> str:
    return "launchd" if _platform() == "darwin" else "systemd"


def helper_unit_path(kind: str) -> Path:
    if kind == "launchd":
        return Path.home() / "Library" / "LaunchAgents" / f"{HELPER_LABEL}.plist"
    return Path.home() / ".config" / "systemd" / "user" / HELPER_UNIT


def _python(kind: str) -> str:
    if kind == "systemd" and Path("/usr/bin/python3").is_file():
        return "/usr/bin/python3"  # what the shipped unit names
    return sys.executable


def _unit_arg(path: Path | str) -> str:
    text = str(path)
    return f'"{text}"' if any(c.isspace() for c in text) else text


def render_helper_systemd(home: Path, shipped: str, path_env: str) -> str:
    """The shipped `scripts/graphban-compose-host.service`, pointed at this install's clone,
    compose directory and socket, with this shell's PATH (deploy.sh needs docker, git, rsync)."""
    text = (shipped.replace("/usr/bin/python3", _python("systemd"))
            .replace("%h/graphban-src", _unit_arg(src_dir(home)))
            .replace("%h/agentledger", _unit_arg(compose_dir(home)))
            .replace("%h/.graphban-apply/apply.sock", _unit_arg(socket_path(home))))
    return text.replace("[Service]\n", f"[Service]\nEnvironment=PATH={path_env}\n", 1)


def render_helper_launchd(home: Path, path_env: str) -> str:
    """The shipped LaunchAgent template (`data/graphban-compose-host.plist`) with its @…@
    values filled. Parsed and dumped by plistlib, so a path is never spliced into XML."""
    template = (Path(__file__).resolve().parent / "data" / "graphban-compose-host.plist").read_bytes()
    values = {"@PYTHON@": _python("launchd"), "@REPO@": str(src_dir(home)),
              "@DIR@": str(compose_dir(home)), "@SOCKET@": str(socket_path(home)),
              "@PATH@": path_env, "@LOG@": str(apply_dir(home) / "helper.log")}

    def fill(node):
        if isinstance(node, str):
            for key, value in values.items():
                node = node.replace(key, value)
            return node
        if isinstance(node, list):
            return [fill(v) for v in node]
        if isinstance(node, dict):
            return {k: fill(v) for k, v in node.items()}
        return node
    return plistlib.dumps(fill(plistlib.loads(template)), sort_keys=True).decode("utf-8")


def install_helper(home: Path) -> str:
    """Write and load the helper unit. Returns its state line for the summary. A helper that
    will not start never fails the install, and never reads as working."""
    kind = helper_kind()
    path_env = os.environ.get("PATH", "")
    apply = apply_dir(home)
    apply.mkdir(parents=True, exist_ok=True)
    os.chmod(apply, 0o700)
    if kind == "launchd":
        text = render_helper_launchd(home, path_env)
    else:
        shipped = (src_dir(home) / "scripts" / HELPER_UNIT).read_text(encoding="utf-8")
        text = render_helper_systemd(home, shipped, path_env)
    unit = helper_unit_path(kind)
    unit.parent.mkdir(parents=True, exist_ok=True)
    unit.write_text(text, encoding="utf-8")
    if kind == "launchd":
        domain = harness_mod._gui_domain()
        _svc_run(["launchctl", "bootout", f"{domain}/{HELPER_LABEL}"])
        code, out = _svc_run(["launchctl", "bootstrap", domain, str(unit)])
        if code != 0:  # bootout is asynchronous; one retry
            code, out = _svc_run(["launchctl", "bootstrap", domain, str(unit)])
    else:
        _svc_run(["systemctl", "--user", "daemon-reload"])
        code, out = _svc_run(["systemctl", "--user", "enable", "--now", HELPER_UNIT])
        if code == 0:
            _svc_run(["systemctl", "--user", "restart", HELPER_UNIT])
    retry = RETRY
    if code != 0:
        return (f"not running — the service manager refused {unit}: {out}. Settings → Updates "
                f"cannot install until it runs; {retry}")
    end = _clock() + HELPER_WAIT
    while not _socket_ready(socket_path(home)):
        if _clock() >= end:
            return (f"installed {unit} but its socket {socket_path(home)} has not appeared. "
                    f"Settings → Updates cannot install until it runs; {retry}")
        _sleep(0.5)
    return f"running ({unit}); Settings → This box → Updates can install"


# ---- 9. first account -------------------------------------------------------------------------


def _signed_in(url: str):
    if config.settings().get("url") != url or not config.session().get("refresh_token"):
        return None
    try:
        return authenticated(url, act="server install")
    except (NoSession, Unreachable, Refused):
        return None


def pair(url: str, say) -> object:
    """Print the sign-up URL, try a browser, and wait for the pairing approval. Returns a
    session client. Raises Stop at expiry: the server stays up and a re-run resumes
    here."""
    client = _signed_in(url)
    if client is not None:
        say(f"already signed in to {url}")
        return client
    # The code is already ageing by the time the response arrives.
    requested = _clock()
    try:
        started = pair_start(url)
    except (Refused, Unreachable) as exc:  # the server is up; only this machine's sign-in waits
        raise Stop(f"{NOT_SET_UP} (pairing could not start: {exc})", code=1) from exc
    lifetime = float(started.get("expires_in", PAIR_TIMEOUT))
    end = requested + lifetime
    opened = _open_browser(url)
    say(f"create your account at {url}" + ("" if opened else
        " (no browser opened here — open that address in any browser; over SSH that is normal)")
        + ".\n     Then open the quick-start dialog and enter this code to sign in this "
        f"computer:\n\n       {started.get('user_code', '')}\n\n     waiting up to "
        f"{lifetime / 60:g} minutes…")
    interval = max(float(started.get("interval", 3)), 0.0)
    while (remaining := end - _clock()) > 0:
        _sleep(min(interval, remaining))
        remaining = end - _clock()
        if remaining <= 0:
            break
        try:
            got = pair_poll(url, started.get("device_code", ""), timeout=min(TIMEOUT, remaining))
        except Refused:
            break
        except Unreachable:
            continue  # a blip while the person signs up; the deadline still holds
        if got.get("status") == "approved" and got.get("refresh_token"):
            config.save_session(got["refresh_token"], user=got.get("email") or "")
            config.save_settings(url=url)
            return authenticated(url, act="server install")
    raise Stop(NOT_SET_UP, code=1)


# ---- 10/11. setup and the harness bridge -------------------------------------------------------


NEXT_STEP = "`cd <your repo> && gban adopt`"
ADOPT_NEXT = "`gban adopt` plans it next, inside a manifest; no `gban setup` ran on it"


def setup_here(client, url: str, repo: Path | None = None) -> tuple[list[dict], int, str]:
    """The project step, then the harness step, then the machine report.

    Inside a git checkout (`repo`) no `gban setup` runs on it: the caller hands the checkout to
    `gban adopt`, so every change to the repo is in a manifest an undo can reverse (GRPH-2440).
    Outside one, `gban setup` runs only when exactly one project can be named, as before."""
    lines, code, project = [], 0, ""
    if repo is not None:
        lines.append(_line("setup", PASS, "project",
                           f"{repo} is a git checkout: {ADOPT_NEXT}"))
        lines += setup_mod.harness_step(url, install=True)
        lines += machine_mod.send(url, config.settings().get("project", ""), lines)
        return lines, code, project
    try:
        rows = client.call("GET", "/api/projects")
    except (Refused, Unreachable) as exc:
        rows, why = [], str(exc)
    else:
        why = ""
    projects = [p.get("id", "") for p in (rows if isinstance(rows, list) else [])
                if isinstance(p, dict) and p.get("id")]
    stored = config.settings().get("project", "")
    project = stored if stored in projects else (projects[0] if len(projects) == 1 else "")
    if project:
        config.save_settings(project=project)
        got, code, _made = setup_mod.run(client, url, project, Path.cwd(), scope="user", install=True)
        lines += got
    elif projects:
        lines.append(_line("setup", UNKNOWN, "project",
                           f"{len(projects)} projects — {NEXT_STEP} matches your repository to "
                           "one, or plans a new one named after it"))
    else:
        lines.append(_line("setup", UNKNOWN, "project",
                           why or f"no project yet — {NEXT_STEP}: it plans one named after the "
                           "directory, and `gban adopt --apply` creates it"))
    lines += setup_mod.harness_step(url, install=True)
    lines += machine_mod.send(url, project, lines)
    return lines, code, project


# ---- the command ------------------------------------------------------------------------------


def install(opts: Options, say=lambda text: None, hand_off: bool = True) -> Result:
    """Every step in order. Raises Stop for a refusal before or during the stack's start.

    `hand_off=False` is `gban adopt` installing a server in-process (GRPH-2436): the install
    keeps every step and failure mode of its own, but names no checkout to hand to `gban
    adopt` (`res.adopt` stays ""), because the adopt that called it carries on by itself; the
    two never recurse."""
    check_platform()
    home = root()
    res = Result(root=str(home), bind=bind_host(opts.lan))
    check_tools()
    env = env_path(home)
    existing = env.is_file()
    deployed = (compose_dir(home) / "docker-compose.yml").is_file()
    if existing and (home / INSTALLED).is_file():
        if not volume_present():
            raise Stop(f"the database volume {VOLUME} is gone, but the env file {env} is still "
                       "here: the data is lost. gban will not create an empty database over it. "
                       "For a fresh start: `gban server uninstall`, then `gban server install`.",
                       code=1)
        if not stack_present(home):
            say(REUSING)
    web_port, api_port = env_ports(env) if existing else (opts.web_port, opts.api_port)
    # A missing WEB_HTTPS_PORT is about to be added from the flag, so that is the one to check.
    https_port = env_https_port(env, opts.https_port) if existing else opts.https_port
    check_ports(web_port, api_port, opts.lan, https_port)
    tag = ""
    if deployed:
        res.version = installed_version(home)
        say(f"existing install at {home} (version {res.version}); not upgrading — "
            "Settings → This box → Updates does that")
        if not (src_dir(home) / ".git").exists():  # the helper's clone is gone: repair it
            home_tag, sha = find_release(res.version)
            say(f"cloning {REPO_URL} at {home_tag} again for the update helper")
            clone_verified(src_dir(home), home_tag, sha)
    else:
        tag, sha = find_release(opts.version)
        home.mkdir(parents=True, exist_ok=True)
        os.chmod(home, 0o700)
        say(f"cloning {REPO_URL} at {tag}")
        clone_verified(src_dir(home), tag, sha)
        res.version = tag
    compose_dir(home).mkdir(parents=True, exist_ok=True)
    apply_dir(home).mkdir(parents=True, exist_ok=True)
    os.chmod(apply_dir(home), 0o700)
    added = ensure_env(home, opts)
    if added:
        say(f"wrote {', '.join(added)} into {env} (mode 600)")
    res.web_port, res.api_port = env_ports(env)
    res.https_port = env_https_port(env)
    res.web_url = f"http://localhost:{res.web_port}"
    (home / OVERRIDE).write_text(override_text(opts.lan), encoding="utf-8")
    if tag:
        say(f"deploying {tag} into {compose_dir(home)} (the first build takes a few minutes)")
        deploy(home, tag)
    else:
        say("starting the stack")
        start_stack(home)
    if not wait_health(res.api_port):
        raise Stop("the stack did not become healthy. It is left in place: `gban server "
                   f"status`, and `{' '.join(compose_argv(home, 'logs'))}`", code=1)
    (home / INSTALLED).touch()
    say(f"healthy at {res.web_url}")
    res.helper = install_helper(home)
    client = pair(res.web_url, say)
    # Only an install that succeeded gets here: healthy, paired, URL and session stored. The
    # checkout is handed to `gban adopt` by the caller, after this (GRPH-2440).
    repo = playbooks.checkout(Path.cwd())
    res.adopt = str(repo) if repo is not None and hand_off else ""
    lines, code, _project = setup_here(client, res.web_url, repo)
    res.lines = lines
    res.code = code
    return res


def _said_apart(text: str) -> str:
    """A check's words without the next step written into them: the layout prints that on a
    line of its own. The words themselves stay whole in `--json`."""
    for step in (ADOPT_NEXT, NEXT_STEP):
        text = text.split(step)[0]
    return text.replace(f"; {RETRY}", "").rstrip(" —:")


def summary(res: Result, opts: Options, next_step: bool = True,
            more: Step | None = None) -> Output:
    """`server install`'s report. `more` is one more next step (`gban adopt --all`,
    GRPH-2691), printed after the first."""
    home = Path(res.root)
    retry = Step("gban server install" + (" --lan" if opts.lan else ""), "run again to retry")
    harness = [l for l in res.lines if l["name"].startswith("harness") or l["name"] == "report"]
    # A harness step that failed (bridge will not bind, report refused) never fails the install,
    # but it is named with its retry command and the harness is said NOT to be offered.
    # A harness CLI that is merely not signed in is not a failed step; a bridge warning beside a
    # bridge that came up is not one either.
    bridge = [l for l in harness if l["name"] == "harness bridge"]
    bridge_up = any(l["status"] == PASS for l in bridge)
    failed = [l for l in harness if l["status"] != PASS
              and (l["name"] == "report" or (l["name"] == "harness bridge" and not bridge_up))]
    problems, unchecked, checked = doctor_mod.layout(
        [{**l, "detail": _said_apart(l["detail"]).replace(harness_mod.ADD_LATER,
                                                          harness_mod.ADD_LATER_WORDS)}
         for l in res.lines if l not in failed])
    problems += [Problem(f"{l['name']}: {l['status']} — {l['detail']}", retry) for l in failed]
    if RETRY in res.helper:
        problems.append(Problem(f"update helper: {_said_apart(res.helper)}", retry))
    details = [
        Detail("compose directory", str(compose_dir(home))),
        Detail("source directory", str(src_dir(home))),
        Detail(f"web {res.bind}:{res.web_port}, HTTPS {res.bind}:{res.https_port}, "
               f"API {res.bind}:{res.api_port}"
               + (" — reachable from your local network" if opts.lan
                  else " — this computer only"))]
    if RETRY not in res.helper:
        details.append(Detail("update helper", res.helper))
    if not harness:
        details.append(Detail("harness", "none checked"))
    if failed:
        details.append(Detail(
            "the local harness is NOT available to the server until "
            f"{', '.join(dict.fromkeys(l['name'] for l in failed))} is fixed"))
    steps = []
    if next_step:
        steps.append(Step("gban adopt", f"plan {res.adopt}" if res.adopt else
                          "run in your repository, plan it"))
        if more:
            steps.append(more)
        if any(harness_mod.ADD_LATER in l["detail"] for l in res.lines):
            steps.append(Step("gban harness install",
                              "once Claude Code or Grok is installed and signed in, offer it"))
    return Output(result=f"gban: Graphban {res.version} is running at {res.web_url}",
                  problems=problems, not_checked=unchecked, details=details + checked,
                  next=steps)


# ---- lifecycle: status / stop / start / uninstall (GRPH-2126) ----------------------------------


def _require_install(home: Path) -> Path:
    """The env file is what an install is. Without it there is nothing to start or read."""
    env = env_path(home)
    if not env.is_file():
        raise Stop(f"no Graphban installed by gban here ({env} does not exist). "
                   "Run `gban server install`.", code=1)
    return env


def installed_bind(home: Path) -> str:
    """The bind address the last install wrote into gban's override: all interfaces only
    with `--lan`, else this computer. An unreadable override reads as the default."""
    try:
        text = (home / OVERRIDE).read_text(encoding="utf-8")
    except OSError:
        return bind_host(False)
    return bind_host("\"0.0.0.0:" in text)  # nosec B104 - reading the override, not binding


def ensure_ports(home: Path) -> list[str]:
    """Append a missing WEB_PORT / API_PORT / WEB_HTTPS_PORT with its default (owner,
    2026-12-03). Nothing else in the env file changes — not even a missing secret; that is
    `install`'s repair."""
    path = _require_install(home)
    have = read_env(path)
    missing = [(k, v) for k, v in (("WEB_PORT", DEFAULT_WEB_PORT), ("API_PORT", DEFAULT_API_PORT),
                                   ("WEB_HTTPS_PORT", DEFAULT_HTTPS_PORT))
               if k not in have]
    if missing:
        text = path.read_text(encoding="utf-8")
        with path.open("a", encoding="utf-8") as fh:
            if text and not text.endswith("\n"):
                fh.write("\n")
            fh.write("".join(f"{k}={v}\n" for k, v in missing))
    return [k for k, _ in missing]


def containers(home: Path) -> list[dict]:
    """`docker compose ps` for this install's project: name, service, state, health."""
    got = _run(compose_argv(home, "ps", "-a", "--format", "json"))
    rows: list[dict] = []
    if got.returncode != 0:
        return rows
    for raw in (got.stdout or "").splitlines():
        raw = raw.strip()
        if not raw:
            continue
        try:
            parsed = json.loads(raw)
        except ValueError:
            continue
        for row in parsed if isinstance(parsed, list) else [parsed]:
            if isinstance(row, dict):
                rows.append({"name": row.get("Name", ""), "service": row.get("Service", ""),
                             "state": row.get("State", ""), "health": row.get("Health", "")})
    return rows


#: How `--json` says what adds the helper; the printed status gives it as a command instead.
HELPER_ADDS = "; `gban server install` adds it"


def helper_state(home: Path) -> str:
    kind = helper_kind()
    unit = helper_unit_path(kind)
    if not unit.exists():
        return f"not installed — Settings → Updates cannot install{HELPER_ADDS}"
    if kind == "launchd":
        code, _ = _svc_run(["launchctl", "print", f"{harness_mod._gui_domain()}/{HELPER_LABEL}"])
    else:
        code, _ = _svc_run(["systemctl", "--user", "is-active", "--quiet", HELPER_UNIT])
    if code != 0:
        return f"installed ({unit}) but not running"
    if not _socket_ready(socket_path(home)):
        return f"running ({unit}) but its socket {socket_path(home)} is missing"
    return f"running ({unit})"


def _bridge_kind() -> str:
    return "launchd" if _platform() == "darwin" else "systemd"


def bridge_state() -> str:
    kind = _bridge_kind()
    if not harness_mod.unit_path(kind).exists():
        return "not installed"
    code, _ = (_svc_run(["launchctl", "print", f"{harness_mod._gui_domain()}/{harness_mod.LABEL}"])
               if kind == "launchd" else
               _svc_run(["systemctl", "--user", "is-active", "--quiet", harness_mod.UNIT]))
    return (f"running ({harness_mod.unit_path(kind)})" if code == 0 else
            f"installed ({harness_mod.unit_path(kind)}) but not running")


def installed_url() -> str:
    """The web URL of a server `gban server install` set up on this computer, or "" when there
    is none (GRPH-2436). Reads the install's own files only: no docker call, no network."""
    home = root()
    env = env_path(home)
    if not ((home / INSTALLED).is_file() and env.is_file()):
        return ""
    web, _api = env_ports(env)
    return f"http://localhost:{web}"


def status() -> dict:
    """Everything `gban server status` prints. Ports come from the env file only."""
    home = root()
    env = _require_install(home)
    web, api = env_ports(env)
    https = env_https_port(env)
    bind = installed_bind(home)
    return {"root": str(home), "version": installed_version(home),
            "compose_dir": str(compose_dir(home)), "source_dir": str(src_dir(home)),
            "env_file": str(env), "bind": bind,
            "web": f"{bind}:{web}", "api": f"{bind}:{api}", "https": f"{bind}:{https}",
            "web_port": web, "api_port": api, "https_port": https,
            "url": f"http://localhost:{web}",
            "healthy": _healthy(f"http://127.0.0.1:{api}/health"),
            "containers": containers(home), "helper": helper_state(home),
            "bridge": bridge_state()}


def status_layout(st: dict) -> Output:
    """What `gban server status` prints. No container, or no update helper, is a problem with
    the command that fixes it."""
    problems = []
    details = [
        Detail("compose directory", st["compose_dir"]),
        Detail("source directory", st["source_dir"]),
        Detail(f"web {st['web']}, HTTPS {st['https']}, API {st['api']}"
               + (" — reachable from your local network" if st["bind"] == "0.0.0.0"  # nosec B104
                  else " — this computer only"))]
    if not st["containers"]:
        problems.append(Problem("no containers (stopped and removed, or never started)",
                                Step("gban server start", "start the stack")))
    if HELPER_ADDS in st["helper"]:
        problems.append(Problem(f"update helper: {st['helper'].replace(HELPER_ADDS, '')}",
                                Step("gban server install", "add it")))
    else:
        details.append(Detail("update helper", st["helper"]))
    details.append(Detail("harness bridge", st["bridge"]))
    details += [Detail(f"container {c['service'] or c['name']}",
                       c["state"] + (f" ({c['health']})" if c["health"] else ""))
                for c in st["containers"]]
    return Output(result=f"gban: Graphban {st['version']} — "
                         f"{'healthy' if st['healthy'] else 'NOT healthy'} at {st['url']}",
                  problems=problems, details=details)


def stop() -> None:
    home = root()
    _require_install(home)
    got = _run(compose_argv(home, "stop"), merged=True)
    if got.returncode != 0:
        raise Stop(f"`docker compose stop` failed:\n{_tail(got)}", code=1)


def start(say=lambda text: None) -> dict:
    """Start the installed stack. Re-adds a missing port, re-checks all three against the machine
    (this install's own containers count as free), then waits for `/health`."""
    home = root()
    env = _require_install(home)
    added = ensure_ports(home)
    if added:
        say(f"added {', '.join(added)} with the default into {env}")
    web, api = env_ports(env)
    https = env_https_port(env)
    bind = installed_bind(home)
    check_ports(web, api, bind != "127.0.0.1", https)
    start_stack(home)
    if not wait_health(api):
        raise Stop("the stack did not become healthy. It is left in place: `gban server "
                   f"status`, and `{' '.join(compose_argv(home, 'logs'))}`", code=1)
    return {"url": f"http://localhost:{web}", "web": f"{bind}:{web}", "api": f"{bind}:{api}",
            "https": f"{bind}:{https}"}


def remove_helper() -> list[str]:
    kind = helper_kind()
    unit = helper_unit_path(kind)
    if kind == "launchd":
        _svc_run(["launchctl", "bootout", f"{harness_mod._gui_domain()}/{HELPER_LABEL}"])
    else:
        _svc_run(["systemctl", "--user", "disable", "--now", HELPER_UNIT])
    removed = []
    if unit.exists():
        unit.unlink()
        removed.append(str(unit))
    if kind == "systemd":
        _svc_run(["systemctl", "--user", "daemon-reload"])
    return removed


def uninstall(delete_data: bool = False, confirm=lambda: False) -> dict:
    """Stop and remove the stack, the update-helper service and the bridge service. The data
    volume and the env file (the database password lives there) stay unless `delete_data`,
    and `confirm()` must say yes first. A refused confirmation removes nothing."""
    home = root()
    env = env_path(home)
    if delete_data and not confirm():
        raise Stop("not confirmed; nothing was removed", code=1)
    if env.is_file():
        got = _run(compose_argv(home, "down", "--remove-orphans", *(["-v"] if delete_data else [])),
                   merged=True)
        if got.returncode != 0:
            raise Stop(f"`docker compose down` failed:\n{_tail(got)}", code=1)
    removed = remove_helper()
    removed += harness_mod.uninstall(kind=_bridge_kind(), run=_svc_run)
    if delete_data:
        _run(["docker", "volume", "rm", "-f", VOLUME])
        if home.exists():
            shutil.rmtree(home)
            removed.append(str(home))
    return {"removed": removed, "data_kept": not delete_data,
            "env_file": "" if delete_data else str(env), "volume": "" if delete_data else VOLUME}
