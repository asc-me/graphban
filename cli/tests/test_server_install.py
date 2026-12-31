"""`gban server install` (GRPH-2124): Docker, git, the GitHub release lookup, `deploy.sh`, the
service manager, the browser pairing and the harness probes are faked; everything between them
is the real code.

Nothing here starts a container, clones a repo, opens a browser, reaches GitHub or installs a
service. The command supports macOS and Linux only (launchd / systemd, bash for deploy.sh), so
the module is skipped on Windows; `test_windows_is_refused_up_front` pins the refusal.
"""
from __future__ import annotations

import os
import shutil
import stat
import subprocess
import sys

import pytest

from gban import cli as cli_mod, config, harness as harness_mod, machine as machine_mod, server as server_mod, setup as setup_mod
from gban.doctor import PASS, _line

POSIX = pytest.mark.skipif(sys.platform == "win32", reason="gban server install is macOS/Linux")
VERSION = "2026.12.9"
SHA = "a" * 40
SHIPPED_UNIT = (
    "[Unit]\nDescription=Graphban compose apply helper\n\n[Service]\nType=simple\n"
    "ExecStart=/usr/bin/python3 %h/graphban-src/scripts/graphban_compose_host.py listen "
    "--repo %h/graphban-src --dir %h/agentledger --socket %h/.graphban-apply/apply.sock\n"
    "Restart=on-failure\n\n[Install]\nWantedBy=default.target\n")
DEFAULTS = ("dev-secret-change-me-in-production-0123456789abcdef",
            "change-me-to-a-long-random-string-at-least-32-bytes", "agentledger")


class World:
    """Every fake, and a record of what the install asked of each."""

    def __init__(self, tmp_path, monkeypatch, platform="linux"):
        self.tmp = tmp_path
        self.runs: list[list[str]] = []
        self.svc: list[list[str]] = []
        self.fetched: list[str] = []
        self.opened: list[str] = []
        self.health: list[str] = []
        self.setup_clients: list[str] = []
        self.reports: list[tuple[str, list]] = []
        self.installs: list[str] = []
        self.missing: set[str] = set()
        self.docker_running = True
        self.docker_ps = ""
        self.head = SHA
        self.volume = True
        self.stack = False
        self.polls = 0
        self.approve_after = 2
        self.browser = True
        self.now = 0.0
        self.platform = platform
        m = monkeypatch
        m.setenv(config.HOME_ENV, str(tmp_path / "gbanhome"))
        m.setenv(server_mod.ROOT_ENV, str(tmp_path / "server"))
        m.setenv("HOME", str(tmp_path / "home"))
        m.chdir(tmp_path)
        m.setattr(server_mod, "_platform", lambda: self.platform)
        m.setattr(server_mod, "_which", lambda name: None if name in self.missing else f"/usr/bin/{name}")
        m.setattr(shutil, "which", lambda name: f"/usr/bin/{name}"
                  if name in ("claude", "grok") else None)
        m.setattr(server_mod, "_run", self._run)
        m.setattr(server_mod, "_svc_run", self._svc_run)
        m.setattr(server_mod, "_fetch_json", self._fetch_json)
        m.setattr(server_mod, "_healthy", self._healthy)
        m.setattr(server_mod, "_open_browser", self._open)
        m.setattr(server_mod, "_port_free", lambda port, host: True)
        m.setattr(server_mod, "_socket_ready", lambda path: True)
        m.setattr(server_mod, "_sleep", self._sleep)
        m.setattr(server_mod, "_clock", lambda: self.now)
        m.setattr(server_mod, "pair_start", lambda url: {
            "device_code": "dev-1", "user_code": "ABCD-1234", "interval": 1, "expires_in": 600})
        m.setattr(server_mod, "pair_poll", self._pair_poll)
        m.setattr(server_mod, "authenticated", self._authenticated)
        m.setattr(setup_mod, "run", self._setup_run)
        m.setattr(harness_mod, "install", self._install)
        m.setattr(harness_mod, "wait_healthy", lambda port, token: harness_mod.RUNNING)
        m.setattr(machine_mod, "probe", lambda name: {"state": "available"})
        m.setattr(machine_mod, "send", lambda url, project, lines: self.reports.append(
            (project, list(lines))) or [])

    # ---- fakes ----

    def _sleep(self, s):
        self.now += s

    def _done(self, argv, code=0, out=""):
        return subprocess.CompletedProcess(argv, code, out, "" if code == 0 else "failed")

    def _run(self, argv, **kw):
        self.runs.append(list(argv))
        if argv[:2] == ["docker", "info"]:
            return self._done(argv, 0 if self.docker_running else 1)
        if argv[:2] == ["git", "clone"]:
            dest = argv[-1]
            os.makedirs(os.path.join(dest, "scripts"), exist_ok=True)
            os.makedirs(os.path.join(dest, ".git"), exist_ok=True)
            with open(os.path.join(dest, "scripts", "graphban-compose-host.service"), "w") as fh:
                fh.write(SHIPPED_UNIT)
            return self._done(argv)
        if argv[:2] == ["git", "-C"] and "rev-parse" in argv:
            return self._done(argv, 0, self.head + "\n")
        if argv[0] == "bash" and argv[1].endswith("deploy.sh"):
            compose = argv[argv.index("--dir") + 1]
            os.makedirs(os.path.join(compose, "backend", "app"), exist_ok=True)
            with open(os.path.join(compose, "docker-compose.yml"), "w") as fh:
                fh.write("name: agentledger\n")
            with open(os.path.join(compose, "backend", "app", "version.py"), "w") as fh:
                fh.write(f'__version__ = "{VERSION}"\n')
            self.stack = True
            return self._done(argv)
        if argv[:2] == ["docker", "ps"]:
            return self._done(argv, 0, self.docker_ps)
        if argv[:3] == ["docker", "volume", "inspect"]:
            return self._done(argv, 0 if self.volume else 1)
        if argv[:2] == ["docker", "compose"] and "ps" in argv:
            return self._done(argv, 0, "abc\n" if self.stack else "")
        if argv[:2] == ["docker", "compose"] and "up" in argv:
            self.stack = True
        return self._done(argv)

    def _svc_run(self, argv, timeout=20.0):
        self.svc.append(list(argv))
        return 0, ""

    def _fetch_json(self, url):
        self.fetched.append(url)
        if "/commits/" in url:
            return {"sha": SHA}
        return {"tag_name": VERSION}

    def _healthy(self, url):
        self.health.append(url)
        return len(self.health) >= 2

    def _open(self, url):
        self.opened.append(url)
        return self.browser

    def _pair_poll(self, url, device, *, timeout=None):
        self.polls += 1
        if self.polls < self.approve_after:
            return {"status": "pending"}
        return {"status": "approved", "email": "me@example.com", "refresh_token": "R-paired"}

    def _authenticated(self, url, act=""):
        world = self

        class Client:
            refresh = config.session().get("refresh_token")

            def call(self, method, path, body=None):
                assert (method, path) == ("GET", "/api/projects")
                return [{"id": "core", "name": "Core"}]
        assert world.opened, "the session is used only after the sign-up page was offered"
        return Client()

    def _setup_run(self, client, url, project, repo, **kw):
        self.setup_clients.append(client.refresh)
        return [_line("config", PASS, "written", "x")], 0, {}

    def _install(self):
        self.installs.append("install")
        harness_mod.mint_token(harness_mod.DEFAULT_PORT)
        return harness_mod.unit_path("systemd"), []

    # ---- views ----

    @property
    def root(self):
        return self.tmp / "server"

    @property
    def env(self):
        return self.root / "compose" / ".env"

    def clones(self):
        return [r for r in self.runs if r[:2] == ["git", "clone"]]

    def deploys(self):
        return [r for r in self.runs if r[0] == "bash" and r[1].endswith("deploy.sh")]

    def compose_up(self):
        return [r for r in self.runs if r[:2] == ["docker", "compose"] and "up" in r]


@pytest.fixture
def world(tmp_path, monkeypatch):
    return World(tmp_path, monkeypatch)


def _install(*extra):
    return cli_mod.main(["server", "install", *extra])


def _values(path):
    return dict(l.split("=", 1) for l in path.read_text().splitlines()
                if l and not l.startswith("#"))


# ---- the acceptance --------------------------------------------------------------------------


@POSIX
def test_install_clones_the_tag_deploys_pairs_runs_setup_and_serves_the_harness(world, capsys):
    code = _install()
    out, err = capsys.readouterr()

    assert code == 0, err
    assert world.fetched == [server_mod.LATEST_URL, server_mod.COMMIT_URL.format(tag=VERSION)]
    clone = world.clones()
    assert clone == [["git", "clone", "--quiet", "--branch", VERSION, server_mod.REPO_URL,
                      str(world.root / "src")]], "the repo is cloned at the release tag"
    deploy = world.deploys()
    assert deploy == [["bash", str(world.root / "src" / "scripts" / "deploy.sh"), "--local",
                       "--dir", str(world.root / "compose"), VERSION]], \
        "the clone's own deploy.sh --local deploys into the compose directory"
    assert world.env.is_file(), "the env file is beside the compose file deploy.sh syncs"
    assert world.health and all(u == "http://127.0.0.1:8000/health" for u in world.health)
    unit = world.tmp / "home" / ".config" / "systemd" / "user" / server_mod.HELPER_UNIT
    assert unit.is_file(), "the update helper service is installed"
    assert ["systemctl", "--user", "enable", "--now", server_mod.HELPER_UNIT] in world.svc
    assert world.opened == ["http://localhost:8080"], "the sign-up page is opened"
    assert "http://localhost:8080" in err, "the sign-up URL is printed"
    assert world.setup_clients == ["R-paired"], "gban setup runs with the paired credential"
    assert config.settings()["url"] == "http://localhost:8080"
    assert world.installs == ["install"], "the bridge service is installed"
    project, lines = world.reports[-1]
    assert project == "core"
    harness = {l["name"]: l["status"] for l in lines if l["name"].startswith("harness ")}
    assert harness == {"harness bridge": PASS, "harness claude": PASS, "harness grok": PASS}, \
        "each signed-in harness is reported"
    assert "ABCD-1234" in err, "the pairing code is shown"
    assert f"Graphban {VERSION} is running at http://localhost:8080" in out
    assert str(world.root / "compose") in out and str(world.root / "src") in out
    assert "127.0.0.1:8080" in out and "127.0.0.1:8000" in out and "this computer only" in out
    assert "update helper: running" in out
    assert "harness claude" in out and "harness grok" in out


@POSIX
def test_ports_are_published_on_loopback_by_default(world, capsys):
    assert _install() == 0
    text = (world.root / server_mod.OVERRIDE).read_text()
    assert '"127.0.0.1:${WEB_PORT:-8080}:80"' in text
    assert '"127.0.0.1:${API_PORT:-8000}:8000"' in text
    assert "0.0.0.0" not in text
    assert "ports: !override" in text, "replaces the base file's all-interfaces ports"
    assert "ports: !reset []" in text, "the database port is not published"
    env = _values(world.env)
    assert env["COMPOSE_FILE"].split(os.pathsep) == [
        str(world.root / "compose" / "docker-compose.yml"), str(world.root / server_mod.OVERRIDE)], \
        "deploy.sh's own `docker compose up` (on every helper update) carries the bind too"
    assert env["COMPOSE_PROJECT_NAME"] == server_mod.PROJECT
    assert not str(world.root / server_mod.OVERRIDE).startswith(str(world.root / "compose")), \
        "the override lives outside the directory deploy.sh syncs with --delete"


@POSIX
def test_lan_publishes_on_all_interfaces_and_says_so(world, capsys):
    assert _install("--lan") == 0
    text = (world.root / server_mod.OVERRIDE).read_text()
    assert '"0.0.0.0:${WEB_PORT:-8080}:80"' in text and '"0.0.0.0:${API_PORT:-8000}:8000"' in text
    assert "127.0.0.1:" not in text
    out = capsys.readouterr().out
    assert "reachable from your local network" in out and "0.0.0.0:8080" in out


@POSIX
def test_env_file_is_owner_only_has_no_default_secret_sets_the_apply_dir_and_none_is_printed(
        world, capsys):
    assert _install("--web-port", "9080", "--api-port", "9000") == 0
    out, err = capsys.readouterr()
    assert stat.S_IMODE(world.env.stat().st_mode) == 0o600
    values = _values(world.env)
    assert values["GRAPHBAN_APPLY_DIR"] == str(world.root / "apply")
    assert (values["WEB_PORT"], values["API_PORT"]) == ("9080", "9000"), "ports live here"
    for name in server_mod.SECRET_NAMES:
        value = values[name]
        assert len(value) >= 32, name
        assert value not in DEFAULTS, name
        assert value not in out and value not in err, f"{name} was printed"
    assert stat.S_IMODE(world.root.stat().st_mode) == 0o700
    assert stat.S_IMODE((world.root / "apply").stat().st_mode) == 0o700
    assert world.health[-1] == "http://127.0.0.1:9000/health"


@POSIX
def test_a_rerun_leaves_an_edited_env_file_byte_identical_but_adds_what_is_missing(world, capsys):
    assert _install() == 0
    kept = [l for l in world.env.read_text().splitlines(keepends=True)
            if not l.startswith(("POSTGRES_PASSWORD=", "API_PORT=", "WEB_HTTPS_PORT="))]
    edited = "".join(kept) + "# mine\nOPENAI_API_KEY=sk-mine\nJWT_SECRET_NOTE=keep"  # no final newline
    world.env.write_text(edited)

    assert _install() == 0
    after = world.env.read_text()
    assert after.startswith(edited + "\n"), "every existing byte is kept"
    added = after[len(edited) + 1:].splitlines()
    assert [l.split("=", 1)[0] for l in added] == ["POSTGRES_PASSWORD", "API_PORT",
                                                   "WEB_HTTPS_PORT"]
    assert "API_PORT=8000" in added, "a missing port comes back with its default"
    assert "WEB_HTTPS_PORT=8443" in added, "the HTTPS port too (GRPH-2133)"

    assert _install() == 0
    assert world.env.read_text() == after, "a complete file is byte-identical on a re-run"


@POSIX
def test_a_rerun_changes_no_secret_does_not_clone_or_upgrade(world, capsys):
    assert _install() == 0
    before = world.env.read_text()
    assert _install("--web-port", "9999") == 0
    assert world.env.read_text() == before, "no secret changes, and the env file's ports govern"
    assert len(world.clones()) == 1 and len(world.deploys()) == 1, "not re-cloned or upgraded"
    assert len(world.compose_up()) == 1, "the stack is started again (repair)"
    assert world.health[-1].endswith(":8000/health")
    assert world.opened == ["http://localhost:8080"], "a stored session is reused"


@POSIX
def test_reinstall_after_uninstall_reuses_the_kept_env_file_and_volume(world, capsys):
    assert _install() == 0
    before = world.env.read_text()
    world.stack = False  # uninstalled: containers gone, env file and volume kept
    capsys.readouterr()
    assert _install() == 0
    assert server_mod.REUSING in capsys.readouterr().err
    assert world.env.read_text() == before


# ---- refusals --------------------------------------------------------------------------------


@POSIX
def test_a_taken_https_port_stops_before_anything_is_cloned_or_deployed(world, monkeypatch, capsys):
    """GRPH-2133: the override publishes WEB_HTTPS_PORT too, so it is checked like the others."""
    monkeypatch.setattr(server_mod, "_port_free", lambda port, host: port != 8443)
    monkeypatch.setattr(harness_mod, "port_holder", lambda port: "docker-proxy (pid 9)")
    assert _install("--web-port", "8090", "--api-port", "8010") != 0
    err = capsys.readouterr().err
    assert "Port taken: the HTTPS port 8443 is held by docker-proxy (pid 9)" in err
    assert "pass --https-port" in err
    assert world.clones() == [] and world.deploys() == [], "stopped before clone or deploy"


@POSIX
def test_a_port_lsof_cannot_name_is_named_by_docker(world, monkeypatch, capsys):
    """GRPH-2135: a port published by another compose stack is held by a root docker-proxy
    (or iptables), invisible to lsof; Docker names the container and its compose project."""
    monkeypatch.setattr(server_mod, "_port_free", lambda port, host: port != 8080)
    monkeypatch.setattr(harness_mod, "port_holder", lambda port: (
        "another process (could not identify it: lsof found no listener it can name)"))
    world.docker_ps = "agentledger-web-1\tagentledger\n"
    assert _install() != 0
    err = capsys.readouterr().err
    assert ("Port taken: the web port 8080 is held by Docker container agentledger-web-1 "
            "(compose project agentledger)") in err
    assert ["docker", "ps", "--filter", "publish=8080"] == next(
        r for r in world.runs if r[:2] == ["docker", "ps"])[:4]
    assert world.clones() == [] and world.deploys() == []


@POSIX
def test_a_port_neither_lsof_nor_docker_can_name_says_so(world, monkeypatch, capsys):
    monkeypatch.setattr(server_mod, "_port_free", lambda port, host: port != 8080)
    monkeypatch.setattr(harness_mod, "port_holder", lambda port: (
        "another process (could not identify it: lsof found no listener it can name)"))
    assert _install() != 0
    assert "held by another process (could not identify it" in capsys.readouterr().err


@POSIX
def test_a_rerun_checks_the_https_port_from_the_env_file_not_the_default(world, monkeypatch, capsys):
    """The env file governs: a configured WEB_HTTPS_PORT is the one checked, not 8443 or the flag."""
    assert _install() == 0
    lines = [l for l in world.env.read_text().splitlines() if not l.startswith("WEB_HTTPS_PORT=")]
    world.env.write_text("\n".join(lines) + "\nWEB_HTTPS_PORT=9443\n")
    deploys = len(world.deploys())
    monkeypatch.setattr(server_mod, "_port_free", lambda port, host: port != 9443)
    monkeypatch.setattr(harness_mod, "port_holder", lambda port: "nginx (pid 5)")
    capsys.readouterr()

    assert _install() != 0
    err = capsys.readouterr().err
    assert "Port taken: the HTTPS port 9443 is held by nginx (pid 5)" in err
    assert "pass --https-port" in err
    assert len(world.deploys()) == deploys, "stopped before anything is deployed"


@POSIX
def test_https_port_flag_is_written_to_the_env_file_checked_and_shown(world, monkeypatch, capsys):
    monkeypatch.setattr(server_mod, "_port_free", lambda port, host: port != 8443)
    assert _install("--https-port", "9443") == 0
    assert _values(world.env)["WEB_HTTPS_PORT"] == "9443", "the HTTPS port lives in the env file"
    assert '"127.0.0.1:${WEB_HTTPS_PORT:-8443}:8443"' in (world.root / server_mod.OVERRIDE).read_text()
    assert "HTTPS 127.0.0.1:9443" in capsys.readouterr().out
    before = world.env.read_text()
    assert _install("--https-port", "9444") == 0
    assert world.env.read_text() == before, "an existing WEB_HTTPS_PORT is never rewritten"



@POSIX
def test_a_cloned_head_that_is_not_the_tag_commit_installs_nothing(world, capsys):
    world.head = "b" * 40
    assert _install() != 0
    err = capsys.readouterr().err
    assert "is not the commit GitHub publishes" in err
    assert not (world.root / "src").exists(), "the clone is removed"
    assert not world.deploys() and not world.env.exists()


@POSIX
@pytest.mark.parametrize("missing", ["docker", "git"])
def test_docker_or_git_missing_stops_before_any_clone(world, capsys, missing):
    world.missing = {missing}
    assert _install() != 0
    assert missing in capsys.readouterr().err.lower()
    assert world.clones() == [] and world.fetched == []
    assert not world.root.exists()


@POSIX
def test_github_unreachable_stops_before_anything(world, monkeypatch, capsys):
    def down(url):
        raise OSError("no route")
    monkeypatch.setattr(server_mod, "_fetch_json", down)
    assert _install() != 0
    assert "GitHub is not reachable" in capsys.readouterr().err
    assert world.clones() == []


@POSIX
def test_env_file_kept_but_volume_gone_stops_and_explains(world, capsys):
    assert _install() == 0
    world.volume = False
    capsys.readouterr()
    assert _install() == 1
    err = capsys.readouterr().err
    assert "the data is lost" in err and "gban server uninstall" in err
    assert len(world.compose_up()) == 0


@POSIX
@pytest.mark.parametrize("lifetime, browser_delay", [(600, 0), (120, 2)])
def test_pairing_that_never_arrives_leaves_the_server_up_and_says_how_to_resume(
        world, capsys, monkeypatch, lifetime, browser_delay):
    world.approve_after = 10 ** 9
    world.browser = False
    requested = None

    def start(url):
        nonlocal requested
        requested = world.now
        world.now += 1
        return {"device_code": "dev-1", "user_code": "ABCD-1234", "interval": 3,
                "expires_in": lifetime}

    def open_browser(url):
        world.now += browser_delay
        return world._open(url)

    def poll(url, device, *, timeout):
        remaining = requested + lifetime - world.now
        assert 0 < timeout <= remaining
        world.now += 0.1
        return world._pair_poll(url, device, timeout=timeout)

    monkeypatch.setattr(server_mod, "pair_start", start)
    monkeypatch.setattr(server_mod, "_open_browser", open_browser)
    monkeypatch.setattr(server_mod, "pair_poll", poll)
    assert _install() == 1
    err = capsys.readouterr().err
    assert f"waiting up to {lifetime // 60} minutes" in err
    assert "http://localhost:8080" in err and "over SSH that is normal" in err
    assert "server is up, this machine is not set up yet" in err
    assert "re-run `gban server install` to continue" in err
    assert world.deploys() and world.setup_clients == []
    assert world.now - requested == lifetime


@POSIX
def test_unhealthy_stack_is_left_in_place_and_never_reported_as_success(world, monkeypatch, capsys):
    monkeypatch.setattr(server_mod, "_healthy", lambda url: False)
    assert _install() == 1
    err = capsys.readouterr().err
    assert "did not become healthy" in err and "gban server status" in err
    assert (world.root / "src").exists() and world.env.exists(), "left in place"
    assert world.opened == []


@POSIX
def test_a_helper_that_will_not_start_does_not_fail_the_install_or_claim_updates_work(
        world, monkeypatch, capsys):
    monkeypatch.setattr(server_mod, "_svc_run", lambda argv, timeout=20.0: (1, "no user bus"))
    assert _install() == 0
    out = capsys.readouterr().out
    assert "update helper: not running" in out
    assert "Settings → Updates cannot install until it runs" in out
    assert "    gban server install  # run again to retry" in out


@POSIX
def test_no_harness_cli_still_installs_and_says_so(world, monkeypatch, capsys):
    monkeypatch.setattr(shutil, "which", lambda name: None)
    assert _install() == 0
    assert harness_mod.NO_HARNESS in capsys.readouterr().out
    assert world.installs == []


def test_windows_is_refused_up_front(tmp_path, monkeypatch):
    monkeypatch.setattr(server_mod, "_platform", lambda: "win32")
    monkeypatch.setattr(server_mod, "_run", lambda *a, **k: pytest.fail("ran something"))
    with pytest.raises(server_mod.Stop, match="macOS and Linux"):
        server_mod.install(server_mod.Options())


def test_a_secret_is_generated_fresh_for_each_install(tmp_path):
    a, b = tmp_path / "a", tmp_path / "b"
    for home in (a, b):
        (home / "compose").mkdir(parents=True)
        server_mod.ensure_env(home, server_mod.Options())
    assert _values(a / "compose" / ".env")["JWT_SECRET"] != _values(b / "compose" / ".env")["JWT_SECRET"]


def test_urls_outside_github_https_and_loopback_are_refused():
    with pytest.raises(ValueError):
        server_mod._fetch_json("file:///etc/passwd")
    assert server_mod._healthy("file:///etc/passwd") is False


def test_a_server_with_no_project_points_at_gban_adopt(tmp_path, monkeypatch):
    """A fresh server has no project, and `gban adopt` makes one (GRPH-2435): the install's
    setup line says so, instead of sending the person to the web app first."""
    monkeypatch.setenv(config.HOME_ENV, str(tmp_path / "gbanhome"))

    class Empty:
        def call(self, method, path, body=None):
            assert (method, path) == ("GET", "/api/projects")
            return []

    monkeypatch.setattr(setup_mod, "harness_step", lambda url, install=True: [])
    monkeypatch.setattr(machine_mod, "send", lambda url, project, lines: [])
    lines, code, project = server_mod.setup_here(Empty(), "http://gb.invalid")
    assert code == 0 and project == ""
    [line] = [l for l in lines if l["name"] == "project"]
    assert "gban adopt" in line["detail"] and "web app" not in line["detail"]


# ---- the hand-off to `gban adopt` (GRPH-2440) -------------------------------------------------


def _checkout(world, monkeypatch):
    repo = world.tmp / "repo"
    repo.mkdir()
    subprocess.run(["git", "init", "-q", str(repo)], check=True)
    monkeypatch.chdir(repo)
    return repo.resolve()


@POSIX
def test_inside_a_checkout_install_runs_no_setup_and_hands_the_repo_to_adopt(
        world, monkeypatch, capsys):
    repo = _checkout(world, monkeypatch)
    handed = []

    def adopt(args):
        # Entered after the install's server and sign-in steps: both are already stored.
        handed.append({"server": args.server, "apply": args.apply, "undo": args.undo,
                       "cwd": os.getcwd(), "url": config.settings().get("url"),
                       "session": config.session().get("refresh_token")})
        print("ADOPT PLAN")
        return 0

    monkeypatch.setattr(cli_mod, "cmd_adopt", adopt)
    code = _install()
    out, err = capsys.readouterr()

    assert code == 0, err
    assert world.setup_clients == [], "no `gban setup` runs on the checkout"
    assert handed == [{"server": "http://localhost:8080", "apply": False, "undo": False,
                       "cwd": str(repo), "url": "http://localhost:8080",
                       "session": "R-paired"}], "the adopt plan runs once, after pairing"
    assert world.installs == ["install"], "the harness step still runs"
    assert world.reports, "the machine report is still sent"
    assert "gban setup" not in out.replace("no `gban setup` ran", "")
    assert out.index("is running at") < out.index("ADOPT PLAN"), \
        "the hand-off follows the install's own summary"


@POSIX
def test_an_install_that_did_not_succeed_never_reaches_adopt(world, monkeypatch, capsys):
    _checkout(world, monkeypatch)
    world.approve_after = 10 ** 6
    monkeypatch.setattr(cli_mod, "cmd_adopt", lambda args: pytest.fail("adopt was entered"))
    code = _install()
    _out, err = capsys.readouterr()
    assert code == 1 and server_mod.NOT_SET_UP in err


@POSIX
def test_an_already_adopted_checkout_is_not_planned_again(world, monkeypatch, capsys):
    _checkout(world, monkeypatch)
    monkeypatch.setattr(cli_mod.adopt_mod, "current", lambda repo: repo / "manifest.json")
    monkeypatch.setattr(cli_mod, "cmd_adopt", lambda args: pytest.fail("adopt was entered"))
    code = _install()
    out, err = capsys.readouterr()
    assert code == 0, err
    assert "already adopted" in out and world.setup_clients == []


@POSIX
def test_json_install_in_a_checkout_carries_the_adopt_plan_in_one_document(
        world, monkeypatch, capsys):
    import json
    _checkout(world, monkeypatch)

    def adopt(args):
        assert args.as_json
        print(json.dumps({"ok": True, "applied": False, "plan": {"steps": []}}))
        return 0

    monkeypatch.setattr(cli_mod, "cmd_adopt", adopt)
    code = cli_mod.main(["--json", "server", "install"])
    out, err = capsys.readouterr()
    assert code == 0, err
    doc = json.loads(out)
    assert doc["adopt"] == {"ok": True, "applied": False, "plan": {"steps": []}}


@POSIX
def test_outside_a_checkout_the_next_step_names_gban_adopt(world, monkeypatch, capsys):
    monkeypatch.setattr(cli_mod, "cmd_adopt", lambda args: pytest.fail("adopt was entered"))
    code = _install()
    out, err = capsys.readouterr()
    assert code == 0, err
    assert world.setup_clients == ["R-paired"], "one project, outside a checkout: setup as before"
    assert "  gban adopt  # step 1 of 2; run in your repository, plan it" in out


def test_several_projects_outside_a_checkout_point_at_gban_adopt_not_setup(tmp_path, monkeypatch):
    monkeypatch.setenv(config.HOME_ENV, str(tmp_path / "gbanhome"))

    class Two:
        def call(self, method, path, body=None):
            return [{"id": "a"}, {"id": "b"}]

    monkeypatch.setattr(setup_mod, "harness_step", lambda url, install=True: [])
    monkeypatch.setattr(machine_mod, "send", lambda url, project, lines: [])
    lines, code, project = server_mod.setup_here(Two(), "http://gb.invalid")
    [line] = [l for l in lines if l["name"] == "project"]
    assert "cd <your repo> && gban adopt" in line["detail"] and "gban setup" not in line["detail"]


@POSIX
def test_outside_a_checkout_install_names_adopt_all_for_the_folder(world, monkeypatch, capsys):
    folder = world.tmp / "workspace"
    for name in ("one", "two"):
        (folder / name).mkdir(parents=True)
        subprocess.run(["git", "init", "-q", str(folder / name)], check=True)
    monkeypatch.chdir(folder)
    monkeypatch.setattr(cli_mod, "cmd_adopt", lambda args: pytest.fail("adopt was entered"))
    code = _install()
    out, err = capsys.readouterr()
    assert code == 0, err
    assert f"all 2 git checkouts in {folder}" in out
    assert "  gban adopt --all  # step 2 of 2; or plan all 2" in out


@POSIX
def test_inside_a_checkout_with_an_unadopted_sibling_the_summary_names_adopt_all(
        world, monkeypatch, capsys):
    _checkout(world, monkeypatch)
    sibling = world.tmp / "sibling"
    sibling.mkdir()
    subprocess.run(["git", "init", "-q", str(sibling)], check=True)
    monkeypatch.setattr(cli_mod, "cmd_adopt", lambda args: 0)
    code = _install()
    out, err = capsys.readouterr()
    assert code == 0, err
    assert "gban adopt --all" in out and "1 more git checkout beside this one" in out


@pytest.mark.skipif(shutil.which("docker") is None, reason="docker compose not available")
@pytest.mark.parametrize("lan,host", [(False, "127.0.0.1"), (True, "0.0.0.0")])
def test_override_still_renders_its_own_ports(tmp_path, lan, host):
    """GRPH-3499: the base file's BIND_ADDRESS publishing does not change the ports the install's override sets."""
    import json
    from pathlib import Path
    root = Path(__file__).resolve().parents[2]
    (tmp_path / "o.yml").write_text(server_mod.override_text(lan), encoding="utf-8")
    env = {k: v for k, v in os.environ.items() if k not in ("BIND_ADDRESS", "API_PORT", "WEB_PORT")}
    env.update(SECRET_ENCRYPTION_KEY="k", JWT_SECRET="x" * 40)
    out = subprocess.run(["docker", "compose", "-f", str(root / "docker-compose.yml"), "-f", str(tmp_path / "o.yml"),
                          "config", "--format", "json"], env=env, capture_output=True, text=True, check=True, cwd=root)
    services = json.loads(out.stdout)["services"]
    assert not services["db"].get("ports")
    got = {(p["target"], p["host_ip"]) for n in ("api", "web") for p in services[n]["ports"]}
    assert got == {(8000, host), (80, host), (8443, host)}
