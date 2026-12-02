"""`gban server install` (GRPH-2124): Docker, the release download, the browser pairing and the
harness probes are faked; everything between them is the real code.

Nothing here starts a container, opens a browser, reaches GitHub or installs a service.
"""
from __future__ import annotations

import hashlib
import io
import os
import shutil
import stat
import subprocess
import tarfile

import pytest

from gban import cli as cli_mod, config, harness as harness_mod, machine as machine_mod, server as server_mod, setup as setup_mod
from gban.doctor import PASS, _line

VERSION = "2026.12.8"
DEFAULTS = ("dev-secret-change-me-in-production-0123456789abcdef",
            "change-me-to-a-long-random-string-at-least-32-bytes", "agentledger")


def _tarball(path, *, compose=True):
    top = f"graphban-{VERSION}"
    with tarfile.open(path, "w:gz") as tf:
        files = {f"{top}/backend/app/version.py": f'__version__ = "{VERSION}"\n'}
        if compose:
            files[f"{top}/docker-compose.yml"] = "name: agentledger\nservices: {}\n"
        for name, text in files.items():
            data = text.encode()
            info = tarfile.TarInfo(name)
            info.size = len(data)
            tf.addfile(info, io.BytesIO(data))
    return hashlib.sha256(path.read_bytes()).hexdigest()


class World:
    """Every fake, and a record of what the install asked of each."""

    def __init__(self, tmp_path, monkeypatch):
        self.tmp = tmp_path
        self.runs: list[list[str]] = []
        self.downloads: list[str] = []
        self.opened: list[str] = []
        self.health: list[str] = []
        self.setup_clients: list[str] = []
        self.reports: list[tuple[str, list]] = []
        self.installs: list[str] = []
        self.docker = True
        self.polls = 0
        self.approve_after = 2
        self.asset = tmp_path / "asset.tar.gz"
        self.digest = _tarball(self.asset)
        self.now = 0.0
        m = monkeypatch
        m.setenv(config.HOME_ENV, str(tmp_path / "gbanhome"))
        m.setenv(server_mod.ROOT_ENV, str(tmp_path / "server"))
        m.chdir(tmp_path)
        m.setattr(server_mod, "_which", lambda name: "/usr/bin/docker" if self.docker else None)
        m.setattr(shutil, "which", lambda name: f"/usr/bin/{name}"
                  if name in ("claude", "grok") else None)
        m.setattr(server_mod, "_run", self._run)
        m.setattr(server_mod, "_fetch_json", self._fetch_json)
        m.setattr(server_mod, "_download", self._download)
        m.setattr(server_mod, "_healthy", self._healthy)
        m.setattr(server_mod, "_open_browser", lambda url: self.opened.append(url) or True)
        m.setattr(server_mod, "_port_free", lambda port, host: True)
        m.setattr(server_mod, "_sleep", self._sleep)
        m.setattr(server_mod, "_clock", lambda: self.now)
        m.setattr(server_mod, "pair_start", lambda url: {
            "device_code": "dev-1", "user_code": "ABCD-1234", "interval": 1, "expires_in": 900})
        m.setattr(server_mod, "pair_poll", self._pair_poll)
        m.setattr(server_mod, "authenticated", self._authenticated)
        m.setattr(setup_mod, "run", self._setup_run)
        m.setattr(harness_mod, "install", self._install)
        m.setattr(harness_mod, "wait_healthy", lambda port, token: harness_mod.RUNNING)
        m.setattr(machine_mod, "probe", lambda name: {"state": "available"})
        m.setattr(machine_mod, "send", lambda url, project, lines: self.reports.append(
            (project, list(lines))) or [])

    def _sleep(self, s):
        self.now += s

    def _run(self, argv, **kw):
        self.runs.append(list(argv))
        ok = self.docker
        return subprocess.CompletedProcess(argv, 0 if ok else 1, "", "" if ok else "no daemon")

    def _fetch_json(self, url):
        return {"tag_name": VERSION, "assets": [{
            "name": f"graphban-{VERSION}.tar.gz", "browser_download_url": "https://dl/asset",
            "digest": f"sha256:{self.digest}"}]}

    def _download(self, url, dest):
        self.downloads.append(url)
        shutil.copyfile(self.asset, dest)

    def _healthy(self, url):
        self.health.append(url)
        return len(self.health) >= 2

    def _pair_poll(self, url, device):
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
        assert world.opened, "the session is used only after the sign-up page was opened"
        return Client()

    def _setup_run(self, client, url, project, repo, **kw):
        self.setup_clients.append(client.refresh)
        return [_line("config", PASS, "written", "x")], 0, {}

    def _install(self):
        self.installs.append("install")
        harness_mod.mint_token(harness_mod.DEFAULT_PORT)
        return harness_mod.unit_path("launchd"), []

    @property
    def root(self):
        return self.tmp / "server"

    def compose_up(self):
        return [r for r in self.runs if r[:2] == ["docker", "compose"] and "up" in r]


@pytest.fixture
def world(tmp_path, monkeypatch):
    return World(tmp_path, monkeypatch)


def _install(*extra):
    return cli_mod.main(["server", "install", *extra])


# ---- the acceptance --------------------------------------------------------------------------


def test_install_starts_the_stack_pairs_runs_setup_and_serves_the_harness(world, capsys):
    code = _install()
    out, err = capsys.readouterr()

    assert code == 0, err
    up = world.compose_up()
    assert len(up) == 1, "the stack is started once"
    assert up[0][up[0].index("--env-file") + 1] == str(world.root / ".env"), \
        "Compose is given the generated env file; nobody sources it"
    assert world.health and all(u.endswith(":8000/health") for u in world.health), "/health awaited"
    assert world.opened == ["http://localhost:8080"], "the sign-up page is opened"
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
    assert str(world.root) in out and "this computer only" in out
    assert "harness claude" in out and "harness grok" in out


def test_ports_are_published_on_loopback_by_default(world, capsys):
    assert _install() == 0
    text = (world.root / server_mod.OVERRIDE).read_text()
    assert '"127.0.0.1:8080:80"' in text and '"127.0.0.1:8000:8000"' in text
    assert "0.0.0.0" not in text
    assert "ports: !override" in text, "replaces the base file's all-interfaces ports"
    assert "ports: !reset []" in text, "the database port is not published"
    up = world.compose_up()[0]
    assert str(world.root / server_mod.OVERRIDE) in up


def test_lan_publishes_on_all_interfaces_and_says_so(world, capsys):
    assert _install("--lan") == 0
    text = (world.root / server_mod.OVERRIDE).read_text()
    assert '"0.0.0.0:8080:80"' in text and '"0.0.0.0:8000:8000"' in text
    assert "127.0.0.1:" not in text
    assert "reachable from your local network" in capsys.readouterr().out


def test_env_file_is_owner_only_has_no_default_secret_and_none_is_printed(world, capsys):
    assert _install() == 0
    out, err = capsys.readouterr()
    env = world.root / ".env"
    assert stat.S_IMODE(env.stat().st_mode) == 0o600
    values = dict(l.split("=", 1) for l in env.read_text().splitlines()
                  if l and not l.startswith("#"))
    assert set(values) == set(server_mod.SECRET_NAMES)
    for name, value in values.items():
        assert len(value) >= 32, name
        assert value not in DEFAULTS, name
        assert value not in out and value not in err, f"{name} was printed"
    assert stat.S_IMODE(world.root.stat().st_mode) == 0o700


def test_a_rerun_leaves_an_edited_env_file_byte_identical_but_adds_a_missing_secret(world, capsys):
    assert _install() == 0
    env = world.root / ".env"
    kept = [l for l in env.read_text().splitlines(keepends=True)
            if not l.startswith("POSTGRES_PASSWORD=")]
    edited = "".join(kept) + "# mine\nOPENAI_API_KEY=sk-mine\nJWT_SECRET_NOTE=keep"  # no final newline
    env.write_text(edited)

    assert _install() == 0
    after = env.read_text()
    assert after.startswith(edited + "\n"), "every existing byte is kept"
    added = after[len(edited) + 1:].splitlines()
    assert [l.split("=", 1)[0] for l in added] == ["POSTGRES_PASSWORD"]

    assert _install() == 0
    assert env.read_text() == after, "a complete file is byte-identical on a re-run"


def test_a_rerun_does_not_download_or_upgrade(world, capsys):
    assert _install() == 0
    assert _install() == 0
    assert world.downloads == ["https://dl/asset"], "the existing install is not re-downloaded"
    assert len(world.compose_up()) == 2, "the stack is started again (repair)"
    assert world.opened == ["http://localhost:8080"], "a stored session is reused"


# ---- refusals --------------------------------------------------------------------------------


def test_checksum_mismatch_installs_nothing(world, capsys):
    world.digest = "0" * 64
    assert _install() != 0
    assert "checksum mismatch" in capsys.readouterr().err
    assert not world.compose_up()
    root = world.root
    assert not (root / "current").exists() and not (root / ".env").exists()
    assert not [p for p in root.iterdir() if p.name.endswith(".part")]


def test_docker_missing_stops_before_any_download(world, capsys):
    world.docker = False
    assert _install() != 0
    assert "Docker" in capsys.readouterr().err
    assert world.downloads == []
    assert not world.root.exists()


def test_a_release_without_a_compose_file_installs_nothing(world, capsys):
    world.digest = _tarball(world.asset, compose=False)
    assert _install() != 0
    assert "docker-compose.yml" in capsys.readouterr().err
    assert not (world.root / "current").exists() and not world.compose_up()


def test_pairing_that_never_arrives_leaves_the_server_up_and_says_how_to_resume(world, capsys):
    world.approve_after = 10 ** 9
    assert _install() == 1
    err = capsys.readouterr().err
    assert "server is up, this machine is not set up yet" in err
    assert "re-run `gban server install` to continue" in err
    assert world.compose_up() and world.setup_clients == []
    assert world.now >= server_mod.PAIR_TIMEOUT


def test_unhealthy_stack_is_left_in_place_and_never_reported_as_success(world, monkeypatch, capsys):
    monkeypatch.setattr(server_mod, "_healthy", lambda url: False)
    assert _install() == 1
    err = capsys.readouterr().err
    assert "did not become healthy" in err and "gban server status" in err
    assert (world.root / "current").exists(), "left in place"
    assert world.opened == []


def test_a_secret_is_generated_fresh_for_each_install(tmp_path):
    a, b = tmp_path / "a.env", tmp_path / "b.env"
    server_mod.ensure_env(a)
    server_mod.ensure_env(b)
    assert a.read_text() != b.read_text()
    assert os.stat(a).st_mode & 0o077 == 0
