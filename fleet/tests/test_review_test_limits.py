"""The spec reviewer's one way to run a local test (GRPH-3797). See `review_test` for sabotage."""
from __future__ import annotations

import os
import shutil
import socket
import subprocess
import sys
import time
from pathlib import Path

import pytest

from gbfleet import cli
from gbfleet import review_test as rt
from gbfleet import watcher

def _sandbox_ready() -> bool:
    if not sys.platform.startswith("linux"):
        return False
    argv, _ = rt.limited_argv(["true"], Path.cwd(), Path("/tmp"))
    return bool(argv) and not rt._probe(argv, None)


#: The tests of the Linux sandbox. A Mac runs the `test_on_a_mac_...` tests instead.
needs_sandbox = pytest.mark.skipif(
    not _sandbox_ready(),
    reason="no working Linux sandbox on this host")
#: The tests that run the Mac sandbox. They are not skipped on a Mac whose sandbox does not
#: start: there they fail, since a profile that does not load is what they are for.
mac_only = pytest.mark.skipif(sys.platform != "darwin", reason="runs the macOS sandbox")
#: The sandbox and the collection of what a test started are for Linux and macOS. The fleet
#: suite also runs on Windows, where `run_limited` refuses before either is reached.
posix_only = pytest.mark.skipif(os.name != "posix", reason="Linux and macOS only")
PY = sys.executable


def _q(path) -> str:
    """A path as the Mac profile writes it: quoted, with `\\` and `"` escaped."""
    return rt._sb_path(path)


#: pytest's tmp lives under /tmp, and the checkout a test runs in is shown to it, so a probe
#: that must be hidden for the right reason cannot sit there.
OUTSIDE_TMP = Path("/var/tmp")


def _run(code, tmp_path, **kw):
    return rt.run_limited([PY, "-c", code], tmp_path, **kw)


def _outside_tmp(name: str) -> Path:
    """A writable directory that is neither under /tmp nor inside the checkout."""
    root = OUTSIDE_TMP if OUTSIDE_TMP.is_dir() and os.access(OUTSIDE_TMP, os.W_OK) else Path.home()
    path = root / f"gbfleet-review-test-{name}-{os.getpid()}"
    if str(path.resolve()).startswith("/tmp/") or str(path.resolve()) == "/tmp":
        raise RuntimeError(f"{path} is under /tmp, so the sandbox would hide it for the wrong reason")
    return path


def _pids_named(marker: str) -> list[int]:
    found = []
    proc = Path("/proc")
    if proc.is_dir():
        needle = marker.encode()
        for entry in proc.iterdir():
            if not entry.name.isdigit():
                continue
            try:
                cmd = (entry / "cmdline").read_bytes()
            except OSError:
                continue
            if needle in cmd:
                found.append(int(entry.name))
        return found
    try:
        out = subprocess.check_output(["ps", "-axo", "pid=,command="], text=True, timeout=5)
    except (OSError, subprocess.SubprocessError):
        return found
    for line in out.splitlines():
        if marker in line:
            found.append(int(line.split()[0]))
    return found


@pytest.mark.parametrize("platform,tool", [("linux", "bwrap"), ("darwin", "sandbox-exec")])
def test_a_host_that_cannot_apply_a_limit_does_not_run_and_is_not_verified(
        platform, tool, tmp_path, monkeypatch):
    monkeypatch.setattr(rt.shutil, "which", lambda name: None)
    res = rt.run_limited([PY, "-c", "open(%r,'w')" % str(tmp_path / "ran")], tmp_path,
                         platform=platform)
    assert not res.verified and res.limit == "sandbox" and tool in res.reason
    assert not (tmp_path / "ran").exists()
    assert res.statement().startswith("not verified")


def test_macos_profile_denies_network_outside_writes_and_key_files(tmp_path):
    env = tmp_path / ".env"
    env.write_text("SECRET=1")
    seat = tmp_path / ".gbfleet-instruction"
    seat.write_text("seat")
    mcp = tmp_path / ".cursor"
    mcp.mkdir()
    (mcp / "mcp.json").write_text("{}")
    prof = rt._mac_profile(tmp_path, tmp_path / "t")
    home = _q(Path.home())
    assert "(deny network*)" in prof and "(deny file-write*)" in prof
    assert f"(allow file-write* (subpath {_q(tmp_path / 't')}) " in prof
    # Reads are denied whole and then allowed by name: the home folder is in no allow.
    assert "(deny file-read*)(allow file-read-metadata)(allow file-read* " in prof
    assert f"(subpath {home})" not in prof and f"(literal {home})" not in prof
    assert f"(subpath {_q(tmp_path)})" in prof
    assert _q(env) in prof and _q(seat) in prof and _q(mcp / "mcp.json") in prof
    assert f"(deny file-read* (subpath {_q(rt.watcher_state())}))" in prof
    assert "/var/run" in prof and "unix-socket" in prof


def test_the_macos_command_is_built_when_sandbox_exec_exists(tmp_path, monkeypatch):
    monkeypatch.setattr(rt.shutil, "which", lambda name: "/usr/bin/sandbox-exec")
    argv, why = rt.limited_argv(["echo", "x"], tmp_path, tmp_path / "t", "darwin")
    assert argv[0] == "/usr/bin/sandbox-exec" and argv[-2:] == ["echo", "x"] and not why


@needs_sandbox
def test_a_passing_test_is_verified(tmp_path):
    res = _run("print('ok')", tmp_path)
    assert res.verified and "ok" in res.output


@needs_sandbox
def test_a_network_connection_is_stopped(tmp_path):
    # A host with no route would fail an off-box connect even with the sandbox off, so the
    # probe is a listener this process owns: sharing the net namespace must make it succeed.
    srv = socket.socket()
    srv.bind(("127.0.0.1", 0))
    srv.listen(1)
    port = srv.getsockname()[1]
    try:
        code = (f"import socket\ns=socket.socket()\ns.settimeout(3)\n"
                f"s.connect(('127.0.0.1',{port}))")
        res = _run(code, tmp_path)
        assert not res.verified and res.limit == "network"
    finally:
        srv.close()


@needs_sandbox
def test_the_cli_runs_the_command_after_dashdash(tmp_path, monkeypatch, capsys):
    monkeypatch.chdir(tmp_path)
    rc = cli.main(["review-test", "--", PY, "-c", "print('cli-ok')"])
    out = capsys.readouterr().out
    assert rc == 0 and "cli-ok" in out and "verified:" in out


@needs_sandbox
def test_a_secret_in_the_environment_is_not_seen(tmp_path, monkeypatch):
    monkeypatch.setenv("GRAPHBAN_API_KEY", "gbk_SECRET")
    res = _run("import os,sys\nsys.exit(3 if 'GRAPHBAN_API_KEY' in os.environ else 0)", tmp_path)
    assert res.verified


@needs_sandbox
def test_a_key_file_in_a_home_directory_is_not_readable(tmp_path, monkeypatch):
    home = _outside_tmp("home")
    (home / ".ssh").mkdir(parents=True)
    key = home / ".ssh" / "id_key"
    key.write_text("PRIVATE")
    project = tmp_path / "project"
    project.mkdir()
    monkeypatch.setenv("HOME", str(home))
    try:
        code = (f"import sys\n"
                f"try:\n"
                f"    data=open({str(key)!r}).read()\n"
                f"except OSError:\n"
                f"    sys.exit(0)\n"
                f"sys.exit(3 if data else 0)")
        assert _run(code, project).verified
        assert key.read_text() == "PRIVATE"
    finally:
        shutil.rmtree(home, ignore_errors=True)


def _write_targets(checkout: Path) -> dict[str, Path]:
    name = f"gbfleet-review-test-write-{os.getpid()}"
    return {
        "tmp": Path("/tmp") / name,
        "home": Path.home() / name,
        "runtime": next((path for path in (Path(f"/run/user/{os.getuid()}"), Path("/run"))
                         if path.is_dir()), Path("/run")) / name,
        "shm": Path("/dev/shm") / name,
        "var-tmp": OUTSIDE_TMP / name,
        "checkout": checkout / name,
    }


@needs_sandbox
@pytest.mark.parametrize("where", ["tmp", "home", "runtime", "shm", "var-tmp", "checkout"])
def test_a_write_outside_the_temporary_folder_fails_and_is_not_verified(where, tmp_path):
    target = _write_targets(tmp_path)[where]
    if not target.parent.is_dir():
        pytest.skip(f"this host has no {target.parent}")
    try:
        res = _run(f"open({str(target)!r},'w').write('x')", tmp_path)
        assert not res.verified and res.limit == "write area", res.output
        assert res.statement() == ("not verified: the test failed after meeting the write area "
                                   "limit (limit: write area)")
        assert not target.exists()
    finally:
        target.unlink(missing_ok=True)


@needs_sandbox
def test_a_write_that_the_test_swallows_still_did_not_happen(tmp_path):
    """A test that catches the refusal and exits 0 is the test's own verdict; what this
    asserts is that no folder but the temporary one took the write."""
    targets = [str(path) for path in _write_targets(tmp_path).values() if path.parent.is_dir()]
    code = ("import sys\nwrote=[]\n"
            f"for path in {targets!r}:\n"
            "    try:\n"
            "        open(path,'w').write('x'); wrote.append(path)\n"
            "    except OSError:\n"
            "        pass\n"
            "print('WROTE', wrote)\nsys.exit(3 if wrote else 0)")
    res = _run(code, tmp_path)
    assert res.verified, res.output
    assert "WROTE []" in res.output


@needs_sandbox
def test_writing_to_a_device_still_works(tmp_path):
    assert _run("open('/dev/null','w').write('x')", tmp_path).verified


@needs_sandbox
def test_a_key_file_outside_the_home_folder_is_not_readable(tmp_path):
    """A folder no list names, outside the home folder: it is not hidden, it is never shown."""
    if not (OUTSIDE_TMP.is_dir() and os.access(OUTSIDE_TMP, os.W_OK)):
        pytest.skip("no writable folder outside the home folder and /tmp")
    folder = OUTSIDE_TMP / f"gbfleet-review-test-outside-{os.getpid()}"
    folder.mkdir()
    key = folder / "service.key"
    key.write_text("OUTSIDE-SECRET")
    code = ("import os,sys\n"
            f"folder,key={str(folder)!r},{str(key)!r}\n"
            "try:\n"
            "    print('READ', open(key).read()); sys.exit(3)\n"
            "except OSError:\n"
            "    pass\n"
            "sys.exit(4 if os.path.exists(folder) else 0)")
    try:
        res = _run(code, tmp_path)
        assert res.verified, res.output
        assert "OUTSIDE-SECRET" not in res.output
        assert key.read_text() == "OUTSIDE-SECRET"
    finally:
        shutil.rmtree(folder, ignore_errors=True)


@posix_only
def test_the_linux_command_shows_folders_by_name_and_never_the_whole_root(tmp_path, monkeypatch):
    monkeypatch.setattr(rt.shutil, "which", lambda name: "/usr/bin/bwrap" if name == "bwrap" else None)
    argv = rt._linux_argv(["true"], tmp_path, tmp_path / "t")
    pairs = list(zip(argv, argv[1:], argv[2:]))
    binds = [(src, dest) for flag, src, dest in pairs if flag in ("--ro-bind", "--bind")]
    assert ("/", "/") not in binds
    assert all(dest != "/" and Path(dest) != Path.home() for _, dest in binds)
    # The only writable mount is the temporary folder, and the root and /dev end read-only.
    assert [(s, d) for f, s, d in pairs if f == "--bind"] == [(str(tmp_path / "t"),) * 2]
    tail = argv[argv.index("--bind"):]
    assert tail[3:7] == ["--remount-ro", "/dev", "--remount-ro", "/"]
    # Every empty folder laid over something is made read-only straight away.
    for i, word in enumerate(argv):
        if word == "--tmpfs":
            assert argv[i + 2:i + 4] == ["--remount-ro", argv[i + 1]]


@posix_only
def test_a_run_from_a_folder_that_holds_a_home_folder_is_not_verified(tmp_path, monkeypatch):
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    for project in (home, tmp_path, Path("/")):
        res = rt.run_limited([PY, "-c", "print('ran')"], project)
        assert not res.verified and res.limit == "secrets", project
        assert "ran" not in res.output


@posix_only
def test_an_install_found_in_a_folder_of_scripts_does_not_show_that_folder(tmp_path, monkeypatch):
    home = tmp_path / "home"
    work = home / "work"
    (work / "bin").mkdir(parents=True)
    tool = work / "bin" / "tool"
    tool.write_text("#!/bin/sh\n")
    (work / "secret.key").write_text("K")
    (home / "bin").mkdir()
    (home / "bin" / "tool").write_text("#!/bin/sh\n")
    project = tmp_path / "project"
    project.mkdir()
    monkeypatch.setenv("HOME", str(home))
    shown = {path for _, path in rt.shown_paths(project, [str(tool)])}
    assert tool in shown and work not in shown and home not in shown
    shown = {path for _, path in rt.shown_paths(project, [str(home / "bin" / "tool")])}
    assert home not in shown and home / "bin" not in shown


@needs_sandbox
def test_a_write_inside_the_temporary_folder_is_allowed(tmp_path):
    assert _run("import os\nopen(os.path.join(os.environ['TMPDIR'],'x'),'w').write('1')",
                tmp_path).verified


#: Exits 0 only when `DATABASE_URL` is a SQLite file in the temporary folder that takes a table.
_USES_THE_DATABASE = (
    "import os,sqlite3,sys\n"
    "url=os.environ.get('DATABASE_URL','')\n"
    "print(url)\n"
    "tmpdir=os.environ['TMPDIR']\n"
    "path=url[len('sqlite:///'):] if url.startswith('sqlite:///') else ''\n"
    "ok=(url.startswith('sqlite:///') and path.startswith(tmpdir) "
    "and 'secret-host' not in url and os.path.isfile(path))\n"
    "if ok:\n"
    "    sqlite3.connect(path).execute('create table t(x)')\n"
    "sys.exit(0 if ok else 3)"
)


@needs_sandbox
def test_the_run_gets_only_a_temporary_database(tmp_path, monkeypatch):
    monkeypatch.setenv("DATABASE_URL", "postgresql://secret-host/prod")
    res = _run(_USES_THE_DATABASE, tmp_path)
    assert res.verified, res.output
    assert "postgresql://secret-host/prod" not in res.output
    assert "sqlite:///" in res.output


def test_scrubbed_env_creates_a_temporary_database_and_drops_the_host_url(tmp_path, monkeypatch):
    monkeypatch.setenv("DATABASE_URL", "postgresql://secret-host/prod")
    env = rt._scrubbed_env(tmp_path)
    assert env["DATABASE_URL"] == rt._database_url(tmp_path)
    assert (tmp_path / "review.db").is_file()
    assert "postgresql://secret-host/prod" not in env.values()
    assert "GRAPHBAN_API_KEY" not in env


@needs_sandbox
def test_a_test_past_its_limit_is_stopped_with_what_it_started(tmp_path):
    marker = f"gbfleet-review-test-sleeper-{os.getpid()}"
    code = ("import subprocess,sys,time\n"
            f"p=subprocess.Popen([sys.executable,'-c','import time;time.sleep(60)  # {marker}'])\n"
            "time.sleep(60)")
    started = time.monotonic()
    try:
        res = _run(code, tmp_path, timeout=1.5)
        elapsed = time.monotonic() - started
        assert not res.verified and res.limit.startswith("time") and "1.5" in res.reason
        assert elapsed < 15, f"the run waited {elapsed:.1f}s instead of stopping the sleeper"
        leftover = _pids_named(marker)
        assert leftover == [], f"children still running after the time limit: {leftover}"
    finally:
        for pid in _pids_named(marker):
            try:
                os.kill(pid, 9)
            except OSError:
                pass


def _cannot_open(path: Path) -> str:
    return (
        "import sys\n"
        "try:\n"
        f"    data=open({str(path)!r},'rb').read()\n"
        "except OSError:\n"
        "    sys.exit(0)\n"
        "sys.exit(3 if data is not None else 0)"
    )


def _home_probe(name: str) -> Path:
    path = Path.home() / f"gbfleet-review-test-{name}-{os.getpid()}"
    if str(path.resolve()).startswith("/tmp/") or str(path.resolve()) == "/tmp":
        raise RuntimeError(f"{path} is under /tmp, so the sandbox would hide it for the wrong reason")
    return path


@needs_sandbox
def test_an_unknown_file_in_the_home_folder_is_not_readable(tmp_path):
    probe = _home_probe("unknown-name")
    probe.write_text("HOME-SECRET")
    try:
        assert _run(_cannot_open(probe), tmp_path).verified
        assert probe.read_text() == "HOME-SECRET"
    finally:
        probe.unlink(missing_ok=True)


@needs_sandbox
def test_a_file_in_an_unlisted_home_folder_is_not_readable(tmp_path):
    folder = _home_probe("unlisted-folder")
    folder.mkdir()
    probe = folder / "secret"
    probe.write_text("UNLISTED")
    try:
        assert _run(_cannot_open(probe), tmp_path).verified
        assert probe.read_text() == "UNLISTED"
    finally:
        shutil.rmtree(folder, ignore_errors=True)


@needs_sandbox
def test_a_dotenv_in_the_project_is_not_readable(tmp_path):
    env = tmp_path / ".env"
    env.write_text("DOTENV-SECRET")
    assert _run(_cannot_open(env), tmp_path).verified
    assert env.read_text() == "DOTENV-SECRET"


@needs_sandbox
def test_the_watcher_state_folder_is_not_readable(tmp_path):
    folder = rt.watcher_state() / "watchers"
    folder.mkdir(parents=True, exist_ok=True)
    probe = folder / f"gbfleet-review-test-state-{os.getpid()}"
    probe.write_text("WATCHER-STATE")
    try:
        assert _run(_cannot_open(probe), tmp_path).verified
        assert probe.read_text() == "WATCHER-STATE"
    finally:
        probe.unlink(missing_ok=True)


def _unix_server(path: Path) -> socket.socket:
    if path.exists():
        path.unlink()
    srv = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    srv.bind(str(path))
    srv.listen(1)
    return srv


def _cannot_connect(path: Path) -> str:
    return (
        "import socket,sys\n"
        "s=socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)\n"
        "s.settimeout(2)\n"
        "try:\n"
        f"    s.connect({str(path)!r})\n"
        "except OSError:\n"
        "    sys.exit(0)\n"
        "sys.exit(3)"
    )


def _runtime_dir() -> Path:
    candidates = []
    raw = os.environ.get("XDG_RUNTIME_DIR")
    if raw:
        candidates.append(Path(raw))
    candidates.extend([
        Path(f"/run/user/{os.getuid()}"),
        Path("/run"),
        Path("/var/run"),
        Path("/private/var/run"),
    ])
    for path in candidates:
        if path.is_dir() and os.access(path, os.W_OK):
            return path
    raise RuntimeError("no writable runtime folder")


@needs_sandbox
def test_a_socket_in_a_runtime_folder_cannot_be_reached(tmp_path):
    sock = _runtime_dir() / f"gbfleet-review-test-{os.getpid()}.sock"
    srv = _unix_server(sock)
    try:
        assert _run(_cannot_connect(sock), tmp_path).verified
    finally:
        srv.close()
        sock.unlink(missing_ok=True)


@needs_sandbox
def test_a_socket_in_the_home_folder_cannot_be_reached(tmp_path):
    sock = _home_probe("home-socket")
    srv = _unix_server(sock)
    try:
        assert _run(_cannot_connect(sock), tmp_path).verified
    finally:
        srv.close()
        sock.unlink(missing_ok=True)


@needs_sandbox
def test_a_child_in_its_own_session_is_stopped_at_the_limit(tmp_path):
    marker = f"gbfleet-review-test-setsid-{os.getpid()}"
    code = (
        "import subprocess,sys,time\n"
        "subprocess.Popen([sys.executable,'-c',"
        f"'import time;time.sleep(15)  # {marker}'], start_new_session=True)\n"
        "time.sleep(15)"
    )
    started = time.monotonic()
    try:
        res = _run(code, tmp_path, timeout=3)
        elapsed = time.monotonic() - started
        assert not res.verified and res.limit.startswith("time") and "3" in res.reason
        assert elapsed < 8, f"the run waited {elapsed:.1f}s after a 3s limit"
        leftover = _pids_named(marker)
        assert leftover == [], f"session child still running after the time limit: {leftover}"
    finally:
        for pid in _pids_named(marker):
            try:
                os.kill(pid, 9)
            except OSError:
                pass


def _without_a_sandbox(monkeypatch):
    """The Mac path has no process namespace. Run the command as it is, so stopping what it
    started rests on `_Started` alone."""
    monkeypatch.setattr(rt, "limited_argv", lambda argv, project, tmp, platform=None: (list(argv), ""))


def _kill_named(marker: str) -> None:
    for pid in _pids_named(marker):
        try:
            os.kill(pid, 9)
        except OSError:
            pass


def _double_fork(marker: str, *, leave: str, middle_sleeps: float, clear_env: bool) -> str:
    """The test forks a middle process, which starts a sleeper and exits. The middle process
    and the sleeper each leave: `setsid()` for a session of their own, `setpgid(0, 0)` for a
    process group of their own inside the test's session."""
    env = "{}" if clear_env else "dict(os.environ)"
    setsid = f"os.{leave}"
    return (
        "import os,sys,time\n"
        "if os.fork() == 0:\n"
        f"    {setsid}\n"
        "    if os.fork() == 0:\n"
        f"        {setsid}\n"
        "        os.execve(sys.executable, [sys.executable, '-c', "
        f"'import time;time.sleep(30)  # {marker}'], {env})\n"
        f"    time.sleep({middle_sleeps})\n"
        "    os._exit(0)\n"
        "time.sleep(30)"
    )


#: Each way a child is known to be the run's own, with a child only that way finds.
_ORPHANS = {
    # Its parent exits at once and it is in a session of its own: no look ever sees a parent
    # link or a shared session. Its environment names the run's temporary folder.
    "environment": dict(leave="setsid()", middle_sleeps=0, clear_env=False),
    # No environment and a session of its own, and its parent is gone by the limit: it is
    # known only because the parent link was seen while the parent still ran.
    "parent-link": dict(leave="setsid()", middle_sleeps=2, clear_env=True),
    # No environment, its parent exits at once, and it left the test's process group, so a
    # kill of that group misses it. It is still in the test's session.
    "session": dict(leave="setpgid(0, 0)", middle_sleeps=0, clear_env=True),
}


@posix_only
@pytest.mark.parametrize("found_by", sorted(_ORPHANS))
def test_a_child_whose_parent_exited_is_stopped_without_a_process_namespace(
        found_by, tmp_path, monkeypatch):
    """A double fork where the middle process exits, run with no process namespace: at the
    limit the sleeper is under nobody, and it is stopped all the same."""
    _without_a_sandbox(monkeypatch)
    marker = f"gbfleet-review-test-orphan-{found_by}-{os.getpid()}"
    try:
        res = _run(_double_fork(marker, **_ORPHANS[found_by]), tmp_path, timeout=4)
        assert not res.verified and res.limit.startswith("time")
        assert _pids_named(marker) == [], "the orphaned child outlived the time limit"
    finally:
        _kill_named(marker)


@posix_only
def test_what_a_finished_test_left_running_is_stopped(tmp_path, monkeypatch):
    _without_a_sandbox(monkeypatch)
    marker = f"gbfleet-review-test-left-{os.getpid()}"
    code = ("import os,subprocess,sys\n"
            "subprocess.Popen([sys.executable,'-c',"
            f"'import time;time.sleep(30)  # {marker}'], start_new_session=True,\n"
            "                 stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)\n")
    try:
        res = _run(code, tmp_path, timeout=20)
        assert res.verified, res.output
        assert _pids_named(marker) == [], "a process outlived the test that started it"
    finally:
        _kill_named(marker)


#: Prints, starts a sleeper in a session of its own that holds the test's output, and ends.
def _leaves_a_process_holding_the_output(marker: str) -> str:
    return ("import subprocess,sys\n"
            "subprocess.Popen([sys.executable,'-c',"
            f"'import time;time.sleep(30)  # {marker}'], start_new_session=True)\n"
            "print('test-done', flush=True)\n")


@posix_only
def test_a_finished_test_does_not_wait_for_what_it_left_running(tmp_path, monkeypatch):
    """The sleeper holds the output open for 30 seconds. The test itself ended at once, so the
    run ends at once, is verified, and is not taken for one that ran past its 20 seconds."""
    _without_a_sandbox(monkeypatch)
    marker = f"gbfleet-review-test-holds-output-{os.getpid()}"
    began = time.monotonic()
    try:
        res = _run(_leaves_a_process_holding_the_output(marker), tmp_path, timeout=20)
        elapsed = time.monotonic() - began
        assert res.verified and "test-done" in res.output, res.statement()
        assert elapsed < 10, f"the run waited {elapsed:.1f}s for a process the test left"
        assert _pids_named(marker) == [], "a process outlived the test that started it"
    finally:
        _kill_named(marker)


@posix_only
def test_a_test_stopped_for_time_returns_what_it_had_printed(tmp_path, monkeypatch, capsys):
    _without_a_sandbox(monkeypatch)
    code = "import time\nprint('printed-before-the-limit', flush=True)\ntime.sleep(30)"
    res = _run(code, tmp_path, timeout=1.5)
    assert not res.verified and res.limit.startswith("time")
    assert "printed-before-the-limit" in res.output
    # The command line prints it above the statement.
    monkeypatch.chdir(tmp_path)
    assert cli.main(["review-test", "--timeout", "1.5", "--", PY, "-c", code]) == 1
    out = capsys.readouterr().out
    assert out.index("printed-before-the-limit") < out.index("not verified: the test ran past")


@posix_only
def test_output_is_read_while_the_test_runs_and_only_its_end_is_kept(tmp_path, monkeypatch):
    """More than a pipe holds: a test that prints this much is not held up, and is not kept whole."""
    _without_a_sandbox(monkeypatch)
    res = _run("import sys\nsys.stdout.write('x' * 1_000_000)\nprint('the-end')", tmp_path,
               timeout=20)
    assert res.verified and res.output.endswith("the-end\n") and len(res.output) <= 4000


@posix_only
def test_a_reused_pid_is_not_taken_for_one_the_run_started(monkeypatch):
    rows = {500: rt._Row(1, 500, 500, "t1", False, False)}
    monkeypatch.setattr(rt, "_process_table", lambda marker="", skip=None: dict(rows))
    started = rt._Started(500, "/tmp/review-test-x")
    started._halt.set()
    assert started.scan() == [500]
    rows[500] = rt._Row(1, 500, 500, "t2", False, False)  # same pid, another process
    assert started.scan() == []
    # This process and its own group are never collected, whatever the table says.
    rows[os.getpid()] = rt._Row(500, os.getpgid(0), os.getsid(0), "t3", False, True)
    assert os.getpid() not in started.scan()


@posix_only
def test_the_mac_process_listing_fills_in_the_session(monkeypatch):
    line = f"{os.getpid()} {os.getppid()} {os.getpgid(0)} S    Sat Jan  2 10:00:00 2027 python3\n"
    seen = []

    def fake_run(argv, **kw):
        seen.append(argv)
        return subprocess.CompletedProcess(argv, 1 if "-axEww" in argv else 0, line, "")
    monkeypatch.setattr(rt.subprocess, "run", fake_run)
    table = rt._ps_table("")
    # A `ps` that refuses `-E` is asked again without it, and still gives the parent links.
    assert [argv[1] for argv in seen] == ["-axEww", "-axww"]
    assert table[os.getpid()].sid == os.getsid(0) and table[os.getpid()].ppid == os.getppid()


def test_the_mac_process_listing_is_read_with_its_environment():
    out = (
        "  501     1   501 S    Sat Jan  2 10:00:00 2027 /usr/bin/python3 -c x TMPDIR=/t/review-test-a\n"
        "  502   501   501 Z    Sat Jan  2 10:00:01 2027 (python3)\n"
        "  503     1   503 Ss   Sat Jan  2 09:00:00 2027 /sbin/launchd\n"
        "garbage\n")
    table = rt._parse_ps(out, "/t/review-test-a")
    assert set(table) == {501, 502, 503}
    assert table[501].marked and table[501].start == "Sat Jan 2 10:00:00 2027"
    assert table[502].dead and table[502].ppid == 501
    assert not table[503].marked and table[503].pgid == 503


@posix_only
def test_the_cli_timeout_stops_a_test_at_that_limit(tmp_path, monkeypatch, capsys):
    """`--timeout` through the real command line: `parse_args` runs before `review_test.main`."""
    _without_a_sandbox(monkeypatch)
    monkeypatch.chdir(tmp_path)
    started = time.monotonic()
    rc = cli.main(["review-test", "--timeout", "1", "--", PY, "-c", "import time;time.sleep(30)"])
    out = capsys.readouterr().out
    assert rc == 1 and time.monotonic() - started < 15
    assert "not verified: the test ran past 1 seconds and was stopped (limit: time (1 seconds))" in out


def test_the_cli_timeout_can_shorten_the_five_minutes_and_never_lengthen_them(monkeypatch, capsys):
    assert rt.time_limit(None) == 300 and rt.time_limit(2) == 2 and rt.time_limit(3600) == 300
    assert rt.time_limit(float("inf")) == 300 and rt.time_limit(float("nan")) == 300
    seen = {}
    monkeypatch.setattr(rt, "run_limited",
                        lambda argv, project, timeout: seen.update(argv=argv, timeout=timeout)
                        or rt.Result(rt.VERIFIED, returncode=0))
    assert cli.main(["review-test", "--timeout=3600", "--", "pytest", "--timeout", "5"]) == 0
    assert seen == {"argv": ["pytest", "--timeout", "5"], "timeout": 300}
    seen.clear()
    for bad in ("0", "-5", "nan"):
        assert cli.main(["review-test", f"--timeout={bad}", "--", "true"]) == 1
        assert "not verified" in capsys.readouterr().out
    assert seen == {}, "a refused --timeout still ran the command"


def test_a_refusal_that_could_be_either_limit_names_both():
    res = rt._classify(1, "PermissionError: [Errno 1] Operation not permitted")
    assert not res.verified and res.limit == "network or write area"
    assert rt._classify(1, "OSError: [Errno 30] Read-only file system").limit == "write area"
    assert rt._classify(1, "ConnectionRefusedError: [Errno 111] Connection refused").limit == "network"


def test_macos_profile_allows_reads_by_name_only(tmp_path, monkeypatch):
    """A folder outside the home folder that no list names is in no allow rule, and Homebrew's
    prefix is not shown whole (its `var` and `etc` hold databases and service configs)."""
    outside = tmp_path / "mounted-drive"
    outside.mkdir()
    (outside / "service.key").write_text("K")
    project = tmp_path / "project"
    project.mkdir()
    prof = rt._mac_profile(project, tmp_path / "t")
    assert _q(outside)[1:-1] not in prof and f"(subpath {_q(project)})" in prof
    assert '(subpath "/System")' in prof and '(subpath "/usr/lib")' in prof
    for whole in ("/usr", "/usr/local", "/opt/homebrew", "/Library", "/private/etc", "/private/var"):
        assert f'(subpath "{whole}")' not in prof
    assert '(subpath "/opt/homebrew/Cellar")' in prof
    # The denies of hidden files come after the allows, so they win.
    assert prof.index("(allow file-read* ") < prof.index(_q(rt.watcher_state()))


def test_macos_profile_hides_home_files_and_runtime_sockets(tmp_path):
    env = tmp_path / ".env"
    env.write_text("SECRET=1")
    prof = rt._mac_profile(tmp_path, tmp_path / "t")
    assert "(deny file-read*)" in prof
    assert f"(subpath {_q(Path.home())})" not in prof
    assert _q(tmp_path) in prof and f"(deny file-read* (literal {_q(env)}))" in prof
    assert _q(rt.watcher_state()) in prof
    assert "/var/run" in prof and "/private/var/run" in prof
    assert "unix-socket" in prof


def test_macos_profile_denies_system_services_and_jobs(tmp_path):
    """Lookups of a service by name are denied whole, then allowed for the listed names only,
    and starting a job through the system is denied."""
    prof = rt._mac_profile(tmp_path, tmp_path / "t")
    allowed = " ".join(f'(global-name "{name}")' for name in rt.MAC_SERVICES)
    assert f"(deny mach-lookup)(allow mach-lookup {allowed})" in prof
    assert prof.count("mach-lookup") == 2 and "(deny job-creation)" in prof
    assert rt.MAC_SERVICES == ("com.apple.system.opendirectoryd.libinfo",)
    # Nothing that holds stored passwords or starts programs is among the names.
    for word in ("security", "keychain", "launch", "lsd", "smd", "appleevents"):
        assert word not in " ".join(rt.MAC_SERVICES).lower()


# --- The Mac sandbox itself. Run on a Mac; skipped everywhere else. ---


@mac_only
def test_on_a_mac_python_starts_and_uses_the_temporary_database(tmp_path, monkeypatch):
    monkeypatch.setenv("DATABASE_URL", "postgresql://secret-host/prod")
    res = _run(_USES_THE_DATABASE, tmp_path)
    assert res.verified, res.statement() + "\n" + res.output
    assert "sqlite:///" in res.output and "secret-host" not in res.output


@mac_only
def test_on_a_mac_node_starts(tmp_path):
    node = shutil.which("node")
    if not node:
        pytest.skip("node is not installed")
    res = rt.run_limited([node, "-e", "console.log('node-ok')"], tmp_path)
    assert res.verified and "node-ok" in res.output, res.statement() + "\n" + res.output


@mac_only
def test_on_a_mac_a_network_connection_is_stopped(tmp_path):
    srv = socket.socket()
    srv.bind(("127.0.0.1", 0))
    srv.listen(1)
    try:
        code = ("import socket\ns=socket.socket()\ns.settimeout(3)\n"
                f"s.connect(('127.0.0.1',{srv.getsockname()[1]}))")
        res = _run(code, tmp_path)
        assert not res.verified and "network" in res.limit, res.statement() + "\n" + res.output
    finally:
        srv.close()


@mac_only
def test_on_a_mac_a_local_socket_cannot_be_reached(tmp_path):
    sock = _home_probe("mac-socket")
    srv = _unix_server(sock)
    try:
        res = _run(_cannot_connect(sock), tmp_path)
        assert res.verified, res.statement() + "\n" + res.output
    finally:
        srv.close()
        sock.unlink(missing_ok=True)


@mac_only
def test_on_a_mac_a_secret_in_the_environment_is_not_seen(tmp_path, monkeypatch):
    monkeypatch.setenv("GRAPHBAN_API_KEY", "gbk_SECRET")
    res = _run("import os,sys\nsys.exit(3 if 'GRAPHBAN_API_KEY' in os.environ else 0)", tmp_path)
    assert res.verified, res.statement() + "\n" + res.output


@mac_only
@pytest.mark.parametrize("where", ["home", "project-dotenv", "watcher-state"])
def test_on_a_mac_a_secret_file_is_not_readable(where, tmp_path):
    if where == "home":
        probe = _home_probe("mac-key")
    elif where == "project-dotenv":
        probe = tmp_path / ".env"
    else:
        probe = rt.watcher_state() / "watchers" / f"gbfleet-review-test-mac-{os.getpid()}"
        probe.parent.mkdir(parents=True, exist_ok=True)
    probe.write_text("MAC-SECRET")
    try:
        res = _run(_cannot_open(probe), tmp_path)
        assert res.verified, res.statement() + "\n" + res.output
        assert probe.read_text() == "MAC-SECRET"
    finally:
        probe.unlink(missing_ok=True)


@mac_only
@pytest.mark.parametrize("where", ["home", "tmp", "checkout"])
def test_on_a_mac_a_write_outside_the_temporary_folder_fails(where, tmp_path):
    name = f"gbfleet-review-test-mac-write-{os.getpid()}"
    target = {"home": Path.home(), "tmp": Path("/tmp"), "checkout": tmp_path}[where] / name
    try:
        res = _run(f"open({str(target)!r},'w').write('x')", tmp_path)
        assert not res.verified and "write area" in res.limit, res.statement() + "\n" + res.output
        assert not target.exists()
    finally:
        target.unlink(missing_ok=True)


@mac_only
def test_on_a_mac_a_write_inside_the_temporary_folder_is_allowed(tmp_path):
    res = _run("import os\nopen(os.path.join(os.environ['TMPDIR'],'x'),'w').write('1')", tmp_path)
    assert res.verified, res.statement() + "\n" + res.output


@mac_only
def test_on_a_mac_a_test_past_its_limit_is_stopped_with_what_it_started(tmp_path):
    marker = f"gbfleet-review-test-mac-sleeper-{os.getpid()}"
    code = ("import subprocess,sys,time\n"
            "subprocess.Popen([sys.executable,'-c',"
            f"'import time;time.sleep(30)  # {marker}'], start_new_session=True)\n"
            "print('printed-before-the-limit', flush=True)\n"
            "time.sleep(30)")
    began = time.monotonic()
    try:
        res = _run(code, tmp_path, timeout=2)
        elapsed = time.monotonic() - began
        assert not res.verified and res.limit.startswith("time"), res.statement()
        assert "printed-before-the-limit" in res.output
        assert elapsed < 12, f"the run waited {elapsed:.1f}s after a 2s limit"
        assert _pids_named(marker) == [], "a process outlived the time limit"
    finally:
        _kill_named(marker)


@mac_only
def test_on_a_mac_a_finished_test_does_not_wait_for_what_it_left_running(tmp_path):
    marker = f"gbfleet-review-test-mac-holds-output-{os.getpid()}"
    began = time.monotonic()
    try:
        res = _run(_leaves_a_process_holding_the_output(marker), tmp_path, timeout=20)
        elapsed = time.monotonic() - began
        assert res.verified and "test-done" in res.output, res.statement() + "\n" + res.output
        assert elapsed < 10, f"the run waited {elapsed:.1f}s for a process the test left"
        assert _pids_named(marker) == [], "a process outlived the test that started it"
    finally:
        _kill_named(marker)


#: Asks the system for each named service, as any Mac program does, and prints the answer:
#: 0 when the service was handed over.
_LOOK_UP = (
    "import ctypes,sys\n"
    "lib=ctypes.CDLL(None)\n"
    "lib.bootstrap_look_up.argtypes=[ctypes.c_uint,ctypes.c_char_p,ctypes.POINTER(ctypes.c_uint)]\n"
    "lib.bootstrap_look_up.restype=ctypes.c_int\n"
    "here=ctypes.c_uint.in_dll(lib,'bootstrap_port')\n"
    "for name in sys.argv[1:]:\n"
    "    port=ctypes.c_uint(0)\n"
    "    print('LOOKUP',name,lib.bootstrap_look_up(here,name.encode(),ctypes.byref(port)))\n"
)

#: Services a test must not reach: stored passwords, starting and opening programs, and two
#: that every Mac program can otherwise reach.
_OTHER_SERVICES = (
    "com.apple.securityd.xpc", "com.apple.SecurityServer",
    "com.apple.coreservices.launchservicesd", "com.apple.xpc.smd",
    "com.apple.system.notification_center", "com.apple.cfprefsd.daemon",
)


def _answers(out: str, word: str) -> dict[str, int]:
    rows = (line.split() for line in out.splitlines())
    return {row[1]: int(row[2]) for row in rows if len(row) >= 3 and row[0] == word}


@mac_only
def test_on_a_mac_a_system_service_cannot_be_looked_up(tmp_path):
    names = [*rt.MAC_SERVICES, *_OTHER_SERVICES]
    # Outside the sandbox first: a name this Mac does not have proves nothing when refused.
    outside = _answers(subprocess.check_output([PY, "-c", _LOOK_UP, *names], text=True), "LOOKUP")
    reachable = [name for name in _OTHER_SERVICES if outside.get(name) == 0]
    assert reachable, f"none of the services to test with is on this Mac: {outside}"
    res = rt.run_limited([PY, "-c", _LOOK_UP, *names], tmp_path)
    assert res.verified, res.statement() + "\n" + res.output
    inside = _answers(res.output, "LOOKUP")
    assert [name for name in reachable if inside[name] == 0] == [], inside
    assert [name for name in rt.MAC_SERVICES if inside[name] != 0] == [], inside


@mac_only
def test_on_a_mac_a_job_cannot_be_started_through_the_system(tmp_path):
    """The test asks the system to start a job in two ways. Neither job exists afterwards,
    and the file each would have made is not there."""
    labels = [f"gbfleet-review-test-job-{kind}-{os.getpid()}" for kind in ("submit", "plist")]
    ran = tmp_path / "job-ran"
    plist = ('<?xml version="1.0" encoding="UTF-8"?><plist version="1.0"><dict>'
             f"<key>Label</key><string>{labels[1]}</string>"
             "<key>ProgramArguments</key><array><string>/usr/bin/touch</string>"
             f"<string>{ran}</string></array>"
             "<key>RunAtLoad</key><true/></dict></plist>")
    code = (
        "import os,subprocess\n"
        "path=os.path.join(os.environ['TMPDIR'],'job.plist')\n"
        f"open(path,'w').write({plist!r})\n"
        f"for argv in (['submit','-l',{labels[0]!r},'--','/usr/bin/touch',{str(ran)!r}],\n"
        "             ['bootstrap','user/%d' % os.getuid(),path]):\n"
        "    got=subprocess.run(['/bin/launchctl',*argv],capture_output=True,text=True)\n"
        "    print('JOB',argv[0],got.returncode,(got.stdout+got.stderr).strip())\n"
    )
    try:
        res = _run(code, tmp_path)
        assert res.verified and set(_answers(res.output, "JOB")) == {"submit", "bootstrap"}, (
            res.statement() + "\n" + res.output)
        time.sleep(2)  # a job that was started has run by now
        assert not ran.exists(), res.output
        for label in labels:
            listed = subprocess.run(["/bin/launchctl", "list", label], capture_output=True)
            assert listed.returncode != 0, f"{label} was started: {res.output}"
    finally:
        for label in labels:
            subprocess.run(["/bin/launchctl", "remove", label], capture_output=True)


def test_the_time_limit_is_five_minutes():
    assert rt.TIME_LIMIT == 300


def test_a_hit_limit_is_recorded_as_not_verified_and_names_it():
    res = rt.Result(rt.NOT_VERIFIED, "network", "the test failed after meeting the network limit")
    assert res.statement() == ("not verified: the test failed after meeting the network limit "
                               "(limit: network)")
    assert not res.verified


def test_the_reviewer_prompt_names_the_command_and_not_the_project_controls():
    prompt = watcher.spec_review_prompt("s", "1", "/seat")
    assert "gbfleet review-test" in prompt and "nothing else" in prompt.lower()
    assert "not verified" in prompt
    assert "controls the project chose" not in prompt


def test_the_skill_agrees_with_the_prompt():
    text = (Path(__file__).resolve().parents[2] / ".claude/skills/graphban-spec-review/SKILL.md"
            ).read_text()
    assert "gbfleet review-test" in text and "controls the project chose" not in text
