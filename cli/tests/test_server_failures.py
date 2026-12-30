"""`gban server install` failure modes (GRPH-2128, GRPH-P110 "Failure modes").

Every external — Docker, git, GitHub, `deploy.sh`, the service manager, the pairing, the harness
probes — is `test_server_install.World`'s fake; everything between them is the real code.
Each test names the failure it drives and pins what must, and must not, have happened.
"""
from __future__ import annotations

import subprocess
import sys

import pytest
from gban import cli as cli_mod
from gban import harness as harness_mod
from gban import machine as machine_mod
from gban import server as server_mod
from gban.client import Unreachable
from gban.doctor import UNKNOWN, _line
from test_server_install import World

pytestmark = pytest.mark.skipif(sys.platform == "win32", reason="gban server is macOS/Linux")


@pytest.fixture
def world(tmp_path, monkeypatch):
    return World(tmp_path, monkeypatch)


def _install(*extra):
    return cli_mod.main(["server", "install", *extra])


def _destructive(world):
    """Anything that could drop or recreate data: `down`, `-v`, a volume rm or create."""
    return [r for r in world.runs
            if (r[:2] == ["docker", "compose"] and ("down" in r or "-v" in r))
            or r[:3] in (["docker", "volume", "rm"], ["docker", "volume", "create"])]


def _secrets(world):
    env = server_mod.read_env(world.env)
    return {n: env[n] for n in server_mod.SECRET_NAMES}


# ---- prerequisites: nothing is cloned ----------------------------------------------------------


@pytest.mark.parametrize("missing", ["docker", "git"])
def test_docker_or_git_missing_exits_non_zero_before_any_clone(world, capsys, missing):
    world.missing = {missing}
    assert _install() != 0
    assert missing in capsys.readouterr().err.lower()
    assert world.clones() == [] and world.fetched == [] and world.deploys() == []
    assert not world.root.exists()


def test_docker_stopped_exits_non_zero_before_any_clone(world, capsys):
    world.docker_running = False
    assert _install() != 0
    assert "not running" in capsys.readouterr().err
    assert world.clones() == [] and world.fetched == []
    assert not world.root.exists()


def test_compose_missing_exits_non_zero_before_any_clone(world, monkeypatch, capsys):
    run = world._run

    def no_compose(argv, **kw):
        if argv[:3] == ["docker", "compose", "version"]:
            world.runs.append(list(argv))
            return subprocess.CompletedProcess(argv, 1, "", "unknown command")
        return run(argv, **kw)
    monkeypatch.setattr(server_mod, "_run", no_compose)
    assert _install() != 0
    assert "Docker Compose is missing" in capsys.readouterr().err
    assert world.clones() == []


# ---- port taken --------------------------------------------------------------------------------


def test_a_taken_port_names_the_port_and_its_holder_and_offers_the_flag(world, monkeypatch, capsys):
    monkeypatch.setattr(server_mod, "_port_free", lambda port, host: port != 8080)
    monkeypatch.setattr(harness_mod, "port_holder", lambda port: "nginx (pid 42)")
    assert _install() != 0
    err = capsys.readouterr().err
    assert "8080" in err and "nginx (pid 42)" in err and "--web-port" in err
    assert world.clones() == [], "a taken port stops before anything is cloned"


def test_web_and_api_port_flags_move_the_install_off_a_taken_port(world, monkeypatch, capsys):
    monkeypatch.setattr(server_mod, "_port_free", lambda port, host: port not in (8080, 8000))
    assert _install("--web-port", "9080", "--api-port", "9000") == 0
    assert server_mod.env_ports(world.env) == (9080, 9000)
    assert "127.0.0.1:9080" in capsys.readouterr().out
    assert world.health and all(":9000/health" in u for u in world.health)


# ---- the clone ---------------------------------------------------------------------------------


def test_a_cloned_head_that_differs_from_the_tag_commit_installs_nothing_and_removes_the_clone(
        world, capsys):
    world.head = "b" * 40
    assert _install() != 0
    err = capsys.readouterr().err
    assert "is not the commit GitHub publishes" in err and "nothing was installed" in err
    assert not (world.root / "src").exists(), "the clone is removed"
    assert world.deploys() == [] and world.compose_up() == []
    assert not world.env.exists() and not (world.root / "compose").exists()
    assert world.svc == [], "no helper or bridge service was installed"
    assert world.opened == [] and world.installs == []


def test_a_clone_that_fails_removes_what_it_left_and_installs_nothing(world, monkeypatch, capsys):
    run = world._run

    def broken_clone(argv, **kw):
        if argv[:2] == ["git", "clone"]:
            world.runs.append(list(argv))
            (world.root / "src" / "partial").mkdir(parents=True)  # what a failed clone leaves
            return subprocess.CompletedProcess(argv, 128, "", "fatal: early EOF")
        return run(argv, **kw)
    monkeypatch.setattr(server_mod, "_run", broken_clone)
    assert _install() != 0
    err = capsys.readouterr().err
    assert "clone" in err and "early EOF" in err and "Nothing was installed" in err
    assert not (world.root / "src").exists()
    assert world.deploys() == [] and not world.env.exists() and world.svc == []


# ---- a failed step names its real error (GRPH-2134) --------------------------------------------

_REAL_RUN = server_mod._run  # captured at import, before a World replaces it
_DOCKER_ERR = "Error response from daemon: Bind for 0.0.0.0:8080 failed: port is already allocated"


def test_a_failed_deploy_names_its_stdout_error_not_its_stderr_progress(world, monkeypatch, capsys):
    """git's progress line on stderr, Docker's error on stdout (deploy.sh's `2>&1`): the Stop
    message shows the error. `stderr or stdout` showed only the progress line."""
    run = world._run

    def failing_deploy(argv, **kw):
        if argv[0] == "bash" and argv[1].endswith("deploy.sh"):
            world.runs.append(list(argv))
            return subprocess.CompletedProcess(
                argv, 1, f"Building api\n{_DOCKER_ERR}\n", "Preparing worktree (detached HEAD b35e3152)\n")
        return run(argv, **kw)
    monkeypatch.setattr(server_mod, "_run", failing_deploy)
    assert _install() != 0
    err = capsys.readouterr().err
    assert "`deploy.sh --local` failed" in err and _DOCKER_ERR in err


_STEPS = {
    "clone": lambda home: server_mod.clone_verified(home / "clone", "v0", "abc"),
    "deploy": lambda home: server_mod.deploy(home, "v0"),
    "compose up": lambda home: server_mod.start_stack(home),
    "compose stop": lambda home: server_mod.stop(),
    "compose down": lambda home: server_mod.uninstall(),
}


@pytest.mark.parametrize("step", sorted(_STEPS))
def test_every_step_reports_its_merged_output_in_written_order(world, monkeypatch, step):
    """Every step `_tail` reports on runs for real here: a script writes a progress line to stderr,
    then the real error to stdout, and exits 1. The Stop message carries both, in that order."""
    assert _install() == 0
    real = _REAL_RUN
    script = f"echo 'Preparing worktree (detached HEAD b35e3152)' >&2; echo '{_DOCKER_ERR}'; exit 1"
    monkeypatch.setattr(server_mod, "_run", lambda argv, **kw: real(
        ["bash", "-c", script], **{k: v for k, v in kw.items() if k != "cwd"}))
    with pytest.raises(server_mod.Stop) as stop:
        _STEPS[step](server_mod.root())
    msg = str(stop.value)
    assert _DOCKER_ERR in msg, msg
    assert msg.index("Preparing worktree") < msg.index(_DOCKER_ERR), msg


# ---- the stack never became healthy ------------------------------------------------------------


def test_a_rerun_whose_stack_stays_unhealthy_exits_non_zero_and_names_status_and_logs(
        world, monkeypatch, capsys):
    assert _install() == 0
    world.stack = False
    monkeypatch.setattr(server_mod, "_healthy", lambda url: False)
    capsys.readouterr()
    assert _install() == 1
    captured = capsys.readouterr()
    assert "did not become healthy" in captured.err
    assert "gban server status" in captured.err and " logs" in captured.err
    assert "is running at" not in captured.out, "never reported as success"
    assert world.env.exists() and (world.root / "src").exists(), "left in place"


# ---- sign-up and pairing -----------------------------------------------------------------------


def test_a_rerun_after_a_pairing_timeout_resumes_at_sign_up(world, capsys):
    world.approve_after = 10 ** 9
    assert _install() == 1
    assert "server is up, this machine is not set up yet" in capsys.readouterr().err
    clones, deploys = len(world.clones()), len(world.deploys())
    before = _secrets(world)
    world.polls, world.approve_after = 0, 1
    assert _install() == 0
    assert len(world.clones()) == clones and len(world.deploys()) == deploys, "no second clone"
    assert world.setup_clients == ["R-paired"], "the re-run paired and ran setup"
    assert _secrets(world) == before


def test_pairing_that_cannot_start_leaves_the_server_up_and_says_how_to_resume(
        world, monkeypatch, capsys):
    def down(url):
        raise Unreachable("connection refused")
    monkeypatch.setattr(server_mod, "pair_start", down)
    assert _install() == 1
    err = capsys.readouterr().err
    assert "server is up, this machine is not set up yet" in err
    assert "re-run `gban server install` to continue" in err
    assert world.deploys() and world.setup_clients == []
    assert _destructive(world) == []


def test_a_poll_that_blips_keeps_waiting_until_the_approval(world, monkeypatch):
    poll = world._pair_poll
    blips = iter([True, True])

    def flaky(url, device, *, timeout):
        if next(blips, False):
            raise Unreachable("reset by peer")
        return poll(url, device, timeout=timeout)
    monkeypatch.setattr(server_mod, "pair_poll", flaky)
    assert _install() == 0
    assert world.setup_clients == ["R-paired"]


# ---- the harness step --------------------------------------------------------------------------


def test_a_bridge_that_will_not_bind_does_not_fail_the_install_but_is_named_with_its_retry(
        world, monkeypatch, capsys):
    monkeypatch.setattr(harness_mod, "wait_healthy", lambda port, token: harness_mod.TAKEN)
    monkeypatch.setattr(harness_mod, "port_holder", lambda port: "squid (pid 7)")
    assert _install() == 0, "a failed harness step never fails the install"
    out = capsys.readouterr().out
    assert "is running at" in out, "the server install still counts as done"
    assert "harness bridge: FAIL" in out and "squid (pid 7)" in out
    assert "    gban server install  # run again to retry" in out
    assert "local harness is NOT available to the server until harness bridge is fixed" in out
    assert "harness claude: PASS" not in out, "the harness must not look available"


def test_a_refused_report_is_named_with_its_retry(world, monkeypatch, capsys):
    monkeypatch.setattr(machine_mod, "send", lambda url, project, lines: [
        _line("report", UNKNOWN, "report", f"could not report to {url}: forbidden")])
    assert _install() == 0
    out = capsys.readouterr().out
    assert "report: UNKNOWN — could not report" in out
    assert "local harness is NOT available to the server until report is fixed" in out


def test_a_harness_that_is_not_signed_in_is_not_a_failed_step(world, monkeypatch, capsys):
    monkeypatch.setattr(machine_mod, "probe", lambda name: {"state": "not_signed_in"})
    assert _install() == 0
    out = capsys.readouterr().out
    assert "installed but not signed in" in out
    assert "NOT available to the server" not in out


# ---- an existing install -----------------------------------------------------------------------


def test_a_second_run_changes_no_secret_and_keeps_data(world, capsys):
    assert _install() == 0
    before_env = world.env.read_bytes()
    before = _secrets(world)
    world.runs.clear()
    assert _install() == 0
    assert world.env.read_bytes() == before_env, "the env file is not rewritten"
    assert _secrets(world) == before
    assert _destructive(world) == [], "nothing that drops or recreates data ran"
    assert world.clones() == [] and world.deploys() == [], "no re-clone and no upgrade"
    assert any(r[:3] == ["docker", "volume", "inspect"] for r in world.runs), "data was checked"
    assert "not upgrading" in capsys.readouterr().err


def test_stopped_containers_on_a_rerun_are_started(world):
    assert _install() == 0
    world.stack = False
    world.runs.clear()
    assert _install() == 0
    assert world.compose_up(), "stopped containers are started (repair)"
    assert world.deploys() == []


def test_env_file_present_but_the_database_volume_gone_creates_no_database(world, capsys):
    assert _install() == 0
    env = world.env.read_bytes()
    world.volume = False
    world.stack = False
    world.runs.clear()
    world.svc.clear()
    capsys.readouterr()
    assert _install() == 1
    err = capsys.readouterr().err
    assert "the data is lost" in err and "will not create an empty database" in err
    assert "`gban server uninstall`, then `gban server install`" in err
    assert world.compose_up() == [] and world.deploys() == [] and world.clones() == []
    assert _destructive(world) == []
    assert world.svc == [], "it stops before any step resumes"
    assert world.env.read_bytes() == env
