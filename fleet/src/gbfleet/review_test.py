"""`gbfleet review-test`: the one way a security reviewer runs the project's own code (GRPH-3797,
GRPH-P165 "The reviewer").

A local test gets a temporary database and nothing else: no network, no local socket, no key,
no password and no other secret, a write area that is its own temporary folder, and 5 minutes.

What the test can read is a list of what is shown, not of what is hidden: the system's program
and library folders, a few named files under `/etc`, the project checkout, the Python and Node
installs the test runs on, and package caches. Nothing else on the machine exists for it: no
home folder, no other folder under `/`. Inside the checkout `.env` files, the reviewer's seat
file and MCP config are hidden. Everything it can see is read-only except its temporary folder,
so a write anywhere else fails. A limit this host cannot apply means the test does not run; a
limit the test hit means it was stopped. Either way the result is `not verified` and names the
limit, never a pass.

Every process the test starts is collected while it runs (`_Started`), so the time limit stops
a child that left its session and whose parent exited. On Linux the sandbox's process namespace
does that already; on a Mac there is none, and the collection is the only thing that does.
What it cannot find there: a process that left the test's session, cleared its environment, and
whose parent exited within one poll (`_Started.INTERVAL`).

A run ends when the test process itself ends, or at the time limit. What it left running is
stopped then, and what was printed until then is returned either way.

On a Mac a test also reaches no system service by name (`MAC_SERVICES` is the whole list it may
look up) and cannot start a job through the system. The Mac sandbox is run by the tests named
`test_on_a_mac_...`, which are skipped on every other system.

Sabotage: add `--share-net` after `--unshare-all` and `test_a_network_connection_is_stopped`
fails; drop the `env` scrub in `run_limited` and `test_a_secret_in_the_environment_is_not_seen`
fails; add `/var` to `SYSTEM_DIRS` and `test_a_key_file_outside_the_home_folder_is_not_readable`
fails; bind `/` or a home folder whole and
`test_the_linux_command_shows_folders_by_name_and_never_the_whole_root` fails; leave `.env`
visible and `test_a_dotenv_in_the_project_is_not_readable` fails; drop `--remount-ro /` or `--remount-ro
/dev` and `test_a_write_outside_the_temporary_folder_fails_and_is_not_verified` fails; in
`_Started.scan` drop `row.marked`, `row.ppid in live` or the two `groups` tests and
`test_a_child_whose_parent_exited_is_stopped_without_a_process_namespace` fails for
`environment`, `parent-link` or `session`;
leave `DATABASE_URL` unset and `test_the_run_gets_only_a_temporary_database` fails; drop the
review-test `--timeout` argument and `test_the_cli_timeout_stops_a_test_at_that_limit` fails;
wait on `communicate()` again and `test_a_finished_test_does_not_wait_for_what_it_left_running`
fails; drop `output=` from the time result and
`test_a_test_stopped_for_time_returns_what_it_had_printed` fails; drop `(deny mach-lookup)` or
`(deny job-creation)` and `test_macos_profile_denies_system_services_and_jobs` fails.
"""
from __future__ import annotations

import contextlib
import os
import shutil
import signal
import sqlite3
import subprocess
import sys
import tempfile
import threading
import time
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

#: The system's program and library folders on Linux, shown read-only. No other folder under
#: `/` is shown unless it is the checkout, an install the test runs on, or a package cache.
SYSTEM_DIRS = ("/usr", "/bin", "/sbin", "/lib", "/lib32", "/lib64", "/libx32", "/nix/store")

#: The only names under `/etc` a test is shown: what a program needs to load its libraries,
#: look up a user, check a certificate and tell the time. Nothing else in `/etc` is shown.
ETC_NAMES = (
    "ld.so.cache", "ld.so.conf", "ld.so.conf.d", "alternatives", "passwd", "group",
    "nsswitch.conf", "hosts", "localtime", "timezone", "os-release", "ssl", "ca-certificates",
    "ca-certificates.conf", "pki", "crypto-policies", "mime.types", "protocols", "services",
)

#: Where Homebrew keeps programs and libraries under its prefix. Its `etc` and `var` hold
#: service configs and databases, so the prefix is never shown whole.
_BREW_DIRS = ("bin", "lib", "opt", "Cellar", "Frameworks", "share", "include", "libexec")

#: The system's program and library folders on a Mac.
MAC_SYSTEM_DIRS = (
    "/System", "/bin", "/sbin", "/usr/bin", "/usr/sbin", "/usr/lib", "/usr/libexec",
    "/usr/share", "/usr/include", "/dev",
    "/Library/Developer", "/Library/Frameworks", "/Library/Apple", "/Library/Java",
    "/private/var/db/dyld", "/private/var/db/timezone", "/private/var/select",
    *(f"{prefix}/{name}" for prefix in ("/usr/local", "/opt/homebrew") for name in _BREW_DIRS),
)

#: Single files a Mac program needs, and the root folder's own listing.
MAC_SYSTEM_FILES = (
    "/", "/private/var/db/xcode_select_link",
    *(f"/private/etc/{name}" for name in (
        "passwd", "group", "hosts", "localtime", "protocols", "services", "shells")),
)

#: The only system services a test on a Mac may look up by name. This one answers questions
#: about users and groups (Python's `pwd` and `getpass`, Node's `os.userInfo()`), as
#: `/etc/passwd` does on Linux. It holds no stored password and starts no program. Every other
#: name is refused: the keychain, the services that open or start programs, and the rest.
MAC_SERVICES = ("com.apple.system.opendirectoryd.libinfo",)

#: Folders a test may try to write to. Each is an empty read-only folder inside the sandbox, so
#: the write fails with "read-only file system" and the result names the write area.
WRITE_TARGETS = ("/tmp", "/var/tmp")  # nosec B108 - empty read-only mount points, not temp files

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


def _holds_a_home(path: Path) -> bool:
    """True for `/`, a home folder, or a folder one of them is in: showing it shows a home."""
    real = _resolve(path) or path
    if real == Path(real.anchor):
        return True
    return any(home == real or real in home.parents for home in _homes())


def _lex_under(path: Path, roots: list[Path]) -> bool:
    return any(path == root or root in path.parents for root in roots)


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
_WIDE_PREFIXES = frozenset({".local", ".cache", "local", "homebrew", ".linuxbrew"})


def _dedicated_prefix(prefix: Path) -> bool:
    home = Path.home()
    resolved_home = _resolve(home) or home
    resolved = _resolve(prefix) or prefix
    if prefix == home or resolved == resolved_home or _holds_a_home(prefix):
        return False
    if prefix.name in _WIDE_PREFIXES or resolved.name in _WIDE_PREFIXES:
        return False
    # An install keeps its libraries beside `bin`. A `bin` folder with no `lib` beside it is a
    # folder of scripts, and its parent may hold anything.
    return (prefix / "lib").is_dir()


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
    """What a test may read beside the system folders: the checkout, the Python and Node
    installs it runs on, and package caches."""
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
    """Runtime folders on this host, the user's own included, parents first."""
    found: list[Path] = []
    uid = os.getuid() if hasattr(os, "getuid") else None
    own = [os.environ.get("XDG_RUNTIME_DIR"), f"/run/user/{uid}" if uid is not None else None]
    for raw in (*RUNTIME_DIRS, *own):
        if not raw:
            continue
        path = Path(raw)
        if not _exists(path) or path.is_symlink() or not path.is_dir():
            continue
        resolved = _resolve(path)
        if resolved is not None and resolved not in found and not _holds_a_home(resolved):
            found.append(resolved)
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
        # An empty folder over it, made read-only: a bare `--tmpfs` is a place to write.
        return ["--tmpfs", str(path), "--remount-ro", str(path)]
    return ["--ro-bind", "/dev/null", str(path)]


def shown_paths(project: Path, argv: list[str] | None = None) -> list[tuple[Path, Path]]:
    """`(real, shown_at)` for the checkout, installs and caches, parents before children.

    A folder that holds a home folder is never in it, whatever named it: an install found at
    `~/bin/tool` shows that file, not the home folder it sits in.
    """
    pairs: list[tuple[Path, Path]] = []
    for path in sorted(readable_paths(project, argv), key=lambda p: len(p.parts)):
        real = _resolve(path)
        if real is None or not _exists(real):
            continue
        if real.is_dir() and _holds_a_home(real):
            continue
        pairs.append((real, path))
    return pairs


def _linux_argv(argv: list[str], project: Path, tmp: Path) -> list[str] | None:
    bwrap = shutil.which("bwrap")
    if not bwrap:
        return None
    # The root is an empty folder. Only what is named below exists inside it.
    system: list[str] = []
    whole: list[Path] = []  # folders shown whole; a path under one needs no bind of its own
    for raw in SYSTEM_DIRS:
        path = Path(raw)
        if path.is_symlink():
            system += ["--symlink", os.readlink(path), raw]
            whole.append(path)
        elif path.is_dir():
            system += ["--ro-bind", raw, raw]
            whole.append(path)
    for name in ETC_NAMES:
        path = Path("/etc") / name
        real = _resolve(path)
        # The source is the resolved file: bwrap cannot follow an absolute link as a source.
        if real is not None and _exists(real):
            system += ["--ro-bind", str(real), str(path)]
    empty: list[str] = []
    for path in (*_homes(), *(Path(raw) for raw in WRITE_TARGETS), *_runtime_dirs()):
        empty += ["--dir", str(path)]
    shown: list[str] = []
    for real, path in shown_paths(project, argv):
        if _lex_under(path, whole):
            continue
        shown += ["--ro-bind", str(real), str(path)]
        if real.is_dir():
            whole.append(path)
    hidden: list[str] = []
    for path in (*checkout_hidden(project), watcher_state()):
        if _lex_under(path, whole) or _lex_under(_resolve(path) or path, whole):
            hidden += _hide_linux(path)
    return [bwrap, "--unshare-all", "--die-with-parent", "--new-session",
            *system, "--dev", "/dev", "--proc", "/proc",
            *empty, *shown, *hidden,
            "--bind", str(tmp), str(tmp),
            # Last, so every mount point above could still be made: the root and `/dev`
            # (which holds `/dev/shm`) become read-only, and the temporary folder, a mount of
            # its own, stays writable. Writing to a device such as `/dev/null` still works.
            "--remount-ro", "/dev", "--remount-ro", "/",
            "--setenv", "TMPDIR", str(tmp),
            "--chdir", str(project), *argv]


def _sb_path(path: Path | str) -> str:
    text = str(path).replace("\\", "\\\\").replace('"', '\\"')
    return f'"{text}"'


def _mac_profile(project: Path, tmp: Path, argv: list[str] | None = None) -> str:
    """Service lookups and reads are denied first and then allowed by name, so a service or
    a folder nobody listed is out of reach. A later rule wins over an earlier one, which is
    why the hidden files come last.
    File names and sizes (`file-read-metadata`) stay visible everywhere: a program cannot
    walk to its own files without them. Contents and folder listings do not."""
    allow_bits = [f"(subpath {_sb_path(path)})" for path in MAC_SYSTEM_DIRS]
    allow_bits += [f"(literal {_sb_path(path)})" for path in MAC_SYSTEM_FILES]
    for real, path in shown_paths(project, argv):
        kind = "subpath" if real.is_dir() else "literal"
        for each in dict.fromkeys((path, real)):
            allow_bits.append(f"({kind} {_sb_path(each)})")
    allow_bits.append(f"(subpath {_sb_path(tmp)})")
    allows = " ".join(allow_bits)
    hidden = []
    for path in checkout_hidden(project):
        kind = "subpath" if path.is_dir() and not path.is_symlink() else "literal"
        hidden.append(f"({kind} {_sb_path(path)})")
    runtime = " ".join(f"(subpath {_sb_path(path)})" for path in dict.fromkeys(
        (*RUNTIME_DIRS, os.environ.get("XDG_RUNTIME_DIR") or "/run")))
    services = " ".join(f"(global-name {_sb_path(name)})" for name in MAC_SERVICES)
    deny_hidden = f"(deny file-read* {' '.join(hidden)})" if hidden else ""
    return (
        "(version 1)(allow default)"
        "(deny network*)"
        "(deny network-outbound (remote unix-socket))"
        "(deny network-inbound (local unix-socket))"
        # A Mac program reaches a system service by name, not by a socket.
        "(deny mach-lookup)"
        f"(allow mach-lookup {services})"
        # Asking the system to start a job needs no lookup, so it is denied by itself.
        "(deny job-creation)"
        "(deny file-write*)"
        f'(allow file-write* (subpath {_sb_path(tmp)}) (literal "/dev/null"))'
        "(deny file-read*)"
        "(allow file-read-metadata)"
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


@dataclass
class _Row:
    """One line of the process table."""
    ppid: int
    pgid: int
    sid: int  # 0 where the table does not say
    start: str  # when it started: with the pid, the identity a reused pid does not share
    dead: bool  # exited and not yet collected by its parent
    marked: bool  # its environment names this run's temporary folder


def _proc_table(marker: str, skip: set[int]) -> dict[int, _Row]:
    """The process table from `/proc` (Linux)."""
    table: dict[int, _Row] = {}
    needle = marker.encode()
    for entry in os.scandir("/proc"):
        if not entry.name.isdigit():
            continue
        pid = int(entry.name)
        try:
            stat = Path(entry.path, "stat").read_bytes().decode("utf-8", "replace")
        except OSError:
            continue
        fields = stat[stat.rfind(")") + 2:].split()
        if len(fields) < 20:
            continue
        marked = False
        if needle and pid not in skip:
            try:
                marked = needle in Path(entry.path, "environ").read_bytes()
            except OSError:
                pass
        table[pid] = _Row(int(fields[1]), int(fields[2]), int(fields[3]), fields[19],
                          fields[0] == "Z", marked)
    return table


def _parse_ps(out: str, marker: str) -> dict[int, _Row]:
    """Lines of `ps -o pid=,ppid=,pgid=,stat=,lstart=,command=`. `lstart` is five words."""
    table: dict[int, _Row] = {}
    for line in out.splitlines():
        parts = line.split(None, 9)
        if len(parts) < 9:
            continue
        try:
            pid, ppid, pgid = int(parts[0]), int(parts[1]), int(parts[2])
        except ValueError:
            continue
        rest = parts[9] if len(parts) > 9 else ""
        table[pid] = _Row(ppid, pgid, 0, " ".join(parts[4:9]), parts[3].startswith("Z"),
                          bool(marker) and marker in rest)
    return table


def _ps_table(marker: str) -> dict[int, _Row]:
    """The process table from `ps` (macOS). `-E` adds each process's environment to its
    command; a `ps` that refuses it still gives the parent links."""
    for flags in ("-axEww", "-axww"):
        try:
            got = subprocess.run(["ps", flags, "-o", "pid=,ppid=,pgid=,stat=,lstart=,command="],
                                 capture_output=True, text=True, errors="replace", timeout=10)
        except (OSError, subprocess.SubprocessError):
            continue
        if got.returncode == 0:
            table = _parse_ps(got.stdout, marker)
            for pid, row in table.items():
                # `ps` has no portable session column; the system call answers for any pid.
                with contextlib.suppress(OSError):
                    row.sid = os.getsid(pid)
            return table
    return {}


def _process_table(marker: str = "", skip: set[int] | None = None) -> dict[int, _Row]:
    if Path("/proc/self/stat").is_file():
        return _proc_table(marker, skip or set())
    return _ps_table(marker)


def _kill_pid(pid: int) -> None:
    try:
        os.kill(pid, signal.SIGKILL)
    except (ProcessLookupError, PermissionError, OSError):
        pass


class _Started:
    """Every process one run started, collected while it runs and not only at the limit.

    A process is the run's own when its parent is, when it shares a session or process group
    with one of them, or when its environment names the run's temporary folder (every child
    inherits `TMPDIR`). Looking only at the limit misses a child that left its session and
    whose parent has exited: nothing links it to the test any more. Collected earlier, it is
    already known by then. The environment finds the one whose parent exited before any look.

    A pid is kept with its start time, so a pid the system gave to somebody else after ours
    exited is never killed.
    """

    #: Seconds between two looks at the process table.
    INTERVAL = 0.5

    def __init__(self, root: int, marker: str):
        self.marker = marker
        self.known: dict[int, str] = {}
        self._self = os.getpid()
        self._mine = {os.getpgid(0), os.getsid(0)}
        row = _process_table().get(root)
        if row is not None and not row.dead:
            self.known[root] = row.start
        self._halt = threading.Event()
        self._thread = threading.Thread(target=self._watch, daemon=True)
        self._thread.start()

    def _watch(self) -> None:
        while not self._halt.wait(self.INTERVAL):
            # A failed look must not end the collection.
            with contextlib.suppress(Exception):
                self.scan()

    def scan(self) -> list[int]:
        """Look once. Returns the pids that are the run's own and still running."""
        table = _process_table(self.marker, set(self.known))
        live = {pid: start for pid, start in self.known.items()
                if pid in table and table[pid].start == start and not table[pid].dead}
        grew = True
        while grew:
            grew = False
            groups = {table[pid].pgid for pid in live} | {table[pid].sid for pid in live}
            groups -= self._mine | {0}
            for pid, row in table.items():
                if pid in live or pid == self._self or row.dead:
                    continue
                if (row.ppid in live or row.pgid in groups or row.sid in groups
                        or row.marked):
                    live[pid] = row.start
                    grew = True
        self.known = live
        return list(live)

    def stop(self) -> None:
        """Kill everything collected, and whatever those start while being killed."""
        self._halt.set()
        self._thread.join(timeout=5)
        deadline = time.monotonic() + 5
        while True:
            pids = self.scan()
            if not pids or time.monotonic() > deadline:
                return
            for pid in pids:
                _kill_pid(pid)
            time.sleep(0.05)


class _Output:
    """What the run printed, read while it runs so a full pipe never holds the test up.

    The run's verdict never waits for the end of this stream: a process the test left running
    holds it open for as long as it lives.
    """

    #: Bytes kept. A test that prints without end costs no more memory than this.
    KEEP = 64 * 1024

    def __init__(self, stream):
        self._stream = stream
        self._data = bytearray()
        self._lock = threading.Lock()
        self._thread = threading.Thread(target=self._read, daemon=True)
        self._thread.start()

    def _read(self) -> None:
        fd = self._stream.fileno()
        while True:
            try:
                chunk = os.read(fd, 65536)
            except OSError:
                return
            if not chunk:
                return
            with self._lock:
                self._data += chunk
                del self._data[:-self.KEEP]

    def text(self, wait: float = 2.0) -> str:
        """What was printed so far. Once the run's processes are stopped the stream ends at
        once; `wait` bounds it for a process that was not found and still holds it."""
        self._thread.join(timeout=wait)
        if not self._thread.is_alive():
            with contextlib.suppress(OSError):
                self._stream.close()
        with self._lock:
            return _text(bytes(self._data))


def _stop_started(proc: subprocess.Popen, started: _Started) -> None:
    """Kill the test, if it still runs, and every process it started, including one in
    another session."""
    if proc.poll() is None:
        try:
            os.killpg(proc.pid, signal.SIGKILL)
        except (ProcessLookupError, PermissionError, OSError):
            _kill_pid(proc.pid)
    started.stop()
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
    if _holds_a_home(project):
        return Result(NOT_VERIFIED, "secrets",
                      f"{project} holds a home folder, so a test run there could read its keys; "
                      "run it from the project checkout")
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
        started = _Started(proc.pid, str(tmp))
        output = _Output(proc.stdout)
        # The time is the test process's own. What it left running may hold the output open
        # for longer, and that is not the test running past its limit.
        try:
            proc.wait(timeout=timeout)
            in_time = True
        except subprocess.TimeoutExpired:
            in_time = False
        # A test that ended in time may have left something running. It ends here too.
        _stop_started(proc, started)
        out = output.text()
        if not in_time:
            return Result(NOT_VERIFIED, f"time ({timeout:g} seconds)",
                          f"the test ran past {timeout:g} seconds and was stopped", output=out)
        return _classify(proc.returncode, out)


def _text(raw: bytes | None) -> str:
    return (raw or b"").decode("utf-8", "replace")[-4000:]


#: What a test prints when a limit stopped it, by the limit it names. A Mac answers both a
#: refused connection and a refused write with "operation not permitted", so that line alone
#: names both.
_SIGNS = (
    ("network", ("network is unreachable", "temporary failure in name resolution",
                 "name or service not known", "connection refused", "network access",
                 "nodename nor servname")),
    ("write area", ("read-only file system", "permission denied")),
    ("network or write area", ("operation not permitted",)),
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


def time_limit(asked: float | None) -> float:
    """The limit a run gets. `--timeout` can shorten the 5 minutes and never lengthen them."""
    if asked is None:
        return TIME_LIMIT
    asked = float(asked)
    # Written so that "not a number" falls through to the 5 minutes as well.
    return asked if 0 < asked < TIME_LIMIT else TIME_LIMIT


def main(argv: list[str], timeout: float | None = None) -> int:
    """`gbfleet review-test [--timeout S] -- COMMAND...` run in the current directory.

    `cli.main` parses `--timeout` and passes what follows it here."""
    if argv[:1] == ["--"]:
        argv = argv[1:]
    if timeout is not None and not timeout > 0:
        print(f"not verified: --timeout must be more than 0 seconds, got {timeout:g} "
              "(limit: time)")
        return 1
    result = run_limited(argv, Path.cwd(), timeout=time_limit(timeout))
    if result.output:
        sys.stdout.write(result.output)
    print(result.statement())
    return 0 if result.verified else 1
