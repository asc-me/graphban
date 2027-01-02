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
    argv, _ = rt.limited_argv(["true"], Path.cwd(), Path("/tmp"))
    return bool(argv) and not rt._probe(argv, None)


needs_sandbox = pytest.mark.skipif(
    not _sandbox_ready(),
    reason="no working sandbox on this host")
PY = sys.executable
#: pytest's tmp and the sandbox `--tmpfs /tmp` both live under /tmp, so a limit test that
#: must survive emptying SECRET_DIRS or binding `/` read-write cannot put its probe there.
OUTSIDE_TMP = Path("/var/tmp")


def _run(code, tmp_path, **kw):
    return rt.run_limited([PY, "-c", code], tmp_path, **kw)


def _outside_tmp(name: str) -> Path:
    """A writable directory that `--tmpfs /tmp` does not hide and the project rebind does not cover."""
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
    home = str(Path.home())
    assert "(deny network*)" in prof and "(deny file-write*)" in prof
    assert str(tmp_path / "t") in prof
    assert f'(deny file-read* (subpath "{home}"))' in prof
    assert str(tmp_path) in prof
    assert str(env) in prof and str(seat) in prof and str(mcp / "mcp.json") in prof
    assert str(rt.watcher_state()) in prof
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


@needs_sandbox
def test_a_write_outside_the_temporary_folder_is_stopped(tmp_path):
    target = _outside_tmp("write")
    try:
        res = _run(f"open({str(target)!r},'w').write('x')", tmp_path)
        assert not res.verified and res.limit == "write area"
        assert not target.exists()
    finally:
        if target.exists():
            target.unlink()


@needs_sandbox
def test_a_write_inside_the_temporary_folder_is_allowed(tmp_path):
    assert _run("import os\nopen(os.path.join(os.environ['TMPDIR'],'x'),'w').write('1')",
                tmp_path).verified


@needs_sandbox
def test_the_run_gets_only_a_temporary_database(tmp_path, monkeypatch):
    monkeypatch.setenv("DATABASE_URL", "postgresql://secret-host/prod")
    code = (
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
    res = _run(code, tmp_path)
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


def test_macos_profile_hides_home_files_and_runtime_sockets(tmp_path):
    env = tmp_path / ".env"
    env.write_text("SECRET=1")
    prof = rt._mac_profile(tmp_path, tmp_path / "t")
    home = str(Path.home())
    assert f'(deny file-read* (subpath "{home}"))' in prof
    assert str(tmp_path) in prof and str(env) in prof
    assert str(rt.watcher_state()) in prof
    assert "/var/run" in prof and "/private/var/run" in prof
    assert "unix-socket" in prof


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
