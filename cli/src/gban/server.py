"""`gban server install` — one command from `gban` to a running local Graphban (GRPH-P110).

Checks Docker, downloads the published release asset and verifies its checksum, unpacks it
into a `gban`-owned directory (`<root>/current`, the layout the box updater swaps), generates
the deployment secrets into `<root>/.env` at mode 600, starts the stack bound to this computer
only, waits for `/health`, opens the web app for the first sign-up, waits for the browser
pairing approval, then runs `gban setup` and the harness bridge step against the new server.

Three rules hold throughout:

- **No default secret, and no secret printed.** The env file is created once, at mode 600,
  with random values. Nothing here writes a secret to stdout or stderr.
- **The env file is never rewritten once it exists.** A re-run only APPENDS a generated secret
  that is missing; every other byte, including the person's own edits, stays as it was.
- **This computer only.** The web and API ports are published on 127.0.0.1 unless `--lan` is
  given; the database port is not published at all. The command never reaches another host.

The compose override that carries the bind is `gban`'s own file and is rewritten on every
run; the person's settings belong in the env file, which `gban` passes to Compose itself
(`--env-file`), so nobody has to source it.
"""
from __future__ import annotations

import base64
import hashlib
import json
import os
import secrets as secrets_mod
import shutil
import socket
import subprocess
import tarfile
import tempfile
import time
import urllib.error
import urllib.request
import webbrowser
from dataclasses import dataclass, field
from pathlib import Path

from gban import config, doctor as doctor_mod, machine as machine_mod, setup as setup_mod
from gban.client import NoSession, Refused, Unreachable, authenticated, pair_poll, pair_start
from gban.doctor import UNKNOWN, _line

ROOT_ENV = "GBAN_SERVER_HOME"
REPO = "asc-me/graphban"
LATEST_URL = f"https://api.github.com/repos/{REPO}/releases/latest"
TAG_URL = f"https://api.github.com/repos/{REPO}/releases/tags/{{tag}}"
#: The Compose project name. Not the repo's `agentledger`, so a developer's checkout stack on
#: the same laptop is never the one this command starts, stops or reads.
PROJECT = "graphban-local"
DEFAULT_WEB_PORT = 8080
DEFAULT_API_PORT = 8000
HTTPS_PORT = 8443
HEALTH_TIMEOUT = 600.0  # the first `up` builds the images
PAIR_TIMEOUT = 15 * 60.0  # owner, 2026-12-02
DOCKER_URL = "https://docs.docker.com/get-docker/"
OVERRIDE = "gban-compose.yml"
SECRET_NAMES = ("JWT_SECRET", "SECRET_ENCRYPTION_KEY", "POSTGRES_PASSWORD")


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


@dataclass
class Result:
    code: int = 0
    lines: list[dict] = field(default_factory=list)
    web_url: str = ""
    version: str = ""
    root: str = ""
    bind: str = ""


# ---- seams the tests replace ------------------------------------------------------------------


def root() -> Path:
    return Path(os.environ.get(ROOT_ENV) or (config.home() / "server"))


def _which(name: str) -> str | None:
    return shutil.which(name)


def _run(argv: list[str], **kw) -> subprocess.CompletedProcess:
    return subprocess.run(argv, capture_output=True, text=True, **kw)


def _fetch_json(url: str) -> dict:
    req = urllib.request.Request(url, headers={"Accept": "application/vnd.github+json",
                                               "User-Agent": "gban"})
    with urllib.request.urlopen(req, timeout=30) as resp:  # noqa: S310 - fixed https URL
        return json.loads(resp.read().decode("utf-8"))


def _download(url: str, dest: Path) -> None:
    req = urllib.request.Request(url, headers={"User-Agent": "gban"})
    with urllib.request.urlopen(req, timeout=300) as resp, dest.open("wb") as out:  # noqa: S310
        shutil.copyfileobj(resp, out)


def _healthy(url: str) -> bool:
    try:
        with urllib.request.urlopen(url, timeout=5) as resp:  # noqa: S310 - our own loopback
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


_sleep = time.sleep
_clock = time.monotonic


# ---- 1. prerequisites -------------------------------------------------------------------------


def check_docker() -> None:
    """Docker and Compose, before anything is downloaded."""
    if not _which("docker"):
        raise Stop(f"Docker is not installed. Install Docker Desktop (or Docker Engine with the "
                   f"Compose plugin) — {DOCKER_URL} — then run `gban server install` again.")
    info = _run(["docker", "info", "--format", "{{.ServerVersion}}"])
    if info.returncode != 0:
        raise Stop("Docker is installed but not running. Start Docker, then run "
                   "`gban server install` again.")
    compose = _run(["docker", "compose", "version", "--short"])
    if compose.returncode != 0:
        raise Stop(f"Docker Compose is missing (`docker compose version` failed). Install the "
                   f"Compose plugin — {DOCKER_URL} — then run `gban server install` again.")


def check_ports(opts: Options) -> None:
    host = "0.0.0.0" if opts.lan else "127.0.0.1"  # noqa: S104 - only with --lan
    for label, port, flag in (("web", opts.web_port, "--web-port"),
                              ("API", opts.api_port, "--api-port")):
        if not _port_free(port, host):
            raise Stop(f"the {label} port {port} is already in use on this computer. Free it, "
                       f"or pass {flag} <another port>.")


# ---- 2. the release ---------------------------------------------------------------------------


def asset_name(version: str) -> str:
    return f"graphban-{version}.tar.gz"


def find_release(version: str) -> tuple[str, str, str]:
    """(tag, asset URL, expected sha256) for `version`, or the latest published one."""
    url = TAG_URL.format(tag=version) if version else LATEST_URL
    try:
        body = _fetch_json(url)
    except (urllib.error.URLError, OSError, ValueError) as exc:
        raise Stop(f"could not read the release {version or '(latest)'} from GitHub: {exc}") from exc
    tag = str(body.get("tag_name") or "").strip()
    if not tag:
        raise Stop(f"GitHub returned no release for {version or 'latest'}")
    assets = {a.get("name"): a for a in body.get("assets") or [] if isinstance(a, dict)}
    want = asset_name(tag)
    asset = assets.get(want)
    if not asset or not asset.get("browser_download_url"):
        raise Stop(f"release {tag} has no {want} — GitHub's source zip is not a release")
    digest = str(asset.get("digest") or "")
    expected = digest.split(":", 1)[1].strip().lower() if digest.startswith("sha256:") else ""
    if not expected:
        side = assets.get(want + ".sha256")
        if side and side.get("browser_download_url"):
            with tempfile.TemporaryDirectory() as tmp:
                path = Path(tmp) / "sum"
                try:
                    _download(side["browser_download_url"], path)
                except (urllib.error.URLError, OSError) as exc:
                    raise Stop(f"could not download the checksum for {want}: {exc}") from exc
                expected = (path.read_text(encoding="utf-8").split() or [""])[0].lower()
    if len(expected) != 64:
        raise Stop(f"release {tag} publishes no sha256 for {want}; not installing an "
                   "unverified download")
    return tag, asset["browser_download_url"], expected


def fetch_verified(url: str, expected: str, dest: Path) -> None:
    """Download to `dest` and check it. A failure or a mismatch deletes the partial file."""
    try:
        _download(url, dest)
        digest = hashlib.sha256(dest.read_bytes()).hexdigest()
    except (urllib.error.URLError, OSError) as exc:
        dest.unlink(missing_ok=True)
        raise Stop(f"the download failed: {exc}. Nothing was installed.") from exc
    if digest != expected:
        dest.unlink(missing_ok=True)
        raise Stop(f"checksum mismatch for {dest.name}: expected {expected}, got {digest}. "
                   "The download was deleted; nothing was installed.")


def unpack(tarball: Path, dest: Path) -> None:
    """Unpack into `dest` (`<root>/current`). The tarball's one top-level directory becomes it.
    A release that cannot be started with Compose is refused and nothing is left behind."""
    staging = Path(tempfile.mkdtemp(prefix=".unpack-", dir=dest.parent))
    try:
        with tarfile.open(tarball, "r:gz") as tf:
            tf.extractall(staging, filter="data")
        tops = [p for p in staging.iterdir() if p.is_dir()]
        if len(tops) != 1:
            raise Stop(f"{tarball.name} is not a release: expected one top-level directory")
        if not (tops[0] / "docker-compose.yml").is_file():
            raise Stop(f"{tarball.name} carries no docker-compose.yml, so this release cannot "
                       "be started with Docker Compose. Nothing was installed.")
        tops[0].rename(dest)
    except tarfile.TarError as exc:
        raise Stop(f"{tarball.name} could not be unpacked: {exc}. Nothing was installed.") from exc
    finally:
        shutil.rmtree(staging, ignore_errors=True)


def installed_version(home: Path) -> str:
    path = home / "current" / "backend" / "app" / "version.py"
    try:
        for line in path.read_text(encoding="utf-8").splitlines():
            if line.startswith("__version__"):
                return line.split("=", 1)[1].strip().strip("\"'")
    except OSError:
        pass
    return "unknown"


# ---- 4. secrets -------------------------------------------------------------------------------


def _generate(name: str) -> str:
    if name == "SECRET_ENCRYPTION_KEY":  # a Fernet key: urlsafe base64 of 32 random bytes
        return base64.urlsafe_b64encode(os.urandom(32)).decode("ascii")
    return secrets_mod.token_urlsafe(48 if name == "JWT_SECRET" else 32)


def _keys(text: str) -> set[str]:
    out = set()
    for raw in text.splitlines():
        line = raw.strip()
        if line.startswith("export "):
            line = line[len("export "):]
        if line and not line.startswith("#") and "=" in line:
            out.add(line.split("=", 1)[0].strip())
    return out


def ensure_env(path: Path) -> list[str]:
    """Create the env file at mode 600, or append only the generated secrets it lacks.
    Returns the names added. Never returns or prints a value."""
    if not path.exists():
        body = ("# Written once by `gban server install`. Yours to edit: gban never rewrites "
                "this file,\n# it only adds a generated secret that is missing.\n")
        body += "".join(f"{name}={_generate(name)}\n" for name in SECRET_NAMES)
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(body)
        os.chmod(path, 0o600)
        return list(SECRET_NAMES)
    text = path.read_text(encoding="utf-8")
    missing = [name for name in SECRET_NAMES if name not in _keys(text)]
    if missing:
        with path.open("a", encoding="utf-8") as fh:
            if text and not text.endswith("\n"):
                fh.write("\n")
            fh.write("".join(f"{name}={_generate(name)}\n" for name in missing))
    return missing


# ---- 5/6. compose -----------------------------------------------------------------------------


def bind_host(opts: Options) -> str:
    return "0.0.0.0" if opts.lan else "127.0.0.1"  # noqa: S104 - only with --lan


def web_url(opts: Options) -> str:
    return f"http://localhost:{opts.web_port}"


def override_text(opts: Options) -> str:
    """gban's own compose override: the published ports, and what the base file does not
    forward to the API. `!override` replaces the base file's port list rather than adding to
    it, which is the only way to take the all-interfaces binding away."""
    host = bind_host(opts)
    url = web_url(opts)
    return "\n".join([
        "# Written by `gban server install` on every run. Put settings in the env file.",
        "services:",
        "  db:",
        "    ports: !reset []",
        "  api:",
        "    environment:",
        "      SECRET_ENCRYPTION_KEY: ${SECRET_ENCRYPTION_KEY:?run gban server install}",
        "      REQUIRE_STRONG_SECRET: \"true\"",
        f"      PUBLIC_WEB_URL: {url}",
        f"      CORS_ORIGINS: {url}",
        "    ports: !override",
        f"      - \"{host}:{opts.api_port}:8000\"",
        "  web:",
        "    ports: !override",
        f"      - \"{host}:{opts.web_port}:80\"",
        f"      - \"{host}:{HTTPS_PORT}:8443\"",
        "",
    ])


def compose_argv(home: Path, *act: str) -> list[str]:
    current = home / "current"
    return ["docker", "compose", "-p", PROJECT, "--project-directory", str(current),
            "--env-file", str(home / ".env"), "-f", str(current / "docker-compose.yml"),
            "-f", str(home / OVERRIDE), *act]


def start_stack(home: Path, opts: Options) -> None:
    (home / OVERRIDE).write_text(override_text(opts), encoding="utf-8")
    got = _run(compose_argv(home, "up", "-d", "--build"))
    if got.returncode != 0:
        tail = "\n".join((got.stderr or got.stdout or "").strip().splitlines()[-5:])
        raise Stop(f"`docker compose up` failed:\n{tail}\n     see "
                   f"`{' '.join(compose_argv(home, 'logs'))}`", code=1)


def wait_health(opts: Options, timeout: float = HEALTH_TIMEOUT) -> bool:
    url = f"http://127.0.0.1:{opts.api_port}/health"
    end = _clock() + timeout
    while True:
        if _healthy(url):
            return True
        if _clock() >= end:
            return False
        _sleep(2.0)


# ---- 7. first account -------------------------------------------------------------------------


def _signed_in(url: str):
    if config.settings().get("url") != url or not config.session().get("refresh_token"):
        return None
    try:
        return authenticated(url, act="server install")
    except (NoSession, Unreachable, Refused):
        return None


def pair(url: str, say) -> object:
    """Open the sign-up page and wait for the pairing approval. Returns a session client.
    Raises Stop after PAIR_TIMEOUT: the server stays up and a re-run resumes here."""
    client = _signed_in(url)
    if client is not None:
        say(f"already signed in to {url}")
        return client
    started = pair_start(url)
    opened = _open_browser(url)
    say(("opened " if opened else "open ") + f"{url} in your browser and create your account "
        "there.\n     Then open the quick-start dialog and enter this code to sign in this "
        f"computer:\n\n       {started.get('user_code', '')}\n\n     waiting up to "
        f"{int(PAIR_TIMEOUT // 60)} minutes…")
    end = _clock() + PAIR_TIMEOUT
    interval = max(float(started.get("interval", 3)), 0.0)
    while _clock() < end:
        _sleep(interval)
        try:
            got = pair_poll(url, started.get("device_code", ""))
        except Refused:
            break
        if got.get("status") == "approved" and got.get("refresh_token"):
            config.save_session(got["refresh_token"], user=got.get("email") or "")
            config.save_settings(url=url)
            return authenticated(url, act="server install")
    raise Stop("server is up, this machine is not set up yet; re-run `gban server install` "
               "to continue", code=1)


# ---- 8/9. setup and the harness bridge ---------------------------------------------------------


def setup_here(client, url: str) -> tuple[list[dict], int, str]:
    """`gban setup` for this account, then the harness step, then the machine report."""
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
    lines, code = [], 0
    if project:
        config.save_settings(project=project)
        got, code, _made = setup_mod.run(client, url, project, Path.cwd(), scope="user", install=True)
        lines += got
    elif projects:
        lines.append(_line("setup", UNKNOWN, "project",
                           f"{len(projects)} projects — `gban setup --project <id>` names one"))
    else:
        lines.append(_line("setup", UNKNOWN, "project",
                           why or "no project yet — create one in the web app (New project), "
                           "then `gban setup`"))
    bridge = setup_mod.harness_step(url, install=True)
    lines += bridge
    lines += machine_mod.send(url, project, lines)
    return lines, code, project


# ---- the command ------------------------------------------------------------------------------


def install(opts: Options, say=lambda text: None) -> Result:
    """Every step in order. Raises Stop for a refusal before or during the stack's start."""
    home = root()
    res = Result(root=str(home), bind=bind_host(opts), web_url=web_url(opts))
    check_docker()
    existing = (home / ".env").is_file() and (home / "current").is_dir()
    if existing:
        res.version = installed_version(home)
        say(f"existing install at {home} (version {res.version}); not upgrading — "
            "Settings → This box → Updates does that")
    else:
        check_ports(opts)
        tag, url, expected = find_release(opts.version)
        home.mkdir(parents=True, exist_ok=True)
        os.chmod(home, 0o700)
        if (home / "current").exists():
            shutil.rmtree(home / "current")  # an unpack with no env file: never started
        tarball = home / f".{asset_name(tag)}.part"
        say(f"downloading {asset_name(tag)}")
        fetch_verified(url, expected, tarball)
        try:
            unpack(tarball, home / "current")
        finally:
            tarball.unlink(missing_ok=True)
        res.version = tag
    added = ensure_env(home / ".env")
    if added:
        say(f"generated {', '.join(added)} into {home / '.env'} (mode 600)")
    say("starting the stack")
    start_stack(home, opts)
    if not wait_health(opts):
        raise Stop(f"the stack did not become healthy. It is left in place: `gban server "
                   f"status`, and `{' '.join(compose_argv(home, 'logs'))}`", code=1)
    say(f"healthy at {res.web_url}")
    client = pair(res.web_url, say)
    lines, code, _project = setup_here(client, res.web_url)
    res.lines = lines
    res.code = code
    return res


def summary(res: Result, opts: Options) -> str:
    out = [doctor_mod.render(res.lines)] if res.lines else []
    harness = [l for l in res.lines if l["name"].startswith("harness")]
    out += ["", f"gban: Graphban {res.version} is running at {res.web_url}",
            f"     data directory {res.root}",
            f"     bound to {res.bind}" + (" — reachable from your local network" if opts.lan
                                           else " — this computer only")]
    if not harness:
        out.append("     harness: none checked")
    for line in harness:
        out.append(f"     {line['name']}: {line['status']} — {line['detail']}")
    return "\n".join(out)
