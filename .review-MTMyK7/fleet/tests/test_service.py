"""GRPH-844 / GRPH-852: a drain that outlives the terminal that started it.

Most of this file is about what the unit MUST NOT contain and what `status` must not say.
The install itself is one `launchctl`, `systemctl`, or `schtasks` call and is walked on a
real box; what tests can hold onto is the set of facts that were each paid for once by a
service that installed cleanly and did nothing — a unit carrying a key, a `User=` that kills
every start, an empty PATH that resolves no vendor, and a boolean that reports "not running"
for a host nobody could ask.

All three renderings are exercised on every platform by passing `kind=` explicitly. Without
that the macOS run would check the plist and CI would check the unit, and neither would ever
check Task Scheduler — the same hole `test_hostos` names. Tests never write into the real
Task Scheduler: `conftest` redirects the task dir and the runner path the way it redirects
`CONFIG_DIR`.
"""

from __future__ import annotations

import os
import plistlib
import re
import sys
import time
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from gbfleet import service  # noqa: E402
from gbfleet.cli import main  # noqa: E402
from gbfleet.service import Refused  # noqa: E402

KEY = "gbk_live_secret_value"


#: Named in every plan below rather than discovered. CI has no `gbfleet` on PATH and runs
#: pytest from a venv, so a suite that let `make_plan` resolve one passed on the machine it
#: was written on and refused seventeen tests on the runner. `_this_gbfleet` has tests of its
#: own; nothing else here should care what is installed.
BINARY = "/opt/fake/bin/gbfleet"


def _args(repo: Path) -> list[str]:
    return ["--repo", str(repo), "--server", "http://gb.invalid", "--project", "p",
            "--adapter", "claude"]


def _plan(repo: Path, **kw):
    kw.setdefault("binary", BINARY)
    return service.make_plan(_args(repo), **kw)


# --- what must never reach a unit file ---------------------------------------------


@pytest.mark.parametrize("kind", ["systemd", "launchd", "schtasks"])
def test_no_rendering_carries_the_api_key(git_repo: Path, kind, monkeypatch):
    monkeypatch.setenv(service.API_KEY_ENV, KEY)
    plan = _plan(git_repo, kind=kind)
    rendered = service.render(plan)
    # UTF-16 task XML would encode the key differently; decode before searching so a leak
    # in either encoding still fails the test.
    text = rendered.decode("utf-16" if rendered[:2] in (b"\xff\xfe", b"\xfe\xff")
                           else "utf-8", "replace")
    assert KEY not in text
    assert service.secrets_in(rendered) == []


@pytest.mark.parametrize("kind", ["systemd", "launchd", "schtasks"])
def test_the_guard_would_catch_a_key_that_did_reach_one(kind):
    """The guard itself, since the renderings are supposed to make it unreachable.

    A check that can only ever pass is not a check. `EnvironmentFile` is exempt because it
    names the path that keeps the key OUT, and a marker firing on it would fire on the fix.
    """
    assert service.secrets_in(b"Environment=GBFLEET_API_KEY=abc\n")
    leaky = plistlib.dumps({"EnvironmentVariables": {"ANTHROPIC_API_KEY": "sk-x"}})
    assert service.secrets_in(leaky) == ["EnvironmentVariables.ANTHROPIC_API_KEY"], (
        "the walk has to descend: EnvironmentVariables is where somebody would put one"
    )
    assert service.secrets_in(b"# a comment mentioning api_key\n") == []
    assert service.secrets_in(b"EnvironmentFile=/home/me/.config/gbfleet/gbfleet.env\n") == []
    # The regression this shape exists for: `SECRET_MARKERS` contains "private", and every
    # macOS temp path is under /private. A substring grep refused every install on this OS.
    assert service.secrets_in(b"WorkingDirectory=/private/var/folders/x/repo\n") == []
    assert service.secrets_in(
        plistlib.dumps({"WorkingDirectory": "/private/var/folders/x/repo"})) == []
    leaky_task = (
        '<?xml version="1.0"?><Task xmlns="http://schemas.microsoft.com/windows/2004/02/mit/task">'
        "<Actions><API_KEY>gbk_x</API_KEY></Actions></Task>"
    ).encode()
    assert service.secrets_in(leaky_task) == ["Task.Actions.API_KEY"], (
        f"got {service.secrets_in(leaky_task)!r}; element NAMES are where a key goes in XML"
    )


def test_install_refuses_a_unit_that_would_leak(git_repo: Path, monkeypatch):
    """Sabotage the CALL: a rendering that leaks must be refused, not merely detected."""
    plan = _plan(git_repo, kind="systemd")
    monkeypatch.setattr(service, "render", lambda _p: b"Environment=GBFLEET_API_KEY=abc\n")
    with pytest.raises(Refused, match="credential"):
        service.install(plan, KEY)
    assert not plan.unit_path.exists(), "nothing may be written after a refusal"


def test_install_refuses_a_unit_carrying_the_key_under_an_innocent_name(git_repo: Path,
                                                                       monkeypatch):
    """The guard `secrets_in` cannot be: the key smuggled through an argument.

    No marker list covers `ExecStart=… --header X-API=<key>`, and the key is in the file all
    the same. So `install` also looks for the literal value it is about to write — the one
    check here that cannot be fooled by naming.
    """
    plan = _plan(git_repo, kind="systemd")
    smuggled = f"ExecStart=/bin/gbfleet until --header auth={KEY}\n".encode()
    assert service.secrets_in(smuggled) == [], (
        "if a marker catches this, the test is checking the wrong guard"
    )
    monkeypatch.setattr(service, "render", lambda _p: smuggled)
    with pytest.raises(Refused, match="contains the API key"):
        service.install(plan, KEY)
    assert not plan.unit_path.exists()


# --- the two facts that kill a service at startup ----------------------------------


def test_the_systemd_unit_names_no_user(git_repo: Path):
    """`User=` in a --user unit is `216/GROUP` on every start. Paid for on a real install."""
    text = service.render(_plan(git_repo, kind="systemd")).decode()
    assert "\nUser=" not in text


def test_the_launchd_job_names_no_username(git_repo: Path):
    """`UserName` is a LaunchDaemon key; on an agent it asks for a privilege launchd refuses."""
    job = plistlib.loads(service.render(_plan(git_repo, kind="launchd")))
    assert "UserName" not in job
    # Both, or the service looks installed and is not running.
    assert job["RunAtLoad"] is True and job["KeepAlive"] is True


# --- the PATH, which is what a fleet service is actually for ------------------------


@pytest.mark.parametrize("kind", ["systemd", "launchd", "schtasks"])
def test_the_installing_shell_path_is_carried_into_the_unit(git_repo: Path, kind):
    """No vendor CLI is on a supervisor's default PATH, and the vendors are the point."""
    plan = _plan(git_repo, kind=kind, path_env="/opt/vendors:/usr/bin")
    rendered = service.render(plan)
    text = rendered.decode("utf-16" if rendered[:2] in (b"\xff\xfe", b"\xfe\xff")
                           else "utf-8", "replace")
    assert "/opt/vendors" in text


@pytest.mark.parametrize("kind", ["systemd", "launchd", "schtasks"])
def test_the_path_is_read_back_from_what_was_written(tmp_path: Path, git_repo: Path, kind,
                                                     monkeypatch):
    """`status` prints the unit's PATH, so it has to parse the file rather than guess."""
    monkeypatch.setattr(service, "unit_path_for",
                        lambda name, k: tmp_path / f"{name}.{k}")
    plan = _plan(git_repo, kind=kind, path_env="/opt/vendors:/usr/bin")
    plan.unit_path.write_bytes(service.render(plan))
    assert service._path_in(plan.unit_path, kind) == "/opt/vendors:/usr/bin"


# --- refusals, each one a service that would have run and done nothing --------------


def test_an_empty_install_is_refused(git_repo: Path):
    with pytest.raises(Refused, match="nothing to run"):
        service.make_plan([], kind="systemd", binary=BINARY)


def test_a_missing_repo_flag_is_refused(git_repo: Path):
    with pytest.raises(Refused, match="--repo"):
        service.make_plan(["--server", "http://gb.invalid"], kind="systemd", binary=BINARY)


def test_a_relative_repo_is_refused(git_repo: Path):
    """A unit has no working directory worth inheriting; the service would drain elsewhere."""
    with pytest.raises(Refused, match="absolute"):
        service.make_plan(["--repo", "."], kind="systemd", binary=BINARY)


def test_the_settings_page_watcher_command_dry_runs(git_repo: Path, tmp_path: Path,
                                                     monkeypatch, capsys):
    """The settings page shows this, run from the checkout:

        gban fleet service install --name target-moved-<id> -- --repo . \\
            --server <origin> --project <id> --on target-moved

    `gban` resolves `--repo .` before forwarding. As written, with `.` still in the
    argv, the plan refuses. With the absolute checkout `gban` forwards, `--dry-run`
    renders the unit and exits 0. Parsing the command is not this check.

    `host()` is stubbed. On a Linux runner `systemctl --user` fails before the
    absolute-path check, and that refusal is a different one.

    Sabotage: forward `.` unchanged and the command exits 2 with `absolute path`.
    """
    monkeypatch.chdir(git_repo)
    monkeypatch.setattr(service, "_this_gbfleet", lambda: BINARY)
    monkeypatch.setattr(service, "host", lambda: service.Host("systemd"))
    monkeypatch.setattr(service, "unit_path_for",
                        lambda name, kind: tmp_path / f"{name}.{kind}")
    displayed = [
        "--repo", ".", "--server", "http://localhost:8080",
        "--project", "core", "--on", "target-moved",
    ]
    refused = main(["service", "install", "--dry-run", "--name", "target-moved-core", "--",
                    *displayed])
    err = capsys.readouterr().err
    assert refused == 2
    assert "absolute" in err
    assert "." in err

    checkout = str(Path(".").resolve())
    forwarded = ["--repo", checkout, *displayed[2:]]
    code = main(["service", "install", "--dry-run", "--name", "target-moved-core", "--",
                 *forwarded])
    out = capsys.readouterr()
    assert code == 0, out.err
    assert "would write" in out.out
    assert checkout in out.out
    assert "--on" in out.out and "target-moved" in out.out
    assert "--repo ." not in out.out


def test_a_repo_that_is_not_a_git_repository_is_refused(tmp_path: Path):
    plain = tmp_path / "plain"
    plain.mkdir()
    with pytest.raises(Refused, match="git repository"):
        service.make_plan(["--repo", str(plain)], kind="systemd", binary=BINARY)


def test_the_watcher_command_for_a_second_project_dry_runs(git_repo: Path, tmp_path: Path,
                                                            monkeypatch, capsys):
    """With `target-moved-core` installed, the settings page's command for another project
    (`target-moved-<id>`) is not refused as already installed; the same project's name is.

    Sabotage: give both projects the name `target-moved` and the second exits 2.
    """
    monkeypatch.chdir(git_repo)
    monkeypatch.setattr(service, "_this_gbfleet", lambda: BINARY)
    monkeypatch.setattr(service, "host", lambda: service.Host("systemd"))
    monkeypatch.setattr(service, "unit_path_for",
                        lambda name, kind: tmp_path / f"{name}.{kind}")
    checkout = str(Path(".").resolve())
    (tmp_path / "target-moved-core.systemd").write_text(
        f"ExecStart={BINARY} until --repo {checkout} --server http://localhost:8080 "
        "--project core --on target-moved\n")

    def run(project: str, name: str) -> int:
        return main(["service", "install", "--dry-run", "--name", name, "--",
                     "--repo", checkout, "--server", "http://localhost:8080",
                     "--project", project, "--on", "target-moved"])

    assert run("other-2", "target-moved-other-2") == 0, capsys.readouterr().err
    capsys.readouterr()
    assert run("other-2", "target-moved-core") == 2
    assert "already installed" in capsys.readouterr().err


def test_a_repo_that_does_not_exist_is_refused(tmp_path: Path):
    with pytest.raises(Refused, match="does not exist"):
        service.make_plan(["--repo", str(tmp_path / "nope")], kind="systemd", binary=BINARY)


def test_a_zero_interval_is_refused(git_repo: Path):
    with pytest.raises(Refused, match="at least 1 second"):
        _plan(git_repo, kind="systemd", every=0)


def test_install_without_a_key_is_refused_before_anything_is_written(git_repo: Path):
    plan = _plan(git_repo, kind="systemd")
    with pytest.raises(Refused, match=service.API_KEY_ENV):
        service.install(plan, "")
    assert not plan.unit_path.exists()


def test_service_install_of_a_watcher_with_no_cap_installs_and_the_unit_runs(
        git_repo: Path, monkeypatch, capsys):
    """GRPH-2750. `gbfleet service install --name X -- … --on stuck` with no `--cap`
    writes the unit, and the supervisor reports it running.

    Sabotage: in `make_plan`, delete `cap_required=False` from the `watcher_refusal`
    call. The command exits 2 with `--cap TOKENS is required with --on` and the unit
    is not written.
    """
    name = "grph-stuck"
    kind = "launchd"
    monkeypatch.setattr(service, "host", lambda: service.Host(kind))
    monkeypatch.setenv(service.API_KEY_ENV, KEY)
    monkeypatch.setattr(service, "_launchd_gui_domain", lambda: "gui/501")
    monkeypatch.setattr(service, "SETTLE", 0)
    monkeypatch.setattr(service, "HEALTH_POLL", 0)
    monkeypatch.setattr(service, "HEALTH_WINDOW", 0)
    monkeypatch.setattr(service, "linger", lambda: True)
    label = service.label_for(name)
    calls: list[list[str]] = []
    loaded = {"on": False}

    def fake(cmd, timeout=20.0):
        calls.append(list(cmd))
        if cmd[:2] == ["launchctl", "bootstrap"]:
            loaded["on"] = True
            return 0, "bootstrapped"
        if len(cmd) >= 2 and cmd[0] == "launchctl" and cmd[1] == "list":
            if loaded["on"]:
                return 0, f"4242\t0\t{label}"
            return 0, "1\t0\tcom.apple.something"
        return 0, ""

    monkeypatch.setattr(service, "_run", fake)
    code = main([
        "service", "install", "--name", name, "--every", "300", "--",
        "--repo", str(git_repo), "--server", "http://gb.invalid",
        "--project", "graphban", "--adapter", "claude", "--on", "stuck",
    ])
    out = capsys.readouterr()
    assert code == 0, out.err + out.out
    assert f"{name}: running" in out.out
    unit = service.unit_path_for(name, kind)
    assert unit.is_file()
    text = service._unit_text(unit.read_bytes())
    assert "--on" in text and "stuck" in text
    assert "--cap" not in text
    assert service.status(name, kind=kind).running is True
    assert ["launchctl", "bootstrap", "gui/501", str(unit)] in calls


def test_until_help_describes_cap_as_optional(capsys):
    """GRPH-2750. `until --help` says `--cap` is optional, and that the lower of it
    and the org's limit binds.

    Sabotage: put `Required with --on` back in the `--cap` help. This fails.
    """
    with pytest.raises(SystemExit) as raised:
        main(["until", "--help"])
    assert raised.value.code == 0
    text = " ".join(capsys.readouterr().out.split())
    start = text.rindex("--cap TOKENS")
    window = text[start:text.index("--strict-spend", start)]
    assert "optional" in window
    assert "the lower of it and the org's limit binds" in window
    assert "Required with --on" not in window


def test_the_standing_watcher_install_example_omits_cap():
    """GRPH-2750. The runbook's standing-watcher install command no longer copies
    a spend cap, and the section says `--cap` is optional.

    Sabotage: put `--cap 50000000` back on the example command. This fails.
    """
    doc = (Path(__file__).resolve().parents[2] / "docs" / "fleet-remote.md").read_text(
        encoding="utf-8")
    heading = "### A standing PRD watcher starts only opted-in PRDs"
    start = doc.index(heading)
    section = doc[start:doc.index("### Linger, or it dies when you log out", start)]
    fence = section.index("```bash")
    example = section[fence:section.index("```", fence + 3)]
    prose = " ".join(section.split())
    assert "--on prd-approved" in example
    assert "--cap" not in example
    assert "50000000" not in section
    assert "--cap TOKENS` is optional" in prose
    assert "the lower of it and the org's limit binds" in prose


# --- the repo path the unit ends up carrying ---------------------------------------


def test_the_repo_is_resolved_into_the_unit(git_repo: Path):
    """`/srv/repo/fleet/..` is absolute, passes every check, and reads as another directory."""
    plan = service.make_plan(["--repo", f"{git_repo}/./"], kind="systemd", binary=BINARY)
    assert plan.repo == git_repo.resolve()
    assert str(plan.repo) in plan.until_args, "the resolved path must reach `until` too"


def test_the_plan_names_the_lock_the_service_will_hold(git_repo: Path):
    """Per git COMMON DIR: a running drain refuses interactive `up` on the whole clone."""
    plan = _plan(git_repo, kind="systemd")
    assert plan.common_dir == git_repo.resolve()


# --- the environment file ------------------------------------------------------------


def test_the_key_file_holds_the_key_and_only_this_user_may_read_it(git_repo: Path, tmp_path,
                                                                   monkeypatch):
    monkeypatch.setattr(service, "CONFIG_DIR", tmp_path / "cfg")
    monkeypatch.setattr(service, "env_path_for", lambda name: tmp_path / "cfg" / f"{name}.env")
    plan = _plan(git_repo, kind="systemd")
    warnings = service.write_env(plan, KEY)
    assert warnings == []
    assert plan.env_path.read_text().strip() == f"{service.API_KEY_ENV}={KEY}"
    if os.name != "nt":
        assert plan.env_path.stat().st_mode & 0o077 == 0


# --- status: three answers, never two -----------------------------------------------


def test_an_unsupervised_host_is_unknown_not_not_installed(monkeypatch):
    monkeypatch.setattr(service, "host", lambda: service.Host("", "no systemd here"))
    state = service.status("gbfleet")
    assert state.kind == ""
    assert state.installed is None, "None is 'nobody could ask'; False would claim we looked"
    assert state.running is None
    assert "no systemd" in state.detail


def test_a_missing_unit_is_not_installed_rather_than_unknown(tmp_path: Path, monkeypatch):
    monkeypatch.setattr(service, "host", lambda: service.Host("systemd"))
    monkeypatch.setattr(service, "unit_path_for", lambda n, k: tmp_path / "absent.service")
    monkeypatch.setattr(service, "linger", lambda: None)
    state = service.status("gbfleet")
    assert state.installed is False and state.running is None


def test_a_listed_launchd_job_with_no_pid_is_not_running(monkeypatch):
    """`- 1 label` is a job launchd knows about and is not running.

    Presence in the listing is not the answer, and reading it as one is how the server's
    installer once reported "installed" over a crash loop.
    """
    monkeypatch.setattr(service, "_run",
                        lambda cmd, timeout=20.0: (0, "-\t1\tdev.graphban.fleet.gbfleet"))
    running, detail, last = service._running_launchd("dev.graphban.fleet.gbfleet")
    assert running is False and "1" in detail
    assert last == 1, "the middle column is the last exit status, and it is the whole story"


def test_a_running_launchd_job_reports_its_pid(monkeypatch):
    monkeypatch.setattr(service, "_run",
                        lambda cmd, timeout=20.0: (0, "4242\t0\tdev.graphban.fleet.gbfleet"))
    assert service._running_launchd("dev.graphban.fleet.gbfleet") == (True, "pid 4242", 0)


def test_launchctl_that_cannot_be_asked_answers_none(monkeypatch):
    monkeypatch.setattr(service, "_run", lambda cmd, timeout=20.0: (1, "boom"))
    running, _, _ = service._running_launchd("x")
    assert running is None, "a failed launchctl is not evidence that nothing is running"


@pytest.mark.parametrize("out,expected", [
    ("active", True),
    ("inactive", False), ("failed", False),
    ("", None), ("something-new", None),
    # GRPH-2555: `activating` with nothing readable from `show` is not proof of a process.
    ("activating", None),
])
def test_systemd_activity_has_three_answers(monkeypatch, out, expected):
    monkeypatch.setattr(service, "_run", lambda cmd, timeout=20.0: (0, out))
    assert service._running_systemd("gbfleet")[0] is expected


def _systemctl_activating(*, sub: str, pid: int, exit_code: int):
    def fake(cmd, timeout=20.0):
        if "is-active" in cmd:
            return 0, "activating"
        if any(arg.startswith("--property=SubState") for arg in cmd):
            return 0, (f"ActiveState=activating\nSubState={sub}\n"
                       f"MainPID={pid}\nExecMainStatus={exit_code}")
        if any(arg.startswith("--property=LoadState") for arg in cmd):
            return 0, "LoadState=loaded\nUnitFileState=enabled"
        if any(arg.startswith("--property=ExecMainStatus") for arg in cmd):
            return 0, f"ExecMainStatus={exit_code}"
        return 1, ""
    return fake


def test_systemd_auto_restart_is_not_running_and_carries_the_exit(monkeypatch):
    """GRPH-2555. `is-active` says `activating` for the whole RestartSec wait.

    Sabotage: return `True` for `activating` in `_running_systemd` again. This reads
    running and the exit is lost.
    """
    monkeypatch.setattr(service, "_run",
                        _systemctl_activating(sub="auto-restart", pid=0, exit_code=1))
    assert service._running_systemd("gbc-l1") == (False, service._WAITING_TO_RESTART, 1)


def test_systemd_activating_with_a_main_pid_is_running(monkeypatch):
    monkeypatch.setattr(service, "_run",
                        _systemctl_activating(sub="start", pid=4242, exit_code=0))
    running, detail, last = service._running_systemd("x")
    assert running is True and "pid 4242" in detail and last is None


def test_systemd_activating_with_no_main_pid_is_unknown(monkeypatch):
    monkeypatch.setattr(service, "_run",
                        _systemctl_activating(sub="start", pid=0, exit_code=0))
    assert service._running_systemd("x")[0] is None


def test_auto_restart_after_exit_0_is_idle_between_runs(tmp_path: Path, monkeypatch):
    """GRPH-2555. `grph-prd` exited 0 and waits RestartSec: idle, last exit 0."""
    name = "grph-prd"
    _unit_on_disk(tmp_path, monkeypatch, name, "systemd")
    (tmp_path / "logs").mkdir()
    (tmp_path / "logs" / f"{name}.log").write_text('{"ok": true, "reason": "idle", "exit": 0}\n')
    monkeypatch.setattr(service, "_run",
                        _systemctl_activating(sub="auto-restart", pid=0, exit_code=0))
    state = service.status(name, kind="systemd")
    line = state.line()
    assert state.running is False and state.idle
    assert "idle between runs, last exit 0" in line
    assert ": running" not in line


def test_auto_restart_after_exit_1_names_the_exit_and_until_reason(
        tmp_path: Path, monkeypatch):
    """GRPH-2555. `gbc-l1` exited 1 (`review-unsigned`) and waits RestartSec."""
    name = "gbc-l1"
    _unit_on_disk(tmp_path, monkeypatch, name, "systemd")
    (tmp_path / "logs").mkdir()
    (tmp_path / "logs" / f"{name}.log").write_text(
        '{"ok": false, "reason": "review-unsigned", "exit": 1}\n')
    monkeypatch.setattr(service, "_run",
                        _systemctl_activating(sub="auto-restart", pid=0, exit_code=1))
    state = service.status(name, kind="systemd")
    line = state.line()
    assert state.running is False and not state.idle
    assert "NOT running, last exit 1" in line
    assert "review-unsigned" in line
    assert ": running" not in line


def _unit_on_disk(tmp_path: Path, monkeypatch, name: str, kind: str) -> Path:
    """A unit file the supervisor can see, and a host that is that supervisor."""
    if kind == "launchd":
        unit = tmp_path / f"{service.label_for(name)}.plist"
        unit.write_bytes(plistlib.dumps({
            "Label": service.label_for(name),
            "EnvironmentVariables": {"PATH": "/usr/bin"},
        }))
    else:
        unit = tmp_path / f"{service.unit_name(name)}"
        unit.write_text("[Service]\nEnvironment=PATH=/usr/bin\n", encoding="utf-8")
    monkeypatch.setattr(service, "host", lambda: service.Host(kind))
    monkeypatch.setattr(service, "unit_path_for", lambda n, k: unit)
    monkeypatch.setattr(service, "linger", lambda: True)
    monkeypatch.setattr(service, "CONFIG_DIR", tmp_path)
    return unit


def _launchctl_list(text: str):
    def fake(cmd, timeout=20.0):
        return 0, text
    return fake


def test_a_launchd_unit_file_with_no_job_is_not_loaded(tmp_path: Path, monkeypatch, capsys):
    """GRPH-1852. The plist is on disk and `launchctl list` has no row for it.

    That used to print "NOT running, last exit unknown", which is a drain between
    cycles. KeepAlive will not restart a job launchd does not have. Status names
    the fix and exits non-zero.

    Sabotage: in `status`, leave `not_loaded` false when the detail is
    `_NOT_LOADED`. This line goes back to "last exit unknown" and the command
    exits 0.
    """
    name = "p95"
    _unit_on_disk(tmp_path, monkeypatch, name, "launchd")
    monkeypatch.setattr(service, "_run", _launchctl_list("1\t0\tcom.apple.something"))
    state = service.status(name, kind="launchd")
    line = state.line()
    assert state.not_loaded and not state.idle
    assert "installed but not loaded, so it will not restart" in line
    assert f"gbfleet service install --name {name}" in line
    assert "last exit unknown" not in line
    code = main(["service", "status", "--name", name])
    out = capsys.readouterr()
    assert code == 1
    assert "installed but not loaded, so it will not restart" in out.out
    assert f"gbfleet service install --name {name}" in out.out


def test_a_loaded_launchd_job_that_exited_keeps_its_exit_line(
        tmp_path: Path, monkeypatch, capsys):
    """A `-` row is a job launchd still has. Its exit line stays, and status exits 0.

    Sabotage of the not-loaded branch must not move this sentence.
    """
    name = "p95"
    _unit_on_disk(tmp_path, monkeypatch, name, "launchd")
    label = service.label_for(name)
    monkeypatch.setattr(service, "_run", _launchctl_list(f"-\t3\t{label}"))
    state = service.status(name, kind="launchd")
    line = state.line()
    assert not state.not_loaded
    assert "NOT running, last exit 3" in line
    assert "installed but not loaded" not in line
    code = main(["service", "status", "--name", name])
    out = capsys.readouterr()
    assert code == 0, out.err
    assert "NOT running, last exit 3" in out.out
    assert "installed but not loaded" not in out.out


def _systemctl(*, active: str, show: str, exit_code: str = "3"):
    def fake(cmd, timeout=20.0):
        if "is-active" in cmd:
            return 0, active
        if any(arg.startswith("--property=LoadState") for arg in cmd):
            return 0, show
        if any(arg.startswith("--property=ExecMainStatus") for arg in cmd):
            return 0, f"ExecMainStatus={exit_code}"
        return 1, ""
    return fake


@pytest.mark.parametrize("load,unit_file", [
    ("not-found", "enabled"),
    ("loaded", "disabled"),
    ("not-found", "disabled"),
    ("masked", "masked"),
])
def test_a_systemd_unit_file_that_is_not_loaded_or_enabled_says_so(
        tmp_path: Path, monkeypatch, capsys, load, unit_file):
    """The unit file exists and systemd will not start it. Same sentence as launchd.

    `not-found` is the unloaded job; `disabled` is the unit that is not enabled.
    Both used to read as "last exit unknown".
    """
    name = "p95"
    _unit_on_disk(tmp_path, monkeypatch, name, "systemd")
    monkeypatch.setattr(service, "_run", _systemctl(
        active="inactive",
        show=f"LoadState={load}\nUnitFileState={unit_file}",
    ))
    state = service.status(name, kind="systemd")
    line = state.line()
    assert state.not_loaded and not state.idle
    assert "installed but not loaded, so it will not restart" in line
    assert f"gbfleet service install --name {name}" in line
    assert "last exit unknown" not in line
    code = main(["service", "status", "--name", name])
    out = capsys.readouterr()
    assert code == 1
    assert "installed but not loaded" in out.out


def test_a_loaded_systemd_unit_that_exited_keeps_its_exit_line(
        tmp_path: Path, monkeypatch, capsys):
    """Enabled and loaded, inactive, last exit 3. That is still the exit line."""
    name = "p95"
    _unit_on_disk(tmp_path, monkeypatch, name, "systemd")
    monkeypatch.setattr(service, "_run", _systemctl(
        active="inactive",
        show="LoadState=loaded\nUnitFileState=enabled",
        exit_code="3",
    ))
    state = service.status(name, kind="systemd")
    assert not state.not_loaded
    assert "NOT running, last exit 3" in state.line()
    assert "installed but not loaded" not in state.line()
    code = main(["service", "status", "--name", name])
    out = capsys.readouterr()
    assert code == 0, out.err
    assert "NOT running, last exit 3" in out.out


def test_systemd_silence_about_load_state_is_not_called_not_loaded(
        tmp_path: Path, monkeypatch):
    """`systemctl show` saying nothing is not "not loaded". Absence is not the alarm."""
    name = "p95"
    _unit_on_disk(tmp_path, monkeypatch, name, "systemd")

    def fake(cmd, timeout=20.0):
        if "is-active" in cmd:
            return 3, "inactive"
        return 1, ""

    monkeypatch.setattr(service, "_run", fake)
    state = service.status(name, kind="systemd")
    assert not state.not_loaded
    assert "last exit unknown" in state.line()
    assert "installed but not loaded" not in state.line()


# --- install --name X reloads a unit that is already written (GRPH-1872) -------------


_ADVICE = re.compile(r"`(gbfleet [^`]+)`")


def _advice_argv(line: str) -> list[str]:
    """The command inside the first backticks, without the `gbfleet` token."""
    match = _ADVICE.search(line)
    assert match, line
    argv = match.group(1).split()
    assert argv[0] == "gbfleet", argv
    return argv[1:]


def _supervisor_that_loads(kind: str, name: str):
    """A fake supervisor: not loaded until the reload command, then loaded.

    Returns ``(fake_run, calls, loaded)``. ``loaded['on']`` flips when the reload
    command for this kind is seen, which is what a real bootstrap / enable does.
    """
    label = service.label_for(name)
    calls: list[list[str]] = []
    loaded = {"on": False}

    def fake(cmd, timeout=20.0):
        calls.append(list(cmd))
        if kind == "launchd":
            if cmd[:2] == ["launchctl", "bootstrap"]:
                loaded["on"] = True
                return 0, "bootstrapped"
            if len(cmd) >= 2 and cmd[0] == "launchctl" and cmd[1] == "list":
                if loaded["on"]:
                    return 0, f"-\t0\t{label}"
                return 0, "1\t0\tcom.apple.something"
            return 0, ""
        if kind == "systemd":
            if cmd[:4] == ["systemctl", "--user", "enable", "--now"]:
                loaded["on"] = True
                return 0, "enabled"
            if "is-active" in cmd:
                return 0, "inactive"
            if any(arg.startswith("--property=LoadState") for arg in cmd):
                if loaded["on"]:
                    return 0, "LoadState=loaded\nUnitFileState=enabled"
                return 0, "LoadState=not-found\nUnitFileState=disabled"
            if any(arg.startswith("--property=ExecMainStatus") for arg in cmd):
                return 0, "ExecMainStatus=0"
            return 0, ""
        if cmd[:2] == ["schtasks", "/Create"]:
            loaded["on"] = True
            return 0, "registered"
        if cmd[:2] == ["schtasks", "/Run"]:
            return 0, "ran"
        if "/Query" in cmd:
            if loaded["on"]:
                return 0, "Status: Ready\nLast Result: 0"
            return 1, "ERROR: The system cannot find the file specified."
        return 0, ""

    return fake, calls, loaded


@pytest.mark.parametrize("kind", ["launchd", "systemd", "schtasks"])
def test_install_name_reloads_an_existing_unit_without_rewriting_it(
        tmp_path: Path, monkeypatch, capsys, kind):
    """GRPH-1872. The command status prints loads the unit already on disk.

    Sabotage: in `_service`, drop the `if not rest: return _reload_named_service`
    branch so an empty install goes back to `make_plan`. This test's command
    exits 2 with "nothing to run" and the unit stays unloaded.
    """
    name = "p91"
    unit = _unit_on_disk(tmp_path, monkeypatch, name, kind)
    original = unit.read_bytes()
    monkeypatch.setattr(service, "_launchd_gui_domain", lambda: "gui/501")
    monkeypatch.setattr(service, "SETTLE", 0)
    monkeypatch.setattr(service, "HEALTH_POLL", 0)
    monkeypatch.setattr(service, "HEALTH_WINDOW", 0)
    fake, calls, loaded = _supervisor_that_loads(kind, name)
    monkeypatch.setattr(service, "_run", fake)

    if kind != "schtasks":
        before = service.status(name, kind=kind)
        assert before.not_loaded
        advice = _advice_argv(before.line())
        assert advice == ["service", "install", "--name", name]
        argv = advice
    else:
        # Task Scheduler has no not-loaded sentence. The same command is still
        # what an operator runs, and it must not refuse.
        argv = ["service", "install", "--name", name]

    dry = main(["service", "install", "--dry-run", "--name", name])
    dry_out = capsys.readouterr()
    assert dry == 0, dry_out.err
    assert "would load" in dry_out.out
    assert str(unit) in dry_out.out
    assert unit.read_bytes() == original
    assert loaded["on"] is False, "dry-run loaded the unit"

    code = main(argv)
    out = capsys.readouterr()
    assert code == 0, out.err + out.out
    assert unit.read_bytes() == original, "reload rewrote the unit"
    assert not (tmp_path / f"{name}.env").exists(), "reload rewrote the key file"
    assert loaded["on"] is True
    after = service.status(name, kind=kind)
    assert after.installed and not after.not_loaded
    assert "installed but not loaded" not in after.line()
    if kind == "launchd":
        assert ["launchctl", "bootstrap", "gui/501", str(unit)] in calls
    elif kind == "systemd":
        assert ["systemctl", "--user", "enable", "--now", service.unit_name(name)] in calls
    else:
        tn = service.task_name(name)
        assert ["schtasks", "/Create", "/TN", tn, "/XML", str(unit), "/F"] in calls
        assert ["schtasks", "/Run", "/TN", tn] in calls
        assert not (tmp_path / f"{name}.cmd").exists()


@pytest.mark.parametrize("kind", ["launchd", "systemd", "schtasks"])
def test_install_name_with_no_unit_still_refuses(tmp_path: Path, monkeypatch, capsys, kind):
    """A name nothing was written under is still "nothing to run".

    Sabotage: make `installed_unit_path` return a path that does not exist and
    this refusal goes away — the command would try to load it.
    """
    monkeypatch.setattr(service, "host", lambda: service.Host(kind))
    missing = tmp_path / "no-such-unit"
    monkeypatch.setattr(service, "unit_path_for", lambda n, k: missing)
    called: list[list[str]] = []
    monkeypatch.setattr(service, "_run", lambda cmd, timeout=20.0: called.append(list(cmd)) or (0, ""))
    code = main(["service", "install", "--name", "ghost"])
    err = capsys.readouterr().err
    assert code == 2
    assert "nothing to run" in err
    assert not missing.exists()
    assert called == []


# --- service restart does not wait on launchd's spawn throttle (GRPH-2592) -----------


def _stamp_throttle(unit: Path, seconds: int) -> None:
    job = plistlib.loads(unit.read_bytes())
    job["ThrottleInterval"] = seconds
    unit.write_bytes(plistlib.dumps(job))


def _no_such_service(name: str) -> str:
    """What macOS prints, exit 113, for a label it does not have."""
    return (f'Bad request.\nCould not find service "{service.label_for(name)}" in domain '
            "for user gui: 501")


def _launchctl_restart_stub(name: str, printed: str, *, code: int = 0):
    """Record every launchctl call. ``print`` answers ``printed`` except between bootout
    and bootstrap, when launchd has no such job; nothing waits."""
    calls: list[list[str]] = []

    def fake(cmd, timeout=20.0):
        calls.append(list(cmd))
        if cmd[:2] == ["launchctl", "print"]:
            verbs = [c[1] for c in calls if c[1] in ("bootout", "bootstrap")]
            if verbs[-1:] == ["bootout"]:
                return 113, _no_such_service(name)
            return code, printed
        return 0, "ok"

    return fake, calls


def _assert_reloaded_without_kickstart(calls: list[list[str]], unit: Path, name: str) -> None:
    label = service.label_for(name)
    bootout = ["launchctl", "bootout", f"gui/501/{label}"]
    bootstrap = ["launchctl", "bootstrap", "gui/501", str(unit)]
    assert bootout in calls
    assert bootstrap in calls
    assert calls.index(bootout) < calls.index(bootstrap)
    assert not any(cmd[1] == "kickstart" for cmd in calls if cmd and cmd[0] == "launchctl"), (
        "kickstart -k blocks until ThrottleInterval on a spawn-scheduled job")
    printed = [cmd for cmd in calls if cmd[:2] == ["launchctl", "print"]]
    assert printed and calls[-1] == printed[-1], (
        "the answer is read after the bootstrap")


def test_restart_on_spawn_scheduled_boots_out_and_does_not_kickstart(
        tmp_path: Path, monkeypatch, capsys):
    """GRPH-2592. A job launchd reports as "spawn scheduled" is reloaded with
    bootout and bootstrap, and the command returns with the next start time.

    Sabotage: in `_restart_launchd`, replace `_bootout_and_bootstrap` with
    `launchctl kickstart -k`. This test fails: kickstart was issued, and
    bootstrap was not.
    """
    name = "gbc-p30"
    unit = _unit_on_disk(tmp_path, monkeypatch, name, "launchd")
    _stamp_throttle(unit, 120)
    original = unit.read_bytes()
    monkeypatch.setattr(service, "_launchd_gui_domain", lambda: "gui/501")
    monkeypatch.setattr(service.time, "time", lambda: 1_700_000_000)

    def _refuse_wait(*_a, **_k):
        raise AssertionError("restart waited")

    monkeypatch.setattr(service.time, "sleep", _refuse_wait)
    fake, calls = _launchctl_restart_stub(
        name, "state = spawn scheduled\npid = 0\n")
    monkeypatch.setattr(service, "_run", fake)

    started = time.monotonic()
    code = main(["service", "restart", name])
    elapsed = time.monotonic() - started
    out = capsys.readouterr()

    assert code == 0, out.err + out.out
    assert elapsed < 5, "restart blocked on the spawn throttle"
    _assert_reloaded_without_kickstart(calls, unit, name)
    when = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(1_700_000_000 + 120))
    assert f"{name}: scheduled, next start {when} (spawn scheduled)" in out.out
    assert unit.read_bytes() == original, "restart rewrote the unit"


def test_restart_prints_running_when_launchd_has_a_pid(
        tmp_path: Path, monkeypatch, capsys):
    """The same reload, when print shows a process, says running and no next start."""
    name = "gbc-p30"
    unit = _unit_on_disk(tmp_path, monkeypatch, name, "launchd")
    monkeypatch.setattr(service, "_launchd_gui_domain", lambda: "gui/501")
    fake, calls = _launchctl_restart_stub(name, "state = running\npid = 4242\n")
    monkeypatch.setattr(service, "_run", fake)

    code = main(["service", "restart", name])
    out = capsys.readouterr()
    assert code == 0, out.err + out.out
    _assert_reloaded_without_kickstart(calls, unit, name)
    assert f"{name}: running (launchd, {unit})" in out.out
    assert "next start" not in out.out
    assert "scheduled" not in out.out


def test_restart_does_not_call_a_silent_print_running(
        tmp_path: Path, monkeypatch, capsys):
    """A print that does not say is unknown, not a clean "running" or "scheduled"."""
    name = "gbc-p30"
    unit = _unit_on_disk(tmp_path, monkeypatch, name, "launchd")
    monkeypatch.setattr(service, "_launchd_gui_domain", lambda: "gui/501")
    fake, calls = _launchctl_restart_stub(name, "", code=1)
    monkeypatch.setattr(service, "_run", fake)

    code = main(["service", "restart", name])
    out = capsys.readouterr()
    assert code == 1
    _assert_reloaded_without_kickstart(calls, unit, name)
    assert "running unknown" in out.out
    assert "scheduled" not in out.out
    assert f"{name}: running (" not in out.out


# --- restart waits out launchd's asynchronous bootout (GRPH-2790) --------------------


class _BusyLaunchd:
    """launchd with a loaded job that takes `lingers` prints to leave after bootout.

    While the old job is there, bootstrap fails the way macOS does and `print` / `list`
    still show its pid. `refuses` is how many bootstraps fail after that.
    """

    def __init__(self, name: str, *, lingers: float = 0, refuses: float = 0) -> None:
        self.name, self.lingers, self.refuses = name, lingers, refuses
        self.calls: list[list[str]] = []
        self.old, self.new, self.leaving = True, False, False

    @property
    def verbs(self) -> list[str]:
        return [c[1] for c in self.calls if c[0] == "launchctl"]

    def __call__(self, cmd, timeout=20.0):
        self.calls.append(list(cmd))
        verb = cmd[1] if cmd[0] == "launchctl" else ""
        if verb == "bootout":
            self.leaving = True
        elif verb == "print":
            if self.old and self.leaving:
                if self.lingers <= 0:
                    self.old = False
                self.lingers -= 1
            if self.old:
                return 0, "state = running\npid = 111\n"
            if self.new:
                return 0, "state = running\npid = 222\n"
            return 113, _no_such_service(self.name)
        elif verb == "bootstrap":
            if self.old:
                return 5, "Bootstrap failed: 5: Input/output error"
            if self.refuses > 0:
                self.refuses -= 1
                return 5, "Bootstrap failed: 5: Input/output error"
            self.new = True
        elif verb == "list":
            pid = "111" if self.old else "222" if self.new else ""
            return 0, f"{pid}\t0\t{service.label_for(self.name)}" if pid else ""
        return 0, ""


def _busy(monkeypatch, name: str, **kw) -> _BusyLaunchd:
    """Install the fake. Each poll advances a fake clock, so the real bound is what ends it."""
    fake = _BusyLaunchd(name, **kw)
    now = [1000.0]
    monkeypatch.setattr(service, "_launchd_gui_domain", lambda: "gui/501")
    monkeypatch.setattr(service, "_run", fake)
    monkeypatch.setattr(service, "time", SimpleNamespace(
        monotonic=lambda: now[0], time=lambda: now[0], gmtime=time.gmtime,
        strftime=time.strftime, sleep=lambda s: now.__setitem__(0, now[0] + s)))
    return fake


def test_restart_waits_for_the_old_job_to_leave_before_it_bootstraps(
        tmp_path: Path, monkeypatch, capsys):
    """Print finds the label for two polls after bootout; only then is there a bootstrap.

    Sabotage: in `_bootstrap_launchd`, bootstrap without looking at print first. The first
    call after bootout is then a bootstrap, against a job that is still there.
    """
    name = "gbc-p30"
    unit = _unit_on_disk(tmp_path, monkeypatch, name, "launchd")
    fake = _busy(monkeypatch, name, lingers=2)

    code = main(["service", "restart", name])
    out = capsys.readouterr()
    assert code == 0, out.err + out.out
    assert f"{name}: running (launchd, {unit})" in out.out
    assert fake.new, "the new job was never loaded"
    assert fake.verbs == ["bootout", "print", "print", "print", "bootstrap", "print"]


def test_restart_retries_a_bootstrap_refused_after_the_old_job_left(
        tmp_path: Path, monkeypatch, capsys):
    """Sabotage: return after the first refused bootstrap, and this restart exits 1."""
    name = "gbc-p30"
    _unit_on_disk(tmp_path, monkeypatch, name, "launchd")
    fake = _busy(monkeypatch, name, refuses=5)

    assert main(["service", "restart", name]) == 0, capsys.readouterr()
    assert fake.verbs.count("bootstrap") == 6


@pytest.mark.parametrize("stuck", [{"refuses": float("inf")}, {"lingers": float("inf")}],
                         ids=["bootstrap-refused", "old-job-never-leaves"])
@pytest.mark.parametrize("command", ["restart", "install"])
def test_a_job_that_never_loads_is_said_to_be_not_loaded_and_exits_1(
        tmp_path: Path, git_repo: Path, monkeypatch, capsys, command, stuck):
    """The bound runs out: installed but NOT loaded, the command that fixes it, exit 1.

    `old-job-never-leaves` is the reading that lies: print and list both show a pid, and
    it is the old drain's.

    Sabotage: in `_restart_launchd` / `install`, ignore the False and read print / status.
    """
    name = "gbc-p30"
    unit = _unit_on_disk(tmp_path, monkeypatch, name, "launchd")
    argv = ["service", "restart", name]
    if command == "install":
        plan = replace(_plan(git_repo, name=name, kind="launchd"), unit_path=unit)
        monkeypatch.setattr(service, "make_plan", lambda rest, **kw: plan)
        monkeypatch.setattr(service, "push_check", lambda repo: (True, "push check: ok"))
        monkeypatch.setenv(service.API_KEY_ENV, KEY)
        argv = ["service", "install", "--name", name, "--", *plan.until_args]
    fake = _busy(monkeypatch, name, **stuck)

    code = main(argv)
    out = capsys.readouterr()
    said = out.out + out.err
    assert code == 1, said
    assert f"{name}: installed but NOT loaded" in said
    assert f"`gbfleet service install --name {name}`" in said
    assert f"{name}: running" not in said
    assert not fake.new
    assert service.time.monotonic() - 1000.0 >= 60, "gave up before the bound"


def test_restart_does_not_call_a_job_that_vanished_after_bootstrap_unknown(
        tmp_path: Path, monkeypatch, capsys):
    """Bootstrap answers 0 and launchd still has no such job: not loaded, not "unknown"."""
    name = "gbc-p30"
    _unit_on_disk(tmp_path, monkeypatch, name, "launchd")
    monkeypatch.setattr(service, "_launchd_gui_domain", lambda: "gui/501")
    fake, _calls = _launchctl_restart_stub(name, _no_such_service(name), code=113)
    monkeypatch.setattr(service, "_run", fake)

    assert main(["service", "restart", name]) == 1
    out = capsys.readouterr().out
    assert "installed but NOT loaded" in out
    assert "running unknown" not in out


def test_install_name_retries_a_refused_bootstrap_but_leaves_a_loaded_job_alone(
        tmp_path: Path, monkeypatch, capsys):
    """The command restart names has to outlast the same gap, and must not wait on a job
    that is simply loaded.

    Sabotage: pass `booted_out=True` from `_load_existing`; the loaded job costs the bound.
    """
    name = "gbc-p30"
    _unit_on_disk(tmp_path, monkeypatch, name, "launchd")
    fake = _busy(monkeypatch, name, refuses=5)
    fake.old = False
    assert main(["service", "install", "--name", name]) == 0, capsys.readouterr()
    assert fake.new and fake.verbs.count("bootstrap") == 6
    assert "bootout" not in fake.verbs

    fake = _busy(monkeypatch, name)
    assert main(["service", "install", "--name", name]) == 0, capsys.readouterr()
    assert "bootstrap" not in fake.verbs
    assert service.time.monotonic() - 1000.0 < service.UNLOAD_WINDOW


def test_systemd_restart_of_an_idle_drain_returns(
        tmp_path: Path, monkeypatch, capsys):
    """systemctl restart into a clean exit is the drain between cycles, not a failure."""
    name = "gbc-p30"
    _unit_on_disk(tmp_path, monkeypatch, name, "systemd")
    (tmp_path / "logs").mkdir()
    (tmp_path / "logs" / f"{name}.log").write_text(
        '{"ok": true, "reason": "idle", "exit": 0}\n')
    calls: list[list[str]] = []

    def fake(cmd, timeout=20.0):
        calls.append(list(cmd))
        if "is-active" in cmd:
            return 3, "inactive"
        if any(str(a).startswith("--property=LoadState") for a in cmd):
            return 0, "LoadState=loaded\nUnitFileState=enabled"
        if any(str(a).startswith("--property=ExecMainStatus") for a in cmd):
            return 0, "ExecMainStatus=0"
        return 0, ""

    monkeypatch.setattr(service, "_run", fake)
    code = main(["service", "restart", name])
    out = capsys.readouterr()
    assert code == 0, out.err + out.out
    assert ["systemctl", "--user", "restart", service.unit_name(name)] in calls
    assert "idle between runs" in out.out
    assert not any(c[1] == "kickstart" for c in calls if c and c[0] == "launchctl")


# --- uninstall ------------------------------------------------------------------------


def test_uninstall_removes_the_key_file_too(tmp_path: Path, git_repo: Path, monkeypatch):
    """A live key left in ~/.config after an uninstall is what nobody goes looking for."""
    unit = tmp_path / "gbfleet.service"
    env = tmp_path / "gbfleet.env"
    unit.write_text("[Unit]\n")
    env.write_text("GBFLEET_API_KEY=x\n")
    monkeypatch.setattr(service, "host", lambda: service.Host("systemd"))
    monkeypatch.setattr(service, "unit_path_for", lambda n, k: unit)
    monkeypatch.setattr(service, "env_path_for", lambda n: env)
    monkeypatch.setattr(service, "_run", lambda cmd, timeout=20.0: (0, ""))
    removed = service.uninstall("gbfleet")
    assert set(removed) == {str(unit), str(env)}
    assert not unit.exists() and not env.exists()


def test_uninstall_on_an_unsupervised_host_refuses(monkeypatch):
    monkeypatch.setattr(service, "host", lambda: service.Host("", "nothing here"))
    with pytest.raises(Refused, match="nothing here"):
        service.uninstall("gbfleet")


def test_a_drain_between_cycles_is_idle_not_broken():
    """`until` exits 0 when there is no ready work. That is the normal state, not a fault.

    Getting this wrong would be worse than having no check: a `FAIL` for most of every cycle
    is a check an operator learns to ignore, and it would be loudest exactly when the fleet
    is behaving correctly.
    """
    idle = service.Status(name="d", kind="launchd", installed=True, running=False,
                          last_exit=0, unit_path=Path("/tmp/x"))
    dead = service.Status(name="d", kind="launchd", installed=True, running=False,
                          last_exit=1, unit_path=Path("/tmp/x"))
    unknown = service.Status(name="d", kind="launchd", installed=True, running=False,
                             last_exit=None, unit_path=Path("/tmp/x"))
    assert idle.idle and "idle between runs" in idle.line()
    assert not dead.idle and "last exit 1" in dead.line()
    # Not idle: nobody said it exited cleanly, and "we could not tell" must not read as fine.
    assert not unknown.idle and "last exit unknown" in unknown.line()


def test_a_running_service_is_never_idle():
    live = service.Status(name="d", kind="systemd", installed=True, running=True, last_exit=0)
    assert not live.idle
    assert "running" in live.line() and "stalled" not in live.line()


def _running_unit(tmp_path: Path, monkeypatch, name: str):
    unit = tmp_path / "unit.plist"
    unit.write_bytes(b"x")
    monkeypatch.setattr(service, "CONFIG_DIR", tmp_path)
    monkeypatch.setattr(service, "unit_path_for", lambda n, k: unit)
    monkeypatch.setattr(service, "_running_launchd", lambda label: (True, "pid 1", 0))
    monkeypatch.setattr(service, "linger", lambda: None)
    return service.status(name, kind="launchd")


def test_a_running_drain_that_logged_loop_silent_is_stalled(tmp_path: Path, monkeypatch):
    """GRPH-1786. launchd still has a pid. The log says the loop stopped writing.
    The line an operator reads must say stalled, and must not say running.

    Sabotage: drop the `stalled` branch in `Status.line` and this still says running.
    """
    name = "drain-1786"
    log = tmp_path / "logs" / f"{name}.log"
    log.parent.mkdir()
    log.write_text(
        '{"event": "child", "pid": 9}\n'
        '{"event": "loop_silent", "silent_for": 301, "polls": 300}\n',
        encoding="utf-8",
    )
    state = _running_unit(tmp_path, monkeypatch, name)
    assert state.stalled and state.running is True
    line = state.line()
    assert line == f"{name}: stalled (launchd, {state.unit_path})"
    assert ": running" not in line


def _stopped_unit(tmp_path: Path, monkeypatch, name: str, last_exit: int):
    unit = tmp_path / "unit.plist"
    unit.write_bytes(b"x")
    monkeypatch.setattr(service, "CONFIG_DIR", tmp_path)
    monkeypatch.setattr(service, "unit_path_for", lambda n, k: unit)
    monkeypatch.setattr(
        service, "_running_launchd",
        lambda label: (False, f"last exit {last_exit}", last_exit),
    )
    monkeypatch.setattr(service, "linger", lambda: None)
    return service.status(name, kind="launchd")


def test_a_stopped_drain_that_exited_stalled_names_the_refused_item(
    tmp_path: Path, monkeypatch,
):
    """GRPH-1643. `until` exited non-zero because a ready item stayed refused.
    `gbfleet service status` reads that summary. The line names the item and the
    refusal, and it does not say idle.

    Sabotage: in `status`, do not pass `stall` from `last_run` into `Status`.
    The line no longer contains `GBC-125 bound_seat_refused (reach)`.
    """
    name = "drain"
    log = tmp_path / "logs" / f"{name}.log"
    log.parent.mkdir()
    log.write_text(
        '{"ok": false, "reason": "stalled", "exit": 1, "refused": '
        '[{"item": "GBC-125", "reason": "bound_seat_refused (reach)"}]}\n',
        encoding="utf-8",
    )
    state = _stopped_unit(tmp_path, monkeypatch, name, 1)
    assert state.run_reason == "stalled"
    assert not state.idle
    line = state.line()
    assert "stalled: GBC-125 bound_seat_refused (reach)" in line
    assert "idle between runs" not in line


def test_a_running_drain_with_a_live_log_still_says_running(tmp_path: Path, monkeypatch):
    name = "drain-1786-live"
    log = tmp_path / "logs" / f"{name}.log"
    log.parent.mkdir()
    log.write_text('{"event": "child", "pid": 9}\n', encoding="utf-8")
    state = _running_unit(tmp_path, monkeypatch, name)
    assert not state.stalled
    assert "running" in state.line() and "stalled" not in state.line()


def test_a_running_drain_with_no_log_yet_does_not_read_as_a_confirmed_log(tmp_path, monkeypatch):
    state = _running_unit(tmp_path, monkeypatch, "drain-1786-absent")
    assert state.log_state == "absent" and not state.stalled
    assert "no log yet" in state.line()


def test_a_running_drain_whose_log_cannot_be_read_says_so(tmp_path: Path, monkeypatch):
    name = "drain-1786-unread"
    log = tmp_path / "logs" / f"{name}.log"
    log.parent.mkdir()
    log.mkdir()
    state = _running_unit(tmp_path, monkeypatch, name)
    assert state.log_state == "unread" and not state.stalled
    assert "log unread" in state.line()


# --- finding a drain nobody remembered installing -----------------------------------


@pytest.mark.parametrize("kind", ["systemd", "launchd", "schtasks"])
def test_installed_names_finds_what_this_program_wrote(tmp_path: Path, kind, monkeypatch):
    """Every unit is prefixed so it can be found again.

    Without this `status` and `doctor` can only ask about a name they already know, and an
    operator who ran `--name nightly` and forgot has a broken service neither will mention.
    """
    monkeypatch.setattr(service, "host", lambda: service.Host(kind))
    monkeypatch.setattr(service, "unit_dir", lambda k: tmp_path)
    for name in ("drain", "nightly"):
        service.unit_path_for(name, kind).write_bytes(b"x")
    # Things this program did not write, in the same directory. A LaunchAgents folder is full
    # of them, and `~/.config/systemd/user` is the user's own.
    (tmp_path / "com.someone.else.plist").write_bytes(b"x")
    (tmp_path / "syncthing.service").write_bytes(b"x")
    (tmp_path / "SomethingElse.xml").write_bytes(b"x")
    assert service.installed_names(kind) == ["drain", "nightly"]


def test_installed_names_on_an_unsupervised_host_is_empty(monkeypatch):
    monkeypatch.setattr(service, "host", lambda: service.Host("", "nothing here"))
    assert service.installed_names() == []


def test_the_systemd_unit_name_is_prefixed():
    assert service.unit_name("nightly") == "gbfleet-nightly.service"


def test_a_nonsense_short_key_does_not_trip_the_literal_guard(git_repo: Path, monkeypatch):
    """Found on the walk: `GBFLEET_API_KEY=x` refused the install.

    A substring search over a whole unit file is evidence only for a string long enough not
    to occur by accident, and "x" is in every path in it. A key too short to be real is let
    through here and fails at the server, which is the right place for it to fail.
    """
    plan = _plan(git_repo, kind="systemd")
    # The install goes on to enable the unit; that must not reach the real systemd.
    monkeypatch.setattr(service, "_run", lambda cmd, timeout=20.0: (0, ""))
    # No exception: the guard does not fire, and the install proceeds to write.
    service.install(plan, "x")
    assert plan.unit_path.exists()
    assert plan.env_path.read_text().strip().endswith("=x")


def test_a_real_length_key_still_trips_it(git_repo: Path, monkeypatch):
    plan = _plan(git_repo, kind="systemd")
    monkeypatch.setattr(service, "render", lambda _p: f"ExecStart=/x --auth={KEY}\n".encode())
    with pytest.raises(Refused, match="contains the API key"):
        service.install(plan, KEY)


# --- which gbfleet a unit is told to run --------------------------------------------


def test_the_running_gbfleet_wins(tmp_path: Path, monkeypatch):
    """The operator typed a program. Installing a different one is not done quietly."""
    typed = tmp_path / "gbfleet"
    typed.write_text("#!/bin/sh\n")
    typed.chmod(0o755)
    monkeypatch.setattr(service.sys, "argv", [str(typed)])
    monkeypatch.setattr(service.shutil, "which", lambda _n: "/somewhere/else/gbfleet")
    assert service._this_gbfleet() == str(typed.resolve())


def test_the_console_script_beside_this_interpreter_comes_before_path(tmp_path: Path,
                                                                     monkeypatch):
    """`python -m gbfleet.cli`, and every venv that is not on PATH.

    Without this the checkout's own gbfleet is invisible and a `uv tool` copy elsewhere gets
    installed instead — and on CI, where nothing is on PATH at all, `make_plan` refused.
    """
    binroot = tmp_path / "venv" / "bin"
    binroot.mkdir(parents=True)
    (binroot / "gbfleet").write_text("#!/bin/sh\n")
    (binroot / "gbfleet").chmod(0o755)
    monkeypatch.setattr(service.sys, "argv", ["/usr/lib/python3/site-packages/gbfleet/cli.py"])
    monkeypatch.setattr(service.sys, "executable", str(binroot / "python"))
    monkeypatch.setattr(service.shutil, "which", lambda _n: "/somewhere/else/gbfleet")
    assert service._this_gbfleet() == str(binroot / "gbfleet")


def test_the_interpreter_path_is_not_resolved_through_the_venv_symlink(tmp_path: Path,
                                                                      monkeypatch):
    """Measured: `.resolve()` on a venv's python lands in the INTERPRETER's bin.

    A venv `bin/python` is a symlink to the interpreter it was made from, so resolving it
    walks out of the venv entirely and the console script beside it disappears.
    """
    real = tmp_path / "toolchain" / "bin"
    real.mkdir(parents=True)
    (real / "python3").write_text("#!/bin/sh\n")
    (real / "python3").chmod(0o755)
    venv = tmp_path / "venv" / "bin"
    venv.mkdir(parents=True)
    (venv / "python").symlink_to(real / "python3")
    (venv / "gbfleet").write_text("#!/bin/sh\n")
    (venv / "gbfleet").chmod(0o755)
    monkeypatch.setattr(service.sys, "argv", ["pytest"])
    monkeypatch.setattr(service.sys, "executable", str(venv / "python"))
    monkeypatch.setattr(service.shutil, "which", lambda _n: None)
    assert service._this_gbfleet() == str(venv / "gbfleet")


def test_path_is_the_last_resort(tmp_path: Path, monkeypatch):
    found = tmp_path / "onpath" / "gbfleet"
    found.parent.mkdir()
    found.write_text("#!/bin/sh\n")
    monkeypatch.setattr(service.sys, "argv", ["pytest"])
    monkeypatch.setattr(service.sys, "executable", str(tmp_path / "nothing" / "python"))
    monkeypatch.setattr(service.shutil, "which", lambda _n: str(found))
    assert service._this_gbfleet() == str(found.resolve())


def test_no_gbfleet_anywhere_is_refused(tmp_path: Path, monkeypatch):
    monkeypatch.setattr(service.sys, "argv", ["pytest"])
    monkeypatch.setattr(service.sys, "executable", str(tmp_path / "nothing" / "python"))
    monkeypatch.setattr(service.shutil, "which", lambda _n: None)
    with pytest.raises(Refused, match="absolute path to gbfleet"):
        service._this_gbfleet()


# --- Windows: Task Scheduler, never Session-0 (GRPH-852) -----------------------------


def test_windows_host_is_schtasks_not_the_old_refusal(monkeypatch):
    """`host()` today must not return the Session-0 refusal string; schtasks is the kind."""
    monkeypatch.setattr(service, "WINDOWS", True)
    monkeypatch.setattr(service.shutil, "which",
                        lambda n: r"C:\Windows\System32\schtasks.exe" if n == "schtasks"
                        else None)
    found = service.host()
    assert found.kind == "schtasks" and found.supervised
    assert "Session" not in found.why
    assert "no user-domain equivalent" not in found.why


def test_windows_without_schtasks_is_unknown_not_not_installed(monkeypatch):
    monkeypatch.setattr(service, "WINDOWS", True)
    monkeypatch.setattr(service.shutil, "which", lambda _n: None)
    found = service.host()
    assert found.kind == "" and not found.supervised
    state = service.status("drain")
    assert state.installed is None and state.running is None
    assert "schtasks" in state.detail or "Task Scheduler" in state.detail


def test_schtasks_rendering_is_task_scheduler_not_sc_exe(git_repo: Path):
    """Sabotage of 'write a sc.exe service instead' is refused by asserting the shape."""
    plan = _plan(git_repo, kind="schtasks", path_env=r"C:\vendors;C:\Windows\System32")
    rendered = service.render(plan)
    assert rendered[:2] == b"\xff\xfe", "schtasks /Create /XML wants UTF-16 LE"
    text = rendered.decode("utf-16")
    assert "schemas.microsoft.com/windows/2004/02/mit/task" in text
    assert "InteractiveToken" in text
    assert "LogonTrigger" in text
    assert "Session-0" in text or "Session 0" in text or "not a Session-0" in text
    assert "sc.exe" not in text.lower()
    assert "create service" not in text.lower()
    assert KEY not in text
    assert r"C:\vendors" in text
    assert "InteractiveToken" in text  # logged-on-only; not S4U / password


def test_schtasks_runner_sources_env_and_sets_path(git_repo: Path):
    plan = _plan(git_repo, kind="schtasks", path_env=r"C:\vendors;C:\Windows")
    runner = service._render_schtasks_runner(plan)
    assert service.API_KEY_ENV not in runner or KEY not in runner
    assert str(plan.env_path) in runner
    assert r"C:\vendors" in runner
    assert "until" in runner
    assert str(plan.binary) in runner


def test_schtasks_install_writes_runner_and_never_calls_sc(git_repo: Path, monkeypatch):
    calls: list[list[str]] = []

    def fake_run(cmd, timeout=20.0):
        calls.append(list(cmd))
        return 0, "SUCCESS"

    monkeypatch.setattr(service, "_run", fake_run)
    monkeypatch.setattr(service, "SETTLE", 0)
    monkeypatch.setattr(service, "status",
                        lambda name, kind="": service.Status(
                            name=name, kind="schtasks", installed=True, running=False,
                            last_exit=0, path_env=r"C:\vendors",
                            logon_policy=service.LOGON_WHEN_LOGGED_ON,
                            unit_path=service.unit_path_for(name, "schtasks")))
    plan = _plan(git_repo, kind="schtasks", path_env=r"C:\vendors")
    done = service.install(plan, KEY)
    assert plan.unit_path.exists()
    assert plan.env_path.read_text().strip() == f"{service.API_KEY_ENV}={KEY}"
    runner = service.runner_path_for(plan.name)
    assert runner.exists() and KEY not in runner.read_text()
    assert any(c[:2] == ["schtasks", "/Create"] for c in calls)
    assert not any(Path(c[0]).name.lower() in {"sc", "sc.exe"} for c in calls), (
        f"Session-0 sc.exe must never be the install path; got {calls!r}"
    )
    assert done.state is not None and done.state.idle
    assert any(service.LOGON_WHEN_LOGGED_ON in w for w in done.warnings)


def test_schtasks_uninstall_removes_env_and_runner(tmp_path: Path, git_repo: Path,
                                                     monkeypatch):
    unit = tmp_path / "gbfleet-drain.xml"
    env = tmp_path / "drain.env"
    runner = tmp_path / "drain.cmd"
    unit.write_bytes(b"x")
    env.write_text("GBFLEET_API_KEY=x\n")
    runner.write_text("@echo off\n")
    monkeypatch.setattr(service, "host", lambda: service.Host("schtasks"))
    monkeypatch.setattr(service, "unit_path_for", lambda n, k: unit)
    monkeypatch.setattr(service, "env_path_for", lambda n: env)
    monkeypatch.setattr(service, "runner_path_for", lambda n: runner)
    deleted: list[list[str]] = []
    monkeypatch.setattr(service, "_run",
                        lambda cmd, timeout=20.0: (deleted.append(list(cmd)) or (0, "")))
    removed = service.uninstall("drain")
    assert set(removed) == {str(unit), str(env), str(runner)}
    assert not unit.exists() and not env.exists() and not runner.exists()
    assert any(c[:2] == ["schtasks", "/Delete"] for c in deleted)


def test_schtasks_status_names_logon_policy_and_idle_is_not_a_fault(monkeypatch):
    idle = service.Status(
        name="drain", kind="schtasks", installed=True, running=False, last_exit=0,
        unit_path=Path("C:/x.xml"), logon_policy=service.LOGON_WHEN_LOGGED_ON,
        path_env=r"C:\vendors")
    assert idle.idle
    line = idle.line()
    assert "idle between runs" in line
    assert service.LOGON_WHEN_LOGGED_ON in line


def test_schtasks_query_ready_with_exit_0_is_idle(monkeypatch):
    listing = (
        "\nFolder: \\\n"
        "HostName:                             BOX\n"
        "TaskName:                             \\gbfleet-drain\n"
        "Status:                               Ready\n"
        "Last Result:                          0\n"
    )
    monkeypatch.setattr(service, "_run", lambda cmd, timeout=20.0: (0, listing))
    running, detail, last = service._running_schtasks("drain")
    assert running is False and last == 0
    assert "0" in detail


def test_schtasks_query_running_is_alive(monkeypatch):
    listing = (
        "Status:                               Running\n"
        "Last Result:                          267009\n"
    )
    monkeypatch.setattr(service, "_run", lambda cmd, timeout=20.0: (0, listing))
    running, _, last = service._running_schtasks("drain")
    assert running is True and last is None


def test_schtasks_load_uses_schtasks_create_xml(git_repo: Path, monkeypatch):
    seen: list[list[str]] = []
    monkeypatch.setattr(service, "_run",
                        lambda cmd, timeout=20.0: (seen.append(list(cmd)) or (0, "ok")))
    plan = _plan(git_repo, kind="schtasks")
    plan.unit_path.parent.mkdir(parents=True, exist_ok=True)
    plan.unit_path.write_bytes(b"x")
    service._load_schtasks(plan)
    create = next(c for c in seen if c[:2] == ["schtasks", "/Create"])
    assert "/XML" in create and str(plan.unit_path) in create
    assert service.task_name(plan.name) in create
    assert any(c[:2] == ["schtasks", "/Run"] for c in seen)


def test_install_refuses_a_utf16_task_that_embeds_the_key(git_repo: Path, monkeypatch):
    """UTF-8 byte search would miss a key living in a UTF-16 task XML."""
    plan = _plan(git_repo, kind="schtasks")
    smuggled = f'<?xml version="1.0"?><Task><Arguments>--auth={KEY}</Arguments></Task>'
    monkeypatch.setattr(service, "render", lambda _p: smuggled.encode("utf-16"))
    with pytest.raises(Refused, match="contains the API key"):
        service.install(plan, KEY)
    assert not plan.unit_path.exists()


def _drain(**kw):
    return service.Status(name="d", kind="launchd", installed=True, running=False,
                          last_exit=0, unit_path=Path("/tmp/x"), **kw)


def test_exit_zero_unready_is_not_idle_and_prints_count():
    s = _drain(run_reason="unready", unready=2)
    assert not s.idle and "unready" in s.line() and "2" in s.line()


def test_exit_zero_empty_queue_is_idle():
    s = _drain(run_reason="idle")
    assert s.idle and "idle between runs" in s.line()


def test_exit_zero_merge_pending_is_not_idle():
    """GRPH-1818. ``until`` exits 0 with ``reason: merge-pending`` while a signed-off
    pull request is still open. That record is not a drained queue.

    Sabotage: drop ``merge-pending`` from ``_NOT_A_DRAINED_EXIT`` and this is idle
    and says "idle between runs".
    """
    pending = _drain(run_reason="merge-pending")
    assert not pending.idle
    line = pending.line()
    assert "merge-pending" in line
    assert "idle between runs" not in line
    assert "drained" not in line
    # The other two exit-0 readings stay where they were.
    assert not _drain(run_reason="unready", unready=1).idle
    assert _drain(run_reason="idle").idle


def test_status_reads_a_merge_pending_record_as_not_idle(tmp_path: Path, monkeypatch):
    """The call, not the property: ``service.status`` reads the newest until JSON.

    Sabotage: stop passing ``run_reason`` from ``last_run`` into ``Status`` and
    this says "idle between runs".
    """
    name = "drain-1818"
    log = tmp_path / "logs" / f"{name}.log"
    log.parent.mkdir()
    log.write_text(
        '{"ok": false, "reason": "merge-pending", "exit": 0, '
        '"waits": ["GRPH-1: MERGE PENDING"]}\n',
        encoding="utf-8",
    )
    state = _stopped_unit(tmp_path, monkeypatch, name, 0)
    assert state.run_reason == "merge-pending"
    assert not state.idle
    line = state.line()
    assert "merge-pending" in line
    assert "idle between runs" not in line
    assert "drained" not in line


def test_exit_zero_waiting_is_not_idle_and_names_the_other_item():
    """GRPH-2579. A drain whose only remaining work waits on a linked project
    exits 0 with ``reason: waiting``. That is not idle between runs.

    Sabotage: drop ``waiting`` from ``_NOT_BETWEEN_RUNS`` and this is idle.
    """
    waiting = _drain(run_reason="waiting", stall="GRPH-9 waiting on GRPH-8")
    assert not waiting.idle
    line = waiting.line()
    assert "waiting:" in line and "GRPH-8" in line
    assert "idle between runs" not in line


def test_last_run_reads_a_waiting_detail(tmp_path, monkeypatch):
    monkeypatch.setattr(service, "CONFIG_DIR", tmp_path)
    (tmp_path / "logs").mkdir()
    log = tmp_path / "logs" / "d.log"
    log.write_text(
        '{"reason": "waiting", "exit": 0, "detail": "GRPH-9 waiting on GRPH-8"}\n')
    assert service.last_run("d") == ("waiting", 0, "GRPH-9 waiting on GRPH-8")
    log.write_text(
        '{"reason": "waiting", "exit": 0, '
        '"cross_project_waits": ["GRPH-9 waiting on GRPH-8"]}\n')
    assert service.last_run("d") == ("waiting", 0, "GRPH-9 waiting on GRPH-8")


def test_exit_zero_without_reason_is_unknown_not_idle():
    s = _drain(run_reason="")
    assert not s.idle and "reason unknown" in s.line()


def test_last_run_reads_newest_json(tmp_path, monkeypatch):
    monkeypatch.setattr(service, "CONFIG_DIR", tmp_path)
    (tmp_path / "logs").mkdir()
    log = tmp_path / "logs" / "d.log"
    log.write_text('{"reason": "idle"}\nnoise\n{"reason": "unready", "unready": [{"id": "a"}]}\n')
    assert service.last_run("d") == ("unready", 1, "")
    log.write_text("no json here\n")
    assert service.last_run("d") == ("", 0, "")


def test_last_run_reads_a_newest_record_longer_than_the_window(tmp_path, monkeypatch):
    """GRPH-1698: a newest JSON line over 64 KiB (large `resolutions`) must not fall back to
    an older run's reason. Sabotage: drop the window widening and this reads ("", 0)."""
    import json as _json

    monkeypatch.setattr(service, "CONFIG_DIR", tmp_path)
    (tmp_path / "logs").mkdir()
    big = _json.dumps({"reason": "unready", "unready": [{"id": "a"}, {"id": "b"}],
                       "resolutions": ["x" * 1000] * 200})
    (tmp_path / "logs" / "d.log").write_text('{"reason": "idle"}\n' + big + "\n")
    assert service.last_run("d") == ("unready", 2, "")


def test_last_notice_status_lines(monkeypatch, tmp_path):
    """GRPH-1916: drained prints its time; a held stall prints items and reasons."""
    monkeypatch.setattr(service, "CONFIG_DIR", tmp_path)
    assert service.last_notice("d") is None
    assert service.notice_lines(None) == []
    service.record_notice("d", {"prd": "P", "outcome": "drained", "open": [],
                                "sent_at": "2026-11-24T10:00:00+00:00"})
    got = service.last_notice("d")
    assert service.notice_lines(got) == ["  last notice: drained, sent 2026-11-24T10:00:00+00:00"]
    service.record_notice("d", {"prd": "P", "outcome": "stalled", "sent_at": "T",
                                "open": [{"item": "GRPH-1", "reason": "held"}]})
    lines = service.notice_lines(service.last_notice("d"))
    assert lines[0] == "  last notice: stalled (held), sent T"
    assert lines[1] == "    GRPH-1: held"
    assert not any("silent" in line for line in lines)


def _status_reading_notice(monkeypatch, **fields):
    """`service status --name d` over a fake host, with the real `last_notice` behind it."""
    monkeypatch.setattr(service, "host", lambda: service.Host("launchd"))
    monkeypatch.setattr(service, "installed_names", lambda kind="": ["d"])

    def fake(name, kind=""):
        return service.Status(name=name, kind="launchd", installed=True,
                              unit_path=service.unit_path_for(name, "launchd"),
                              path_env="/usr/bin", notice=service.last_notice(name), **fields)

    monkeypatch.setattr(service, "status", fake)


def test_service_status_prints_the_recorded_drained_notice(monkeypatch, tmp_path, capsys):
    """GRPH-1916. Sabotage: drop the `notice_lines` loop in `cli._service_status`."""
    monkeypatch.setattr(service, "CONFIG_DIR", tmp_path)
    service.record_notice("d", {"prd": "P", "outcome": "drained", "open": [],
                                "sent_at": "2026-11-24T10:00:00+00:00"})
    _status_reading_notice(monkeypatch, running=False, last_exit=0, run_reason="idle")
    assert main(["service", "status", "--name", "d"]) == 0
    out = capsys.readouterr().out
    assert "last notice: drained, sent 2026-11-24T10:00:00+00:00" in out


def test_service_status_prints_a_held_stall_with_its_items(monkeypatch, tmp_path, capsys):
    monkeypatch.setattr(service, "CONFIG_DIR", tmp_path)
    service.record_notice("d", {"prd": "P", "outcome": "stalled", "sent_at": "T",
                                "open": [{"item": "GRPH-1", "reason": "blocker: x"}]})
    _status_reading_notice(monkeypatch, running=False, last_exit=0, run_reason="idle")
    main(["service", "status", "--name", "d"])
    out = capsys.readouterr().out
    assert "last notice: stalled (held), sent T" in out
    assert "    GRPH-1: blocker: x" in out


def test_a_loop_silent_service_keeps_its_wording(monkeypatch, tmp_path, capsys):
    """The `loop_silent` stall is not a drain stall: no "(held)", no notice line."""
    monkeypatch.setattr(service, "CONFIG_DIR", tmp_path)
    _status_reading_notice(monkeypatch, running=True, stalled=True, log_state="stalled")
    main(["service", "status", "--name", "d"])
    out = capsys.readouterr().out
    assert "d: stalled (launchd" in out
    assert "(held)" not in out and "last notice" not in out


def test_real_status_reads_the_recorded_notice(tmp_path: Path, monkeypatch, capsys):
    """GRPH-1916. The real `service.status`, not a fake, carries the last notice.

    Sabotage: pass `notice=None` at the end of `service.status`. `state.notice` is
    None and `service status` prints no notice line.
    """
    name = "p95"
    _unit_on_disk(tmp_path, monkeypatch, name, "launchd")
    label = service.label_for(name)
    monkeypatch.setattr(service, "_run", _launchctl_list(f"-\t0\t{label}"))
    service.record_notice(name, {"prd": "P", "outcome": "drained", "open": [],
                                 "sent_at": "2026-11-24T10:00:00+00:00"})
    state = service.status(name, kind="launchd")
    assert state.notice and state.notice["outcome"] == "drained"
    main(["service", "status", "--name", name])
    out = capsys.readouterr().out
    assert "last notice: drained, sent 2026-11-24T10:00:00+00:00" in out


# --- a borrowed credential (GRPH-2293) -----------------------------------------------


def _lender(name: str = "drain") -> Path:
    """An installed service's key file, the one `--credential` borrows."""
    env = service.env_path_for(name)
    env.parent.mkdir(parents=True, exist_ok=True)
    env.write_text(f"{service.API_KEY_ENV}={KEY}\n")
    return env


def _quiet_install(monkeypatch, kind: str, name: str):
    monkeypatch.setattr(service, "_launchd_gui_domain", lambda: "gui/501")
    monkeypatch.setattr(service, "SETTLE", 0)
    monkeypatch.setattr(service, "HEALTH_POLL", 0)
    monkeypatch.setattr(service, "HEALTH_WINDOW", 0)
    monkeypatch.setattr(service, "linger", lambda: True)
    fake, calls, _loaded = _supervisor_that_loads(kind, name)
    monkeypatch.setattr(service, "_run", fake)
    return calls


@pytest.mark.parametrize("kind", ["launchd", "systemd", "schtasks"])
def test_a_borrowed_credential_is_loaded_and_never_copied(git_repo: Path, monkeypatch,
                                                          capsys, kind):
    """`--credential drain` writes no GRPH-P1.env and the unit loads drain.env.

    Sabotage: in `make_plan`, use `env_path_for(name)` whatever `credential` says. The
    unit then loads GRPH-P1.env, install writes it, and this test fails on both.
    """
    lender = _lender()
    monkeypatch.delenv(service.API_KEY_ENV, raising=False)
    monkeypatch.setattr(service, "host", lambda: service.Host(kind))
    _quiet_install(monkeypatch, kind, "GRPH-P1")
    code = main(["service", "install", "--name", "GRPH-P1", "--credential", "drain",
                 "--", *_args(git_repo)])
    out = capsys.readouterr()
    assert code == 0, out.err + out.out
    assert not service.env_path_for("GRPH-P1").exists(), "a second copy of the key was written"
    assert lender.read_text() == f"{service.API_KEY_ENV}={KEY}\n", "the lender's file changed"
    unit = service.unit_path_for("GRPH-P1", kind)
    text = service._unit_text(unit.read_bytes())
    assert str(lender) in text or kind == "schtasks"
    assert str(service.env_path_for("GRPH-P1")) not in text
    if kind == "schtasks":
        runner = service.runner_path_for("GRPH-P1").read_text(encoding="utf-8")
        assert str(lender) in runner
        assert str(service.env_path_for("GRPH-P1")) not in runner
    assert KEY not in text
    assert service.borrowed_credential("GRPH-P1", kind) == "drain"
    assert "borrowed from drain" in out.out


@pytest.mark.parametrize("kind", ["launchd", "systemd", "schtasks"])
def test_uninstalling_a_borrower_leaves_the_lenders_key(git_repo: Path, monkeypatch, kind):
    """Uninstalling a PRD drain must not break the line drain.

    Sabotage: in `uninstall`, list `env_path_for(name)` and the borrowed file regardless.
    drain.env goes, and this test fails.
    """
    lender = _lender()
    monkeypatch.setattr(service, "host", lambda: service.Host(kind))
    _quiet_install(monkeypatch, kind, "GRPH-P1")
    plan = _plan(git_repo, name="GRPH-P1", kind=kind, credential="drain")
    service.install(plan, "")
    unit = service.unit_path_for("GRPH-P1", kind)
    assert unit.exists()
    # Even a stray GRPH-P1.env this unit never wrote is not its to delete.
    stray = service.env_path_for("GRPH-P1")
    stray.write_text("GBFLEET_API_KEY=someone-elses\n")
    removed = service.uninstall("GRPH-P1", kind=kind)
    assert str(unit) in removed
    assert not unit.exists()
    assert lender.exists(), "uninstalling the borrower deleted the lender's key"
    assert stray.exists()
    assert str(lender) not in removed


@pytest.mark.parametrize("kind", ["launchd", "systemd", "schtasks"])
def test_uninstalling_a_unit_that_wrote_its_own_key_still_deletes_it(git_repo: Path,
                                                                     monkeypatch, kind):
    monkeypatch.setattr(service, "host", lambda: service.Host(kind))
    _quiet_install(monkeypatch, kind, "drain")
    plan = _plan(git_repo, name="drain", kind=kind)
    service.install(plan, KEY)
    own = service.env_path_for("drain")
    assert own.exists()
    assert service.borrowed_credential("drain", kind) == ""
    removed = service.uninstall("drain", kind=kind)
    assert str(own) in removed and not own.exists()


def test_a_credential_with_no_env_file_is_refused_and_writes_nothing(git_repo: Path,
                                                                     monkeypatch, capsys):
    monkeypatch.setattr(service, "host", lambda: service.Host("systemd"))
    missing = service.env_path_for("nosuch")
    code = main(["service", "install", "--name", "GRPH-P1", "--credential", "nosuch",
                 "--", *_args(git_repo)])
    err = capsys.readouterr().err
    assert code == 2
    assert str(missing) in err
    assert not service.unit_path_for("GRPH-P1", "systemd").exists()
    assert not service.env_path_for("GRPH-P1").exists()


def test_a_credential_that_is_a_path_is_refused(git_repo: Path):
    with pytest.raises(Refused, match="not a path"):
        _plan(git_repo, name="GRPH-P1", kind="systemd", credential="../drain")


def test_no_key_and_no_credential_names_credential_as_the_fix(git_repo: Path):
    plan = _plan(git_repo, name="GRPH-P1", kind="systemd")
    with pytest.raises(Refused, match="--credential"):
        service.install(plan, "")
    assert not plan.unit_path.exists()
    assert not plan.env_path.exists()


@pytest.mark.parametrize("kind", ["launchd", "systemd", "schtasks"])
def test_status_names_the_credential_file_and_never_the_key(git_repo: Path, monkeypatch,
                                                            capsys, kind):
    lender = _lender()
    monkeypatch.setattr(service, "host", lambda: service.Host(kind))
    _quiet_install(monkeypatch, kind, "GRPH-P1")
    service.install(_plan(git_repo, name="GRPH-P1", kind=kind, credential="drain"), "")
    state = service.status("GRPH-P1", kind=kind)
    assert state.env_path == lender and state.credential == "drain"
    capsys.readouterr()
    main(["service", "status", "--name", "GRPH-P1"])
    out = capsys.readouterr().out
    assert f"key:    {lender} (borrowed from drain)" in out
    assert KEY not in out


def test_reload_rewrites_the_key_file_from_the_current_key(tmp_path: Path, monkeypatch, capsys):
    """GRPH-2297 D2. A reload with a key in the environment rewrites `<name>.env` (0600).

    Sabotage: drop `refresh_env` from `_reload_named_service` and the file is never written.
    """
    name = "p91"
    kind = "systemd"
    unit = _unit_on_disk(tmp_path, monkeypatch, name, kind)
    original = unit.read_bytes()
    monkeypatch.setattr(service, "SETTLE", 0)
    monkeypatch.setattr(service, "HEALTH_POLL", 0)
    monkeypatch.setattr(service, "HEALTH_WINDOW", 0)
    fake, _calls, _loaded = _supervisor_that_loads(kind, name)
    monkeypatch.setattr(service, "_run", fake)
    monkeypatch.setenv("GBFLEET_API_KEY", "fresh-key-value")
    assert main(["service", "install", "--name", name]) == 0
    capsys.readouterr()
    env = service.env_path_for(name)
    assert env.read_text() == "GBFLEET_API_KEY=fresh-key-value\n"
    if os.name != "nt":
        assert (env.stat().st_mode & 0o777) == 0o600
    assert unit.read_bytes() == original


@pytest.mark.parametrize("kind", ["launchd", "systemd", "schtasks"])
def test_install_uninstall_install_writes_the_key_file_with_no_person_step(
        git_repo: Path, monkeypatch, capsys, kind):
    """GRPH-2297 D2. What `gban fleet service install --name <new> -- …` runs: the key is in
    the environment (gban put it there), `<new>.env` is written 0600 holding it, and an
    uninstall (which deletes the file) followed by the same install writes it again.

    Sabotage: skip `write_env` in `install` and the first assertion on the file fails.
    """
    name = "GRPH-PNEW"
    monkeypatch.setattr(service, "host", lambda: service.Host(kind))
    _quiet_install(monkeypatch, kind, name)
    monkeypatch.setenv(service.API_KEY_ENV, KEY)
    env = service.env_path_for(name)
    argv = ["service", "install", "--name", name, "--", *_args(git_repo)]
    for attempt in ("install", "reinstall"):
        code = main(argv)
        out = capsys.readouterr()
        assert code == 0, f"{attempt}: {out.err}{out.out}"
        assert env.read_text() == f"{service.API_KEY_ENV}={KEY}\n", attempt
        if os.name != "nt" and kind != "schtasks":
            assert (env.stat().st_mode & 0o777) == 0o600, attempt
        assert KEY not in out.out + out.err
        assert main(["service", "uninstall", "--name", name]) == 0
        capsys.readouterr()
        assert not env.exists(), "uninstall left the key file behind"


def _logs_with_mtimes(tmp_path: Path, name: str, *, err: str | None, err_at: float | None,
                      out: str | None, out_at: float | None) -> None:
    import os

    logs = tmp_path / "logs"
    logs.mkdir(exist_ok=True)
    if err is not None:
        path = logs / f"{name}.err.log"
        path.write_text(err, encoding="utf-8")
        os.utime(path, (err_at, err_at))
    if out is not None:
        path = logs / f"{name}.log"
        path.write_text(out, encoding="utf-8")
        os.utime(path, (out_at, out_at))


_STALE_TRACEBACK = ("Traceback (most recent call last):\n  ...\n"
                    "gbfleet.seat.UnrenderableSeat: grok's config.toml has no place for "
                    "['args', 'command'] on server 'browser'.\n")
_CONFIG_SUMMARY = ('{"event": "line"}\n'
                   '{"ok": false, "reason": "config", "exit": 2, '
                   '"detail": "--line could not be resolved: HTTP 502"}\n')


def test_status_names_the_latest_summary_not_a_weeks_old_stderr_line(
        tmp_path: Path, monkeypatch, capsys):
    """GRPH-2318: the err log was last written three weeks before this exit.

    Sabotage: in `exit_reason`, read stderr unconditionally (drop the mtime test) and
    status names the stale UnrenderableSeat traceback instead of `config`.
    """
    name = "p95"
    _unit_on_disk(tmp_path, monkeypatch, name, "launchd")
    label = service.label_for(name)
    monkeypatch.setattr(service, "_run", _launchctl_list(f"-\t2\t{label}"))
    now = 1_796_700_000.0
    _logs_with_mtimes(tmp_path, name, err=_STALE_TRACEBACK, err_at=now - 21 * 86400,
                      out=_CONFIG_SUMMARY, out_at=now)
    state = service.status(name, kind="launchd")
    line = state.line()
    assert "NOT running, last exit 2" in line
    assert "config: --line could not be resolved: HTTP 502" in line
    assert "UnrenderableSeat" not in line
    main(["service", "status", "--name", name])
    out = capsys.readouterr()
    assert "UnrenderableSeat" not in out.out
    assert "config: --line could not be resolved" in out.out


def test_status_names_stderr_written_after_the_last_summary(tmp_path: Path, monkeypatch):
    """A crash before `until` printed a summary: stderr is the latest run's word."""
    name = "p95"
    _unit_on_disk(tmp_path, monkeypatch, name, "launchd")
    monkeypatch.setattr(service, "_run",
                        _launchctl_list(f"-\t1\t{service.label_for(name)}"))
    now = 1_796_700_000.0
    _logs_with_mtimes(tmp_path, name, err="Traceback ...\nRuntimeError: boom\n", err_at=now,
                      out=_CONFIG_SUMMARY, out_at=now - 3600)
    line = service.status(name, kind="launchd").line()
    assert line.endswith("— RuntimeError: boom")


@pytest.mark.parametrize("out", [None, "plain text, no summary\n"])
def test_status_says_no_reason_rather_than_showing_older_stderr(
        tmp_path: Path, monkeypatch, out):
    """Nothing from the latest run: say so, and do not quote the older stderr line."""
    name = "p95"
    _unit_on_disk(tmp_path, monkeypatch, name, "launchd")
    monkeypatch.setattr(service, "_run",
                        _launchctl_list(f"-\t2\t{service.label_for(name)}"))
    now = 1_796_700_000.0
    _logs_with_mtimes(tmp_path, name, err=_STALE_TRACEBACK, err_at=now - 21 * 86400,
                      out=out, out_at=now)
    line = service.status(name, kind="launchd").line()
    if out is None:
        # No stdout log at all: the err log is the only record, and it is the latest one.
        assert "UnrenderableSeat" in line
    else:
        assert service.NO_LATEST_REASON in line
        assert "UnrenderableSeat" not in line


def test_status_does_not_quote_an_older_summary_after_a_killed_run(
        tmp_path: Path, monkeypatch):
    """GRPH-2335: the latest run logged events and was SIGKILLed before its summary.

    Sabotage: in `_summary_in`, drop the `latest` event check (return the newest summary
    regardless of what follows it) and status names the older run's `config` reason.
    """
    name = "p95"
    _unit_on_disk(tmp_path, monkeypatch, name, "launchd")
    monkeypatch.setattr(service, "_run",
                        _launchctl_list(f"-\t9\t{service.label_for(name)}"))
    now = 1_796_700_000.0
    killed = _CONFIG_SUMMARY + '{"event": "line"}\n{"event": "claimed", "id": "X-1"}\n'
    _logs_with_mtimes(tmp_path, name, err=_STALE_TRACEBACK, err_at=now - 21 * 86400,
                      out=killed, out_at=now)
    assert service.exit_reason(name) == service.NO_LATEST_REASON
    line = service.status(name, kind="launchd").line()
    assert service.NO_LATEST_REASON in line
    assert "config" not in line
    assert "UnrenderableSeat" not in line


def test_status_names_the_killed_runs_stderr_over_an_older_summary(
        tmp_path: Path, monkeypatch):
    """The killed run did write stderr: that is its word, not the older summary."""
    name = "p95"
    _unit_on_disk(tmp_path, monkeypatch, name, "launchd")
    monkeypatch.setattr(service, "_run",
                        _launchctl_list(f"-\t1\t{service.label_for(name)}"))
    now = 1_796_700_000.0
    _logs_with_mtimes(tmp_path, name, err="MemoryError: out of memory\n", err_at=now,
                      out=_CONFIG_SUMMARY + '{"event": "line"}\n', out_at=now - 5)
    assert service.exit_reason(name) == "MemoryError: out of memory"


def test_status_with_no_logs_says_no_reason(tmp_path: Path, monkeypatch):
    name = "p95"
    _unit_on_disk(tmp_path, monkeypatch, name, "launchd")
    monkeypatch.setattr(service, "_run",
                        _launchctl_list(f"-\t2\t{service.label_for(name)}"))
    assert service.NO_LATEST_REASON in service.status(name, kind="launchd").line()
