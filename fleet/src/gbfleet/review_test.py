"""`gbfleet review-test`: the one way a security reviewer runs the project's own code (GRPH-3797,
GRPH-P165 "The reviewer").

A local test gets a temporary database and nothing else: no network, no local socket, no key,
no password and no other secret, a write area that is its own temporary folder, and 5 minutes.
Reads are an allowlist: the project checkout, the Python and Node installs the test runs on,
and package caches. The rest of the home folder is hidden, and so are `.env` files in the
checkout, the reviewer's seat file and MCP config, and the watcher's state. A limit this host
cannot apply means the test does not run; a limit the test hit means it was stopped. Either way
the result is `not verified` and names the limit, never a pass.

Sabotage: add `--share-net` after `--unshare-all` and `test_a_network_connection_is_stopped`
fails; drop the `env` scrub in `run_limited` and `test_a_secret_in_the_environment_is_not_seen`
fails; skip hiding the home folder and `test_an_unknown_file_in_the_home_folder_is_not_readable`
fails; leave `.env` visible and `test_a_dotenv_in_the_project_is_not_readable` fails; leave
runtime folders visible and `test_a_socket_in_a_runtime_folder_cannot_be_reached` fails;
bind the whole of `/` read-write and `test_a_write_outside_the_temporary_folder_is_stopped`
fails; drop the descendant kill and `test_a_child_in_its_own_session_is_stopped_at_the_limit`
fails; leave `DATABASE_URL` unset and `test_the_run_gets_only_a_temporary_database` fails;
drop the review-test `REMAINDER` argument and `test_the_cli_runs_the_command_after_dashdash`
fails.
"""
from __future__ import annotations

import os
import shutil
import signal
import sqlite3
import subprocess
import sys
import tempfile
from dataclasses import dataclass, field
from pathlib import Path

from gbfleet.worktree import SEAT_FILES

#: The whole time one local test has.
TIME_LIMIT = 5 * 60

VERIFIED = "verified"
NOT_VERIFIED = "not verified"

#: The only environment names a test is given. Nothing that looks like a key or password is
#: ever passed, and the allowlist is the rule rather than a denylist of secret-looking names.
SAFE_ENV = ("PATH", "LANG", "LC_ALL", "TERM", "TZ")

#: Package caches a test may still read when they sit under the hidden home folder.
PACKAGE_CACHES = (
    ".cache/pip", ".cache/uv", ".cache/pnpm", ".cache/yarn",
    ".npm", ".local/share/pnpm", ".pnpm-store",
)

#: Runtime folders that hold local sockets on Linux and macOS.
RUNTIME_DIRS = ("/run", "/var/run", "/private/var/run")

_CACHE_ENV = ("PIP_CACHE_DIR", "UV_CACHE_DIR", "npm_config_cache", "PNPM_STORE_PATH")
_SKIP_WALK = {".git", "node_modules", "__pycache__"}


@dataclass
class Result:
    status: str  # VERIFIED | NOT_VERIFIED
    limit: str = ""  # the limit hit, or the one that could not be applied
    reason: str = ""
    returncode: int | None = None
    output: str = ""
    limits: list[str] = field(default_factory=list)

    @property
    def verified(self) -> bool:
        return self.status == VERIFIED

    def statement(self) -> str:
        """The line a review records for the test."""
        if self.verified:
            return f"verified: the test ran within its limits and exited {self.returncode}"
        return f"not verified: {self.reason} (limit: {self.limit})"


def _exists(path: Path) -> bool:
    try:
        return path.exists()
    except OSError:
        return False


def _resolve(path: Path) -> Path | None:
    try:
        return path.resolve()
    except OSError:
        return None


def _is_under(path: Path, root: Path) -> bool:
    try:
        path.resolve().relative_to(root.resolve())
        return True
    except (ValueError, OSError):
        return False


def watcher_state() -> Path:
    """Where the watcher keeps seat files, MCP configs and other state."""
    return Path.home() / ".config" / "gbfleet"


def _homes() -> list[Path]:
    homes: list[Path] = []
    for raw in (Path.home(), Path("/root")):
        home = _resolve(raw)
        if home is None or not _exists(home) or home in homes:
            continue
        homes.append(home)
    return homes


def _add_existing(paths: list[Path], raw: str | Path | None) -> None:
    if not raw:
        return
    given = Path(raw)
    # Keep the path as named: a venv python is often a symlink whose unresolved
    # prefix is a different directory from the resolved interpreter.
    for path in (given, _resolve(given)):
        if path is None or not _exists(path) or path in paths:
            continue
        paths.append(path)


#: Home folders that hold more than one install. Rebinding them would reopen the home.
_WIDE_PREFIXES = frozenset({".local", ".cache", "local"})


def _dedicated_prefix(prefix: Path) -> bool:
    home = Path.home()
    resolved_home = _resolve(home) or home
    resolved = _resolve(prefix) or prefix
    if prefix == home or resolved == resolved_home:
        return False
    return prefix.name not in _WIDE_PREFIXES and resolved.name not in _WIDE_PREFIXES


def _add_install(paths: list[Path], found: str | None) -> None:
    if not found:
        return
    given = Path(found)
    _add_existing(paths, given)
    bind = given if given.is_dir() else given.parent
    if bind.name == "bin" and _dedicated_prefix(bind.parent):
        _add_existing(paths, bind)
        _add_existing(paths, bind.parent)
    elif given.is_dir():
        _add_existing(paths, given)
    try:
        if given.is_symlink():
            target = Path(os.readlink(given))
            if not target.is_absolute():
                target = given.parent / target
            _add_install(paths, str(target))
    except OSError:
        pass
    real = _resolve(given)
    if real is None or real == given:
        return
    _add_existing(paths, real)
    real_bind = real if real.is_dir() else real.parent
    if real_bind.name == "bin" and _dedicated_prefix(real_bind.parent):
        _add_existing(paths, real_bind)
        _add_existing(paths, real_bind.parent)
    elif real.is_dir():
        _add_existing(paths, real)


def readable_paths(project: Path, argv: list[str] | None = None) -> list[Path]:
    """What a test may read: the checkout, Python and Node installs, and package caches."""
    paths: list[Path] = []
    _add_existing(paths, project)
    _add_install(paths, sys.executable)
    _add_existing(paths, sys.prefix)
    _add_existing(paths, sys.base_prefix)
    _add_install(paths, str(Path(sys.base_prefix) / "bin" / "python3"))
    if argv:
        cmd = argv[0]
        found = cmd if os.path.isabs(cmd) else shutil.which(cmd)
        _add_install(paths, found)
    _add_install(paths, shutil.which("node"))
    home = Path.home()
    for name in PACKAGE_CACHES:
        _add_existing(paths, home / name)
    for key in _CACHE_ENV:
        _add_existing(paths, os.environ.get(key))
    return paths


def _runtime_dirs() -> list[Path]:
    found: list[Path] = []
    for raw in RUNTIME_DIRS:
        path = Path(raw)
        if not _exists(path) or path.is_symlink() or not path.is_dir():
            continue
        resolved = _resolve(path)
        if resolved is not None and resolved not in found:
            found.append(resolved)
    xdg = os.environ.get("XDG_RUNTIME_DIR")
    if xdg:
        path = _resolve(Path(xdg))
        if (path is not None and _exists(path) and path.is_dir()
                and path not in found
                and not any(_is_under(path, root) for root in found)):
            found.append(path)
    return found


def _is_dotenv(name: str) -> bool:
    if name.endswith(".example") or ".example." in name:
        return False
    return name == ".env" or name.startswith(".env.")


def checkout_hidden(project: Path) -> list[Path]:
    """`.env` files, seat files and MCP configs inside the checkout."""
    hidden: list[Path] = []
    for rel in SEAT_FILES:
        path = project / rel
        if _exists(path):
            hidden.append(path)
    resolved = _resolve(project)
    if (resolved is None or not _exists(project) or not project.is_dir()
            or resolved in {Path("/"), Path("/tmp"), Path("/var/tmp")}  # nosec B108 - skip walking a system temp root, not a temp file
            or resolved in _homes()):
        env = project / ".env"
        if _exists(env):
            hidden.append(env)
        return hidden
    for dirpath, dirnames, filenames in os.walk(project):
        dirnames[:] = [name for name in dirnames if name not in _SKIP_WALK]
        for name in filenames:
            if _is_dotenv(name):
                hidden.append(Path(dirpath) / name)
    return hidden


def _hide_linux(path: Path) -> list[str]:
    if not _exists(path):
        return []
    if path.is_dir() and not path.is_symlink():
        return ["--tmpfs", str(path)]
    return ["--ro-bind", "/dev/null", str(path)]


def _linux_argv(argv: list[str], project: Path, tmp: Path) -> list[str] | None:
    bwrap = shutil.which("bwrap")
    if not bwrap:
        return None
    homes = _homes()
    hidden: list[str] = []
    for home in homes:
        hidden += ["--tmpfs", str(home)]
    for runtime in _runtime_dirs():
        hidden += ["--tmpfs", str(runtime)]
    allowed_paths: list[Path] = []
    seen: set[str] = set()
    for path in readable_paths(project, argv):
        # Bind directories, not files: after the home tmpfs a file bind cannot
        # create a symlink mount point, and the parent directory already exposes
        # the install the test runs on.
        target = path if path.is_dir() else path.parent
        if not _exists(target):
            continue
        if not any(_is_under(target, home) or target == home for home in homes):
            continue
        key = str(target)
        if key in seen:
            continue
        seen.add(key)
        allowed_paths.append(target)
    allowed_paths.sort(key=lambda p: len(p.parts))
    allowed: list[str] = []
    for path in allowed_paths:
        allowed += ["--ro-bind", str(path), str(path)]
    checkout = []
    for path in checkout_hidden(project):
        checkout += _hide_linux(path)
    state_hide = _hide_linux(watcher_state())
    return [bwrap, "--unshare-all", "--die-with-parent", "--new-session",
            "--ro-bind", "/", "/", "--dev", "/dev", "--proc", "/proc",
            *hidden, "--tmpfs", "/tmp",  # nosec B108 - an empty mount over /tmp, not a file there
            "--ro-bind", str(project), str(project),
            *allowed,
            *checkout, *state_hide,
            "--bind", str(tmp), str(tmp), "--setenv", "TMPDIR", str(tmp),
            "--chdir", str(project), *argv]


def _sb_path(path: Path | str) -> str:
    text = str(path).replace("\\", "\\\\").replace('"', '\\"')
    return f'"{text}"'


def _mac_profile(project: Path, tmp: Path, argv: list[str] | None = None) -> str:
    allow_bits = []
    for path in readable_paths(project, argv):
        kind = "subpath" if path.is_dir() else "literal"
        allow_bits.append(f"({kind} {_sb_path(path)})")
        if not path.is_dir():
            allow_bits.append(f"(subpath {_sb_path(path.parent)})")
    allows = " ".join(allow_bits)
    hidden = []
    for path in checkout_hidden(project):
        kind = "subpath" if path.is_dir() and not path.is_symlink() else "literal"
        hidden.append(f"({kind} {_sb_path(path)})")
    runtime = " ".join(f"(subpath {_sb_path(path)})" for path in
                       (*RUNTIME_DIRS, os.environ.get("XDG_RUNTIME_DIR") or "/run"))
    deny_hidden = f"(deny file-read* {' '.join(hidden)})" if hidden else ""
    return (
        "(version 1)(allow default)"
        "(deny network*)"
        "(deny network-outbound (remote unix-socket))"
        "(deny network-inbound (local unix-socket))"
        "(deny file-write*)"
        f'(allow file-write* (subpath {_sb_path(tmp)}) (literal "/dev/null"))'
        f"(deny file-read* (subpath {_sb_path(Path.home())}))"
        f"(allow file-read* {allows})"
        f"{deny_hidden}"
        f"(deny file-read* (subpath {_sb_path(watcher_state())}))"
        f"(deny file-read* {runtime})"
    )


def _mac_argv(argv: list[str], project: Path, tmp: Path) -> list[str] | None:
    sandbox = shutil.which("sandbox-exec")
    if not sandbox:
        return None
    return [sandbox, "-p", _mac_profile(project, tmp, argv), *argv]


def limited_argv(argv: list[str], project: Path, tmp: Path,
                 platform: str | None = None) -> tuple[list[str] | None, str]:
    """`(command, "")` that applies every limit, or `(None, why)` on a host that cannot."""
    platform = platform or sys.platform
    if platform.startswith("linux"):
        got = _linux_argv(argv, project, tmp)
        return (got, "") if got else (None, "bwrap is not installed, so no network, secret or "
                                            "write limit can be applied on this Linux host")
    if platform == "darwin":
        got = _mac_argv(argv, project, tmp)
        return (got, "") if got else (None, "sandbox-exec is not available, so no network, "
                                            "secret or write limit can be applied on this Mac")
    return None, f"no way to apply the limits on {platform}"


def _probe(command: list[str], platform: str | None) -> str:
    """Empty when the sandbox starts at all; else why it does not (a host may have the tool
    and still forbid it, e.g. no user namespaces)."""
    try:
        got = subprocess.run(command, capture_output=True, timeout=30)
    except (OSError, subprocess.SubprocessError) as exc:
        return f"the sandbox could not start: {exc}"
    return "" if got.returncode == 0 else "the sandbox refused to start on this host"


def _database_url(tmp: Path) -> str:
    """A SQLite URL for a file inside the run's temporary folder."""
    return "sqlite:///" + str(tmp / "review.db")


def _prepare_database(tmp: Path) -> str:
    """Create the temporary database the test is allowed to use, and return its URL."""
    path = tmp / "review.db"
    sqlite3.connect(path).close()
    return _database_url(tmp)


def _scrubbed_env(tmp: Path) -> dict[str, str]:
    env = {k: os.environ[k] for k in SAFE_ENV if k in os.environ}
    env["TMPDIR"] = str(tmp)
    env["HOME"] = str(tmp)
    env["DATABASE_URL"] = _prepare_database(tmp)
    return env


def _ppid_map() -> dict[int, int]:
    mapping: dict[int, int] = {}
    proc = Path("/proc")
    if proc.is_dir():
        for entry in proc.iterdir():
            if not entry.name.isdigit():
                continue
            try:
                stat = (entry / "stat").read_text()
            except OSError:
                continue
            close = stat.rfind(")")
            fields = stat[close + 2:].split()
            if len(fields) >= 2:
                mapping[int(entry.name)] = int(fields[1])
        return mapping
    try:
        out = subprocess.check_output(["ps", "-axo", "pid=,ppid="], text=True, timeout=5)
    except (OSError, subprocess.SubprocessError):
        return mapping
    for line in out.splitlines():
        parts = line.split()
        if len(parts) >= 2:
            mapping[int(parts[0])] = int(parts[1])
    return mapping


def _descendants(root: int) -> list[int]:
    children: dict[int, list[int]] = {}
    for pid, ppid in _ppid_map().items():
        children.setdefault(ppid, []).append(pid)
    found: list[int] = []
    stack = list(children.get(root, []))
    seen = {root}
    while stack:
        pid = stack.pop()
        if pid in seen:
            continue
        seen.add(pid)
        found.append(pid)
        stack.extend(children.get(pid, []))
    return found


def _kill_pid(pid: int) -> None:
    try:
        os.kill(pid, signal.SIGKILL)
    except (ProcessLookupError, PermissionError, OSError):
        pass


def _stop_started(proc: subprocess.Popen) -> None:
    """Kill the test and every process it started, including one in another session.

    `communicate()` after a group kill waits for whoever still holds the output pipe, so
    the pipes are closed and the wait is bounded.
    """
    started = [proc.pid, *_descendants(proc.pid)]
    try:
        os.killpg(proc.pid, signal.SIGKILL)
    except (ProcessLookupError, PermissionError, OSError):
        _kill_pid(proc.pid)
    for pid in started:
        _kill_pid(pid)
    for pid in _descendants(proc.pid):
        _kill_pid(pid)
    if proc.stdout:
        try:
            proc.stdout.close()
        except OSError:
            pass
    try:
        proc.wait(timeout=2)
    except subprocess.TimeoutExpired:
        _kill_pid(proc.pid)
        try:
            proc.wait(timeout=2)
        except subprocess.TimeoutExpired:
            pass


def run_limited(argv: list[str], project: Path, *, timeout: float = TIME_LIMIT,
                platform: str | None = None) -> Result:
    """Run `argv` in `project` under every limit. Never raises for a limit; returns a
    `not verified` result naming it."""
    project = Path(project).resolve()
    if not argv:
        return Result(NOT_VERIFIED, "no command", "no command was given")
    with tempfile.TemporaryDirectory(prefix="review-test-") as raw:
        tmp = Path(raw).resolve()
        command, why = limited_argv(argv, project, tmp, platform)
        if command is None:
            return Result(NOT_VERIFIED, "sandbox", why)
        probe, _ = limited_argv(["true"], project, tmp, platform)
        bad = _probe(probe, platform) if probe else ""
        if bad:
            return Result(NOT_VERIFIED, "sandbox", bad)
        proc = subprocess.Popen(command, cwd=project, env=_scrubbed_env(tmp),
                                stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                                stderr=subprocess.STDOUT, start_new_session=True)
        try:
            out, _ = proc.communicate(timeout=timeout)
        except subprocess.TimeoutExpired:
            _stop_started(proc)
            return Result(NOT_VERIFIED, f"time ({timeout:g} seconds)",
                          f"the test ran past {timeout:g} seconds and was stopped")
        return _classify(proc.returncode, _text(out))


def _text(raw: bytes | None) -> str:
    return (raw or b"").decode("utf-8", "replace")[-4000:]


#: What a test prints when a limit stopped it, by the limit it names.
_SIGNS = (
    ("network", ("network is unreachable", "temporary failure in name resolution",
                 "name or service not known", "connection refused", "operation not permitted",
                 "network access", "nodename nor servname")),
    ("write area", ("read-only file system", "permission denied", "operation not permitted")),
)


def _classify(code: int, out: str) -> Result:
    if code == 0:
        return Result(VERIFIED, returncode=0, output=out)
    low = out.lower()
    for limit, signs in _SIGNS:
        if any(s in low for s in signs):
            return Result(NOT_VERIFIED, limit,
                          f"the test failed after meeting the {limit} limit",
                          returncode=code, output=out)
    return Result(NOT_VERIFIED, "test failed", "the test exited non-zero",
                  returncode=code, output=out)


def main(argv: list[str]) -> int:
    """`gbfleet review-test [--timeout S] -- COMMAND...` run in the current directory."""
    timeout = TIME_LIMIT
    if argv[:1] == ["--timeout"] and len(argv) >= 2:
        timeout, argv = float(argv[1]), argv[2:]
    if argv[:1] == ["--"]:
        argv = argv[1:]
    result = run_limited(argv, Path.cwd(), timeout=timeout)
    if result.output:
        sys.stdout.write(result.output)
    print(result.statement())
    return 0 if result.verified else 1
