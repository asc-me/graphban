"""Every place the supervisor touches the operating system differently. One file.

GRPH-576. The supervisor needs three things from the kernel that POSIX and Windows
spell differently: an exclusive lock that dies with its holder, positional reads and
writes on a file descriptor, and control over a process **and everything it spawned**.
Scattering `if os.name == "nt"` through `lock.py` and `spawn.py` would put the
platform's semantics in three places and the reasoning in none, so it lives here with
the measurements that justify each choice.

Everything below was measured on Windows 11 with the probe recorded on GRPH-576, not
inferred from documentation.

**The lock is a byte range, and its offset is load-bearing.** `fcntl.flock` is
advisory: a process refused the lock can still read the file, which is how `RepoLocked`
names the supervisor holding it. `msvcrt.locking` is *mandatory* — a locked range
cannot be read by anyone else. Locking byte 0 would therefore make the holder record
unreadable to exactly the process that needs to report it, and the error message would
degrade to "someone has this" on Windows only. So the lock is one byte at
`_LOCK_BYTE`, past any record, and the record lives below it. Measured: the second
process is refused with `PermissionError` *and* still reads the record.

**The tree, not the process.** A vendor CLI spawns helpers, and killing only the leader
leaves them running and working. POSIX gets this from a new session plus `killpg`.
Windows gets it from a Job Object: `TerminateJobObject` kills every process in the job
at once, whatever state the leader is in.

That last clause is not decoration. Measured: `Popen.terminate()` kills the top and
leaves the grandchild alive, and `taskkill /T` against the now-dead top pid fails with
"process not found" — so on Windows the graceful step can destroy the only handle the
forceful step had. A job object has no such ordering trap, which is why it is used in
preference to `taskkill` even though `taskkill` is simpler.

**`JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE` is deliberately not set**, though it was
verified to work. It kills every child when the process holding the job handle dies —
that is, when the supervisor dies. The supervisor's whole recovery design assumes the
opposite: `lock.py` reports a `Takeover` so a new supervisor can *adopt* the children a
crashed one left, and salvage recovers their uncommitted work at reap. Turning that
flag on would make a supervisor crash silently destroy a worker's work, on Windows
only, while every test still passed. The children outliving their supervisor is the
behaviour, not the bug.
"""

from __future__ import annotations

import errno
import os
import shutil
import signal
import subprocess
import sys
import time
from dataclasses import dataclass
from pathlib import Path

WINDOWS = os.name == "nt"

#: How many times `process_command` asks Windows before answering None, and the
#: pause between asks (GRPH-2180).
WINDOWS_COMMAND_LOOKUP_ROUNDS = 3
WINDOWS_COMMAND_LOOKUP_PAUSE = 0.5

#: Bound on every `ps` and `lsof` call (GRPH-3294). A hung tool used to block the
#: supervisor loop forever. A timeout reads exactly like a failed call: the answer
#: is None, the caller signals nothing and reports the sweep as skipped.
PROC_TOOL_TIMEOUT = 10.0

#: The environment variable carrying a child's unique random marker (GRPH-3294).
#: Written by `spawn.spawn`, read by `process_env_marker`. Not a credential: it
#: proves only that a process descends from one particular ended child, which is
#: what lets the worktree sweep stop that child's leaks and nothing else.
CHILD_MARKER_ENV = "GBFLEET_CHILD_MARKER"

#: Limit flags applied to a child's job object. **Zero, deliberately.**
#:
#: The tempting one is `JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE` (0x2000), which was verified
#: to work on the box: kill the process holding the job handle and the whole tree dies
#: with it. That is precisely the behaviour this design must NOT have. The supervisor is
#: the process holding the handle, and `lock.py` reports a `Takeover` so that a *new*
#: supervisor can adopt the children a crashed one left behind, with salvage recovering
#: their uncommitted work at reap. Setting the flag would make a supervisor crash
#: silently destroy a worker's work — on Windows only, with every test still green.
#:
#: Named as a constant rather than left as an absent line of code, so the decision can
#: be asserted from a platform that cannot run it.
JOB_LIMIT_FLAGS = 0

#: Which byte the lock is taken on. Past any plausible holder record (`lock.py` reads
#: 4096 bytes from offset 0), so a refused process can still read who holds it. Beyond
#: end-of-file is legal for a byte-range lock and does not extend the file.
_LOCK_BYTE = 4096

if WINDOWS:  # pragma: no cover - selected by platform, exercised on the box
    import ctypes
    import ctypes.wintypes as wintypes

    _KERNEL32 = ctypes.WinDLL("kernel32", use_last_error=True)
else:
    import fcntl


class AlreadyLocked(OSError):
    """Someone else holds this lock. Raised in place of the platform's own error so
    callers do not have to know that POSIX says EAGAIN and Windows says EACCES."""


# --- positional file access --------------------------------------------------------
#
# `os.pread`/`os.pwrite` are Unix-only (confirmed absent on the box). The seek-based
# equivalents are not thread-safe the way the positional calls are, which is fine here:
# one supervisor process holds one lock fd and never shares it between threads.

def read_at(fd: int, size: int, offset: int) -> bytes:
    if not WINDOWS:
        return os.pread(fd, size, offset)
    os.lseek(fd, offset, os.SEEK_SET)
    return os.read(fd, size)


def write_at(fd: int, data: bytes, offset: int) -> int:
    if not WINDOWS:
        return os.pwrite(fd, data, offset)
    os.lseek(fd, offset, os.SEEK_SET)
    return os.write(fd, data)


# --- the exclusive, non-blocking, dies-with-its-holder lock -------------------------

def lock_exclusive(fd: int) -> None:
    """Take the lock or raise `AlreadyLocked`. Never blocks.

    Released by the kernel when the holder exits however it exits — the property the
    whole design rests on, and verified on both platforms rather than assumed on one.
    """
    if not WINDOWS:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError as exc:
            if exc.errno not in (errno.EACCES, errno.EAGAIN):
                raise
            raise AlreadyLocked(exc.errno, "lock held by another process") from None
        return

    import msvcrt

    os.lseek(fd, _LOCK_BYTE, os.SEEK_SET)
    try:
        msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
    except OSError as exc:
        # EACCES is what a refused LK_NBLCK reports. EDEADLOCK appears when the
        # runtime retried internally; both mean the same thing to a caller.
        if exc.errno not in (errno.EACCES, errno.EDEADLOCK):
            raise
        raise AlreadyLocked(exc.errno, "lock held by another process") from None
    finally:
        os.lseek(fd, 0, os.SEEK_SET)


# --- keeping a credential file to its owner ----------------------------------------
#
# `os.chmod(path, 0o600)` is a POSIX idiom that Windows accepts and very nearly ignores:
# it understands only the read-only bit, so group and other permissions are not so much
# denied as absent. Measured on the box — after `chmod(0o600)`, `stat().st_mode & 0o777`
# reads `0o666`. The call succeeds, the file is not restricted, and the source still
# says 0600 (GRPH-584).
#
# That matters here because these are not ordinary files: `.grok/config.toml` carries a
# live api key and `.gbfleet-instruction` carries a live enrolment code.
#
# D-k is explicit that none of this is a security boundary, so a failure to restrict
# does not stop the fleet. It is reported instead — the whole defect was that it kept
# quiet.

#: Owner-only, for a FILE and for a DIRECTORY, and the difference is not cosmetic.
#:
#: `0o600` on a directory strips the execute bit, and a directory without `x` cannot be
#: traversed — nothing inside it can be created, opened or listed. Applying the file mode
#: to `state_root()` left the supervisor unable to open its own lock file, so `up` and
#: `stdio` could not start at all (GRPH-600). `_DIR_MODE = 0o700` existed for exactly
#: this reason before it was replaced with a file-shaped constant.
_OWNER_ONLY_FILE = 0o600
_OWNER_ONLY_DIR = 0o700

#: Every permission bit that must NOT be set. Checking this rather than `== 0o600` is
#: what lets the same assertion mean the same thing on a platform with no group bits —
#: and it is the same question for a file and a directory, which is why `is_owner_only`
#: needs no such split.
_GROUP_AND_OTHER = 0o077


def restrict_to_owner(path: Path) -> bool:
    """Make `path` readable only by the user running the supervisor. True if it worked.

    POSIX gets `chmod`. Windows gets `icacls`, which is the tool that actually does the
    thing the chmod was pretending to: `/inheritance:r` drops the inherited entries,
    `/grant:r <user>:(F)` gives the owner full control, and leftover explicit ACEs
    (SYSTEM, Administrators on GitHub's windows-latest image) are `/remove`d so the
    file is not still world-readable. Verified on the box — a temp file that began
    with SYSTEM, Administrators and the user ended with a single entry for the user,
    still readable by them. The GHA runner keeps those extras as explicit ACEs, which
    is why `/inheritance:r` alone left `is_owner_only` false there (GRPH-855).

    **A directory's Windows grant is inheritable** (`(OI)(CI)(F)`), or stripping its
    inheritance strips every child that only had inherited entries too (GRPH-1662).

    **A directory gets `0o700`, not `0o600`.** Windows never had this problem, because
    `(F)` is full control and includes traverse; POSIX does, and getting it wrong makes
    the directory unusable by the owner too. That is not a hypothetical — it broke the
    supervisor's lock (GRPH-600).
    """
    path = Path(path)
    if not WINDOWS:
        # A directory keeps its execute bit, or the owner cannot get into it either.
        # "Nobody else can read this" and "and I can still use it" are two properties,
        # and only the first was being asserted.
        try:
            mode = _OWNER_ONLY_DIR if path.is_dir() else _OWNER_ONLY_FILE
        except OSError:
            return False
        try:
            os.chmod(path, mode)
        except OSError:
            return False
        return is_owner_only(path)

    user = os.environ.get("USERNAME") or _fallback_user()
    if not user:
        return False
    # A directory's grant is INHERITABLE, `(OI)(CI)(F)`. `/inheritance:r` re-propagates
    # the directory's ACL to everything already under it, and a child whose only entries
    # were inherited keeps only what the parent now hands down. A bare `(F)` hands down
    # nothing, so a log that existed under `CONFIG_DIR` before `service install` ended with
    # no entry its owner could read, and `err_reason` came back "" (GRPH-1662). With the
    # flags the owner is still the only principal — `is_owner_only` holds for the
    # directory — and every child inherits exactly that one entry.
    try:
        rights = "(OI)(CI)(F)" if path.is_dir() else "(F)"
    except OSError:
        return False
    try:
        done = subprocess.run(
            ["icacls", str(path), "/inheritance:r", "/grant:r", f"{user}:{rights}"],
            capture_output=True, text=True, timeout=30,
        )
    except (OSError, subprocess.SubprocessError):
        return False
    if done.returncode != 0:
        return False
    # GitHub's windows-latest runner (and other images that pre-ACL temp dirs)
    # leaves SYSTEM / Administrators as *explicit* ACEs. `/inheritance:r` drops
    # inherited ones only, so a grant that was "exactly one entry" on the walked
    # box (GRPH-576) still reads as world-readable here (GRPH-855). Strip every
    # principal that is not the owner.
    me = user.casefold()
    leftovers = [
        principal
        for principal in (_icacls_principals(path) or [])
        if principal.rsplit("\\", 1)[-1].casefold() != me
    ]
    for principal in leftovers:
        try:
            subprocess.run(
                ["icacls", str(path), "/remove", principal],
                capture_output=True, text=True, timeout=30,
            )
        except (OSError, subprocess.SubprocessError):
            return False
    return is_owner_only(path)


def _icacls_principals(path: Path) -> list[str] | None:
    """Account names `icacls` reports on `path`, or None if it could not be asked."""
    try:
        listing = subprocess.run(
            ["icacls", str(path)], capture_output=True, text=True, timeout=30
        )
    except (OSError, subprocess.SubprocessError):
        return None
    if listing.returncode != 0:
        return None
    # `icacls` prints `<path> PRINCIPAL:(F)` then one indented `PRINCIPAL:(F)` per extra
    # entry, and finishes with a localised summary line. Keying on the `:(` separator
    # rather than on any English word keeps this working on a non-English Windows.
    principals: list[str] = []
    prefix = str(path)
    for line in listing.stdout.splitlines():
        if ":(" not in line:
            continue
        principal = line.split(":(")[0].strip()
        if principal.lower().startswith(prefix.lower()):
            principal = principal[len(prefix) :].strip()
        if principal:
            principals.append(principal)
    return principals


def is_owner_only(path: Path) -> bool:
    """Whether nobody but the owner may read `path`.

    Deliberately a question about the PROPERTY rather than about a mode number. A test
    asserting `mode == 0o600` is a test that goes red on Windows for a reason that has
    nothing to do with the code it is testing, which is how a platform ends up with a
    permanently failing suite that everyone learns to ignore.
    """
    path = Path(path)
    if not WINDOWS:
        try:
            return not (path.stat().st_mode & _GROUP_AND_OTHER)
        except OSError:
            return False

    principals = _icacls_principals(path)
    if principals is None:
        return False
    me = (os.environ.get("USERNAME") or _fallback_user() or "").casefold()
    for principal in principals:
        # `MONOLITH\Alex` and `Alex` are the same person; compare the account name.
        if principal.rsplit("\\", 1)[-1].casefold() != me:
            return False
    return True


def _fallback_user() -> str:
    import getpass

    try:
        return getpass.getuser()
    except Exception:  # pragma: no cover - no USERNAME and no password database
        return ""


# --- reading an exit status ---------------------------------------------------------

#: What Windows reports for a process that ended because it received CTRL_C or
#: CTRL_BREAK — `STATUS_CONTROL_C_EXIT`. The graceful half of `stop()` sends exactly
#: that, so a child stopped politely reports 3221225786 rather than 0, and every one of
#: them would otherwise be recorded as `exited 3221225786`: a clean shutdown that reads
#: like a crash (GRPH-588).
CONTROL_C_EXIT = 0xC000013A


def terminated_by_signal(code: int | None) -> bool:
    """Whether this status means the OS stopped the process, not that it chose a status.

    POSIX spells it as a negative return code (`-15` for SIGTERM); Windows has no such
    convention and reports `STATUS_CONTROL_C_EXIT` instead. Neither is a number the
    program picked, and reporting either as though it were misattributes a shutdown.

    It cannot tell WHO asked — a user pressing Ctrl-C and the supervisor calling `stop`
    produce the same status. `Child.stopped_because` is what answers that, and callers
    with it in hand should say so.
    """
    if code is None:
        return False
    return code == CONTROL_C_EXIT if WINDOWS else code < 0


# --- is this process inside a kernel sandbox? ----------------------------------------

def sandboxed() -> bool | None:
    """Whether THIS process runs under a kernel sandbox its children will inherit.

    GRPH-838. A Grok session with `[sandbox] profile = "workspace"` applies Seatbelt to
    itself; `gbfleet mcp` is its child, and every vendor spawned from there inherits the
    profile — Grok's own sandbox guide says children do, and the wave that found this lost
    four children at exit 1 before any of them registered: qwen-code on `chmod ~/.qwen/...`,
    cursor-agent on `mkdir ~/.cursor/projects/...`, grok on re-applying the profile inside
    itself, and claude reading "Not logged in" on a machine that is logged in, because the
    Keychain is unreachable from inside. None of it is visible from the exit code, and the
    spawn reply's stderr tail names the vendor's symptom rather than the cause.

    Three answers, not two. `True` and `False` are measured; `None` means this platform has
    no cheap way to ask — Linux Landlock has no query call and Windows has nothing of the
    kind — and the doctor reports that as UNKNOWN rather than as clean.

    macOS: `sandbox_check(pid, NULL, 0)` from libsystem_sandbox is non-zero for a sandboxed
    process. Measured 2026-09-10: 0 from a plain shell, 1 under `sandbox-exec`, and 1 under
    `grok --sandbox workspace` — the case that matters.
    """
    if sys.platform != "darwin":
        return None
    try:
        import ctypes

        lib = ctypes.CDLL("/usr/lib/system/libsystem_sandbox.dylib")
        lib.sandbox_check.restype = ctypes.c_int
        lib.sandbox_check.argtypes = [ctypes.c_int, ctypes.c_char_p, ctypes.c_int]
        return lib.sandbox_check(os.getpid(), None, 0) != 0
    except (OSError, AttributeError):  # the library or the symbol is not where it was
        return None


# --- how much room this machine has left -------------------------------------------

#: `vm_stat` counters that make up "could be handed to a new process" on macOS. There is
#: no `MemAvailable` here, so the figure is assembled: free pages, plus the two kinds the
#: kernel reclaims without asking anyone — inactive (Activity Monitor's "Cached Files")
#: and speculative read-ahead.
#:
#: `Pages purgeable` is deliberately NOT in this list. Measured 2026-09-10 on a 24 GB box:
#: free+active+inactive+speculative+wired+compressor came to 1505773 of 1572864 pages, and
#: adding purgeable (9392) does not close the 67091-page gap — so purgeable is a subset of
#: the partitions above, not a partition of its own, and counting it would double-count.
_DARWIN_AVAILABLE = ("Pages free", "Pages inactive", "Pages speculative")


def available_memory() -> int | None:
    """Bytes that could be given to a new process right now. None if we cannot tell.

    GRPH-842. Three answers, not two, for the same reason as `sandboxed()`: a host that
    cannot be asked must not read as a roomy one. The supervisor's gate treats `None` as
    "not measured" and does not bind, which is the behaviour the fleet has always had —
    but it says so, rather than spawning into an unknown and calling it fine.

    Stdlib only, and hand-rolled per platform rather than `psutil`, because PRD-22 D-e holds
    this package's install surface to its single dependency and `tests/test_packaging.py`
    fails if anything heavier appears. That is a requirement, not a preference, so the three
    branches below are the cost of it. (Named obliquely on purpose: `test_client.py`'s egress
    guard is a line grep and cannot tell a docstring from an import.)

    An estimate, and the reclaimable part is why: on both Linux and macOS the figure counts
    pages the kernel would have to reclaim before handing them over, and reclaiming is work
    rather than magic. `headroom.RESERVE` exists partly to pay for that.

    macOS: `vm_stat` and the page size from its own header — not a hardcoded 4096, which is
    wrong on every Apple Silicon machine (measured: 16384). Cross-checked at one instant
    against `top`, which printed "4344M unused" while `free + speculative` was 4342 MB.
    Linux: `MemAvailable` from `/proc/meminfo`, the kernel's own answer to this question.
    Windows: `GlobalMemoryStatusEx().ullAvailPhys`.
    """
    if WINDOWS:
        return _available_windows()
    if sys.platform == "darwin":
        return _available_darwin()
    return _available_proc()


def _available_proc() -> int | None:
    """`MemAvailable` in bytes. None on a kernel too old to publish it (pre-3.14)."""
    try:
        with open("/proc/meminfo", encoding="utf-8") as handle:
            for line in handle:
                if line.startswith("MemAvailable:"):
                    return int(line.split()[1]) * 1024
    except (OSError, ValueError, IndexError):
        return None
    return None


def _available_darwin() -> int | None:
    try:
        listed = subprocess.run(
            ["vm_stat"], capture_output=True, text=True, check=False,
        )
    except OSError:  # a sandbox that will not let us run it, same as process_start_token
        return None
    if listed.returncode != 0:
        return None
    return _parse_vm_stat(listed.stdout)


def _parse_vm_stat(text: str) -> int | None:
    """Sum `_DARWIN_AVAILABLE` from `vm_stat` output. None if the shape is not what we know.

    Split out so the parser can be tested against captured output on any platform — the
    branch above cannot run off macOS, and a parser nobody can exercise is a parser nobody
    has checked.
    """
    lines = text.splitlines()
    if not lines:
        return None
    head = lines[0]
    marker = "page size of "
    if marker not in head:
        return None
    try:
        page = int(head.split(marker, 1)[1].split()[0])
    except (IndexError, ValueError):
        return None
    if page <= 0:
        return None
    pages = 0
    seen = 0
    for line in lines[1:]:
        name, _, value = line.partition(":")
        if name.strip() not in _DARWIN_AVAILABLE:
            continue
        try:
            pages += int(value.strip().rstrip("."))
        except ValueError:
            return None
        seen += 1
    # A partial reading is refused rather than returned small. `vm_stat` losing a counter
    # would otherwise show up as a machine that is suddenly out of room, and the gate would
    # stop spawning for a reason nobody could see.
    if seen != len(_DARWIN_AVAILABLE):
        return None
    return pages * page


def _available_windows() -> int | None:
    try:
        import ctypes
        from ctypes import wintypes

        class _Status(ctypes.Structure):
            _fields_ = [
                ("dwLength", wintypes.DWORD),
                ("dwMemoryLoad", wintypes.DWORD),
                ("ullTotalPhys", ctypes.c_ulonglong),
                ("ullAvailPhys", ctypes.c_ulonglong),
                ("ullTotalPageFile", ctypes.c_ulonglong),
                ("ullAvailPageFile", ctypes.c_ulonglong),
                ("ullTotalVirtual", ctypes.c_ulonglong),
                ("ullAvailVirtual", ctypes.c_ulonglong),
                ("ullAvailExtendedVirtual", ctypes.c_ulonglong),
            ]

        status = _Status()
        status.dwLength = ctypes.sizeof(_Status)
        if not ctypes.windll.kernel32.GlobalMemoryStatusEx(ctypes.byref(status)):
            return None
        return int(status.ullAvailPhys)
    except (OSError, AttributeError, ValueError):  # pragma: no cover - Windows only
        return None


# --- who "this user" is ------------------------------------------------------------

def user_tag() -> str:
    """A per-user component for the state directory name.

    On Linux `/tmp` is shared, so the uid keeps two accounts on one host from silently
    contending for a lock. Windows hands each account its own temp directory already
    (measured: `C:\\Users\\Alex\\AppData\\Local\\Temp`), so the tag is belt-and-braces
    there rather than load-bearing — but it stays, because a directory whose name means
    something different per platform is worse than one that reads the same.
    """
    if not WINDOWS:
        return str(os.getuid())
    import getpass

    try:
        name = getpass.getuser()
    except Exception:  # pragma: no cover - no USERNAME and no password database
        return "user"
    return "".join(ch if ch.isalnum() or ch in "-_" else "_" for ch in name) or "user"


# --- whether a pid is still the process we spawned ----------------------------------

def pid_is_alive(pid: int) -> bool:
    """Whether this pid exists. Not whether it is the process we spawned — see
    `process_start_token` for the reuse check (P30 D7).
    """
    if WINDOWS:
        listed = subprocess.run(
            ["tasklist", "/FI", f"PID eq {pid}", "/NH"],
            capture_output=True, text=True, check=False,
        ).stdout
        return str(pid) in listed
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


def _proc_tool(
    argv: list[str], *, env: dict[str, str] | None = None,
) -> subprocess.CompletedProcess | None:
    """One bounded `ps`/`lsof` ask. None means the question was not answered.

    The tool missing, hanging past `PROC_TOOL_TIMEOUT`, or exiting non-zero are all
    the same answer: we could not look. The tool's output is never propagated into
    an exception or an event — command lines and environments can hold secrets
    (GRPH-3294).

    `env` is for the `ps lstart` call only. That rendering follows the reader's
    timezone and locale, so the start token is read under TZ=UTC and LC_ALL=C
    (GRPH-3298). The same override on every call is wrong: macOS `lsof` in the C
    locale writes non-ASCII path bytes as ``\\xNN``, and `process_cwds` then misses
    a worktree under such a path. Other calls inherit the process environment.
    """
    kwargs: dict = {}
    if env is not None:
        kwargs["env"] = env
    try:
        listed = subprocess.run(
            argv, capture_output=True, check=False, timeout=PROC_TOOL_TIMEOUT,
            **kwargs,
        )
    except (OSError, subprocess.TimeoutExpired):
        return None
    if listed.returncode != 0:
        return None
    # A process name can hold bytes that are not valid UTF-8 (the kernel cuts comm
    # at 15 bytes, possibly inside a character). Decoding strictly raised out of a
    # host-wide listing and stopped every reap (GRPH-3298).
    if isinstance(listed.stdout, bytes):
        listed.stdout = listed.stdout.decode("utf-8", "replace")
    if isinstance(listed.stderr, bytes):
        listed.stderr = listed.stderr.decode("utf-8", "replace")
    return listed


def pid_zombie_status(pid: int) -> bool | None:
    """True for an unreaped exit, False for a live process, None on a failed lookup.

    `pid_is_alive` is still true here: `kill(pid, 0)` succeeds on a zombie.
    The process has already closed its file descriptors, so a flock it held is
    gone. A caller waiting for the pid to disappear is waiting for a parent it
    does not have.
    """
    if WINDOWS or pid <= 0:
        return False
    listed = _proc_tool(["ps", "-o", "state=", "-p", str(pid)])
    if listed is None or not listed.stdout.strip():
        return None
    return listed.stdout.strip().startswith("Z")


def pid_is_zombie(pid: int) -> bool:
    """Whether the process is known to be a zombie."""
    return pid_zombie_status(pid) is True


@dataclass(frozen=True)
class CommandLookup:
    """The answer to a command-line lookup, and why it failed when it did.

    A bare None cannot tell a caller whether a lookup timed out, could not start,
    exited non-zero, or ran and answered empty (GRPH-3724). The takeover refusal
    has to name which happened, so the reason is kept rather than collapsed into
    "could not read".
    """

    command: str | None
    #: One entry per failed ask, e.g. "powershell timed out" or "wmic answered
    #: empty". Empty when the lookup returned a command or was never asked.
    failures: tuple[str, ...] = ()

    def failure_summary(self) -> str:
        return "; ".join(self.failures)


def lookup_process_command(pid: int) -> CommandLookup:
    """The command line of `pid`, or why it could not be read.

    A command of None is not "this is not gbfleet". A caller that would stop the
    process has to treat "I could not look" as a reason not to, because a
    recycled pid is alive too and killing it on a hunch is how a lock reclaim
    destroys an unrelated process.
    """
    if pid <= 0:
        return CommandLookup(None)
    if WINDOWS:
        return _windows_command_lookup(pid)
    listed = _proc_tool(["ps", "-ww", "-o", "command=", "-p", str(pid)])
    if listed is None:
        return CommandLookup(None)
    text = listed.stdout.strip()
    return CommandLookup(text or None)


def process_command(pid: int) -> str | None:
    """The command line of `pid`, or None when it cannot be read.

    The short form of `lookup_process_command` for callers that do not report
    why the lookup failed. None still means "could not look", never "not gbfleet".
    """
    return lookup_process_command(pid).command


#: What Windows's native query returned for `process_command`. The PROCESSINFOCLASS
#: value ProcessCommandLineInformation (60) is documented in the Windows WDK/SDK
#: headers and has been available since Windows 8.1; `NtQueryInformationProcess`
#: fills a caller buffer with a UNICODE_STRING followed by its command-line text.
if WINDOWS:  # pragma: no cover - exercised on the box, not on the CI host
    class _UNICODE_STRING(ctypes.Structure):
        _fields_ = [
            ("Length", ctypes.c_ushort),
            ("MaximumLength", ctypes.c_ushort),
            ("Buffer", ctypes.c_void_p),
        ]

    _PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
    _ProcessCommandLineInformation = 60
    _STATUS_INFO_LENGTH_MISMATCH = 0xC0000004
    _STATUS_BUFFER_TOO_SMALL = 0xC0000023
    _NATIVE_LOOKUP_MAX_BYTES = 1 << 20  # a Windows command line is at most 32K chars

    def _windows_native_command_line(pid: int) -> tuple[str | None, str | None]:
        """Ask the kernel for the command line, without starting PowerShell.

        Returns `(command, failure)`. `(None, None)` means the native query is
        not available on this host, so the caller can fall back without recording
        a failure it did not have.
        """
        try:
            ntdll = ctypes.WinDLL("ntdll", use_last_error=True)
        except OSError as exc:
            return None, f"native lookup could not start ({exc})"
        query = ntdll.NtQueryInformationProcess
        query.argtypes = [
            wintypes.HANDLE, ctypes.c_ulong, ctypes.c_void_p, ctypes.c_ulong,
            ctypes.POINTER(ctypes.c_ulong),
        ]
        query.restype = ctypes.c_int32
        _KERNEL32.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
        _KERNEL32.OpenProcess.restype = wintypes.HANDLE
        _KERNEL32.CloseHandle.argtypes = [wintypes.HANDLE]
        _KERNEL32.CloseHandle.restype = wintypes.BOOL

        handle = _KERNEL32.OpenProcess(_PROCESS_QUERY_LIMITED_INFORMATION, False, pid)
        if not handle:
            return None, f"native lookup could not open process (winerror {ctypes.get_last_error()})"
        try:
            required = ctypes.c_ulong(0)
            status = query(handle, _ProcessCommandLineInformation, None, 0, ctypes.byref(required))
            size = required.value or 4096
            for _ in range(3):
                if size > _NATIVE_LOOKUP_MAX_BYTES:
                    size = _NATIVE_LOOKUP_MAX_BYTES
                buffer = ctypes.create_string_buffer(size)
                status = query(
                    handle, _ProcessCommandLineInformation, buffer, size,
                    ctypes.byref(required),
                )
                if (status & 0xFFFFFFFF) not in (
                    _STATUS_INFO_LENGTH_MISMATCH, _STATUS_BUFFER_TOO_SMALL,
                ):
                    break
                if required.value <= size:
                    break
                size = required.value
            if status != 0:
                return None, f"native lookup exited non-zero (status 0x{status & 0xFFFFFFFF:08x})"
            header = ctypes.cast(buffer, ctypes.POINTER(_UNICODE_STRING)).contents
            if not header.Length or not header.Buffer:
                return None, "native lookup answered empty"
            address = header.Buffer or (ctypes.addressof(buffer) + ctypes.sizeof(_UNICODE_STRING))
            text = ctypes.wstring_at(address, header.Length // 2)
            if not text:
                return None, "native lookup answered empty"
            return text, None
        finally:
            _KERNEL32.CloseHandle(handle)

else:
    def _windows_native_command_line(pid: int) -> tuple[str | None, str | None]:
        """Unavailable off Windows; tests that patch WINDOWS fall through to the CLI path."""
        return None, None


def _windows_command_lookup(pid: int) -> CommandLookup:
    """`lookup_process_command` on Windows: native query, then CIM and `wmic`.

    The native kernel query is tried first so a live holder's command line does
    not depend on starting a cold PowerShell within its timeout on a loaded
    runner (GRPH-3724). PowerShell and `wmic` remain as the fallback for a host
    where the native query fails or is unavailable.

    Every failed ask keeps its reason — timed out, could not start, exited
    non-zero, or answered empty — so the takeover refusal can say which happened
    instead of collapsing them all into "could not read" (GRPH-3724).

    `wmic` alone was the first version, and it is gone from current Windows
    (removed from Windows 11 24H2 and the GitHub `windows-latest` image), so the
    lookup raised FileNotFoundError, answered None, and an idle holder was never
    reclaimed there (GRPH-1056). `Win32_Process.CommandLine` through
    `Get-CimInstance` is the same data from a cmdlet every supported Windows
    ships. `wmic` stays as the fallback for a host where PowerShell is blocked.
    """
    failures: list[str] = []
    native, native_failure = _windows_native_command_line(pid)
    if native:
        return CommandLookup(native)
    if native_failure:
        failures.append(native_failure)

    attempts = (
        ("powershell", ["powershell", "-NoProfile", "-NonInteractive", "-Command",
                        f"(Get-CimInstance Win32_Process -Filter 'ProcessId={pid}').CommandLine"]),
        ("wmic", ["wmic", "process", "where", f"ProcessId={pid}", "get", "CommandLine",
                  "/value"]),
    )
    # One empty answer is not "this process has no command line" (GRPH-2180).
    # The CIM query fails transiently on a loaded host (a WMI provider error
    # prints nothing and exits 0; a cold PowerShell can miss its timeout), and
    # with `wmic` gone there is no second source, so a single try answered
    # None for a live gbfleet holder and the idle reclaim left it running.
    # Asking again does not loosen anything: the caller still requires the
    # answer to name gbfleet.
    for round_no in range(WINDOWS_COMMAND_LOOKUP_ROUNDS):
        if round_no:
            time.sleep(WINDOWS_COMMAND_LOOKUP_PAUSE)
        for tool, argv in attempts:
            try:
                listed = subprocess.run(
                    argv, capture_output=True, text=True, check=False, timeout=30,
                )
            except subprocess.TimeoutExpired:
                failures.append(f"{tool} timed out")
                continue
            except OSError:
                failures.append(f"{tool} could not start")
                continue
            if listed.returncode != 0:
                failures.append(f"{tool} exited non-zero ({listed.returncode})")
                continue
            text = (listed.stdout or "").strip()
            if tool == "wmic":
                text = _wmic_value(text, "CommandLine")
            if not text:
                failures.append(f"{tool} answered empty")
                continue
            return CommandLookup(text, tuple(failures))
    return CommandLookup(None, tuple(failures))


def _wmic_value(text: str, key: str) -> str:
    """The value of `key=` in `wmic ... /value` output, all of it.

    A command line can hold newlines (`python -c` with a multi-line script),
    and `/value` prints them as they are. Keeping only the `key=` line kept the
    first line of the script, which need not name gbfleet (GRPH-2180).
    """
    lines = text.splitlines()
    for at, line in enumerate(lines):
        if line.startswith(f"{key}="):
            rest = [line.split("=", 1)[1], *lines[at + 1:]]
            return "\n".join(rest).strip()
    return ""


def who_holds_file_check(path: Path) -> str:
    """The check a person runs when a lock file's pid is dead and the flock is not.

    `gbfleet mcp` names this in the refusal (GRPH-2728). The pid in the file is
    not the process that has the byte locked — a sweep, or anything else that
    took the flock without writing its own record — and the reader has to be
    told how to ask the kernel who does. POSIX has `lsof`. Windows does not;
    naming `lsof` there would send them to a command the host does not have.
    """
    if WINDOWS:
        return f"which process has {path} open"
    return f"lsof {path}"


def pid_has_path_open(pid: int, path: Path) -> bool | None:
    """Whether `pid` has `path` open. None means the question could not be asked.

    Idle takeover stops the process named in the lock file. That pid can have
    been reused by then, and the flock can be held by somebody else (a sweep
    guarding a crash record). "Alive and named gbfleet" is not "this is the
    holder". An open file descriptor on this lock file is. None is the third
    answer — Windows has no cheap way to ask — and the caller must not treat
    it as yes.
    """
    if pid <= 0:
        return False
    target = str(Path(path).resolve())
    if WINDOWS:
        return None
    proc_fd = Path(f"/proc/{pid}/fd")
    if proc_fd.is_dir():
        try:
            entries = list(proc_fd.iterdir())
        except OSError:
            return None
        for entry in entries:
            try:
                pointed = os.readlink(entry)
            except OSError:
                continue
            if pointed == target or pointed == str(path):
                return True
        return False
    try:
        listed = subprocess.run(
            ["lsof", "-n", "-P", "-p", str(pid), "-F", "n"],
            capture_output=True, text=True, check=False, timeout=PROC_TOOL_TIMEOUT,
        )
    except (OSError, subprocess.TimeoutExpired):
        return None
    if listed.returncode not in (0, 1):
        return None
    names = [line[1:] for line in listed.stdout.splitlines() if line.startswith("n")]
    if not names and listed.returncode != 0:
        return None
    return target in names or str(path) in names


def end_pid(pid: int, sig: int | None = None) -> None:
    """Stop this one process. Not the children it spawned.

    A supervisor's children are supposed to outlive it: the next supervisor
    adopts them. `killpg` and `taskkill /T` would destroy that work, so this
    signal goes to the pid alone. Refuses to signal this process — a lock
    reclaim that kills its caller cannot report what it did.

    `sig` defaults to SIGKILL, resolved in the POSIX branch: Windows' signal
    module has no SIGKILL, so naming it in the signature broke importing this
    module there — every fleet test that imports it failed collection on the
    Windows CI legs. The worktree sweep passes SIGTERM first and the default
    only to what outlives a bounded wait (GRPH-3294); Windows has no graceful
    equivalent here, `taskkill /F` is the whole answer, and `sig` is not read.
    """
    if pid <= 0 or pid == os.getpid():
        return
    if WINDOWS:
        subprocess.run(
            ["taskkill", "/PID", str(pid), "/F"],
            capture_output=True, check=False,
        )
        return
    try:
        os.kill(pid, signal.SIGKILL if sig is None else sig)
    except (ProcessLookupError, PermissionError, OSError):
        return


def process_start_token(pid: int) -> str | None:
    """Opaque token that changes if this pid is reused. None if we cannot tell.

    Adoption needs this: `os.kill(pid, 0)` is true of a reused pid too. A missing
    token on a live pid is unadoptable — we cannot tell live from reused (P30 D7).
    A sandbox that refuses `ps`/`wmic` is that case, not a crash.

    The token is tagged with the format it was read in (`utc:` for the normalized
    `ps lstart`), because the comparison must not change with the reader's timezone
    or locale (GRPH-3298): this one `ps` runs under TZ=UTC and LC_ALL=C. Other
    `ps` and `lsof` calls do not — macOS `lsof` in the C locale escapes non-ASCII
    paths, and a cwd would then miss its worktree. A token in a format the reader
    cannot compare counts as unknown, not as a reused pid. Roster files written by
    older supervisors carry untagged `lstart` text; `start_tokens_match` alone answers
    unknown for those, and `process_identity_match(read_legacy=True)` re-reads the start
    time in that older form (`legacy_start_token`) so the child can still be adopted
    (GRPH-3302).
    """
    if WINDOWS:
        try:
            listed = subprocess.run(
                ["wmic", "process", "where", f"ProcessId={pid}", "get", "CreationDate",
                 "/value"],
                capture_output=True, text=True, check=False, timeout=PROC_TOOL_TIMEOUT,
            )
        except (OSError, subprocess.TimeoutExpired):
            return None
        for line in listed.stdout.splitlines():
            if line.startswith("CreationDate=") and line.strip() != "CreationDate=":
                return line.strip()
        return None
    listed = _proc_tool(
        ["ps", "-o", "lstart=", "-p", str(pid)],
        env={**os.environ, "TZ": "UTC", "LC_ALL": "C"},
    )
    if listed is None:
        return None
    token = listed.stdout.strip()
    return "utc:" + token if token else None


def legacy_start_token(pid: int) -> str | None:
    """The start time read the way fleet 0.18.78rc23 read it (GRPH-3302).

    rc23 ran `ps -o lstart=` with NO `TZ`/`LC_ALL` override and stored the text untagged,
    so it rendered in the reader's own timezone and locale. To compare a roster token rc23
    wrote, the current start time must be read in that same form — the normalized `utc:`
    reading is a different string for the same instant. None when the host cannot answer.

    On Windows rc23 used the same untagged `wmic CreationDate` line `process_start_token`
    still returns, so there is nothing to re-read differently.
    """
    if WINDOWS:
        return process_start_token(pid)
    listed = _proc_tool(["ps", "-o", "lstart=", "-p", str(pid)])
    if listed is None:
        return None
    token = listed.stdout.strip()
    return token or None


def _start_token_format(token: str) -> str:
    for tag in ("proc:", "utc:"):
        if token.startswith(tag):
            return tag
    return "legacy"


def start_tokens_match(recorded: str | None, current: str | None) -> bool | None:
    """Whether two start tokens name the same process. None when they cannot be compared.

    True/False only for two tokens in the same format; a missing token, or two
    different formats (an older supervisor's untagged `lstart` text against a
    tagged reading), is unknown — and a caller that would signal or drop a live
    pid on a mismatch must treat unknown as "do not" (GRPH-3298).
    """
    if not recorded or not current:
        return None
    if _start_token_format(recorded) != _start_token_format(current):
        return None
    return recorded == current


def process_identity_match(
    pid: int, recorded: str | None, current: str | None, marker: str,
    *, read_legacy: bool = False,
) -> bool | None:
    """Check a live pid at takeover and on later polls (GRPH-3298).

    A matching token needs no environment read. Otherwise the child's unique marker
    can still prove identity. If the environment is temporarily unreadable, leave
    identity unknown rather than treating a changed reading as proof of reuse.
    Windows has no environment reader and uses the creation token alone.

    `read_legacy` (GRPH-3302) additionally compares an untagged rc23 start token by
    re-reading the start time in rc23's own form (`legacy_start_token`). Adoption and the
    arbiter watcher pass it so a child started by the previous fleet version is still
    recognised; `AttachedProcess.poll` leaves it off so an incomparable token on a later
    poll stays unknown rather than reading as exit (GRPH-3298).
    """
    match = start_tokens_match(recorded, current)
    if match is None and read_legacy and recorded and _start_token_format(recorded) == "legacy":
        legacy = legacy_start_token(pid)
        if legacy is not None:
            match = recorded == legacy
    if match is True or not marker or WINDOWS:
        return match
    carries = process_env_marker(pid)
    if carries is None:
        return None
    if carries == marker:
        return True
    return match


def process_has_controlling_tty(pid: int) -> bool | None:
    """Whether `pid` has a controlling terminal. None when the question cannot be asked.

    A process with a controlling terminal is somebody's interactive session — a
    person's shell can inherit the child marker through a tmux server the child
    started — and is left running even when it carries the marker (GRPH-3298).
    Linux reads tty_nr (field 7) from `/proc/<pid>/stat`; elsewhere `ps -o tty=`
    answers `?`/`??`/`-` for no terminal.
    """
    if pid <= 0 or WINDOWS:
        return None
    if Path("/proc").is_dir():
        try:
            text = Path(f"/proc/{pid}/stat").read_bytes().decode("utf-8", "replace")
            fields = text.rsplit(")", 1)[1].split()
            return fields[4] != "0"
        except (OSError, IndexError):
            return None
    listed = _proc_tool(["ps", "-o", "tty=", "-p", str(pid)])
    if listed is None:
        return None
    text = listed.stdout.strip()
    if not text:
        return None
    return text not in ("?", "??", "-")


# --- reading where a process works, so a reap can stop what a child left behind ------
#
# GRPH-3289. A child that starts a dev server in the background and exits leaves it
# running. The vendor's shell puts that server in its OWN session, so the group signal
# in `_signal_group_posix` cannot reach it, and it keeps writing into the worktree after
# the worktree is removed — the folder is left behind and blocks the item's rework. The
# one thing that still identifies the server is its working directory: inside the tree
# the child used. These primitives read that so `worktree.reap` can stop the leak before
# it removes the folder.

def cwd_sweep_supported() -> bool:
    """Whether this platform can read a process's working directory at all.

    Windows has no cheap answer — the same reason `pid_has_path_open` returns None there
    — so the sweep is skipped rather than guessed at, and the skip is reported. POSIX
    reads it from `/proc` where that exists, else from `lsof`.
    """
    if WINDOWS:
        return False
    return Path("/proc").is_dir() or shutil.which("lsof") is not None


def own_live_pids() -> list[int] | None:
    """Live pids this user owns — the only ones a child of this supervisor could have
    started, and the only ones it may signal.

    A process owned by somebody else cannot be the ended child's (the child ran as this
    user) and cannot be signalled by this supervisor, so it is not a candidate and is not
    named as uncertain. Without this, kernel threads and other users' daemons — whose
    working directories this user cannot read — would fill every sweep's uncertain list
    with processes nobody could act on.

    None when the listing failed or timed out (GRPH-3294): a failed `ps` used to answer
    an empty list, which read as a clean sweep — nothing stopped, nothing uncertain, no
    event. Empty when the platform cannot enumerate (Windows).
    """
    if WINDOWS:
        return []
    me = os.getuid()
    proc = Path("/proc")
    if proc.is_dir():
        out = []
        for entry in proc.iterdir():
            if not entry.name.isdigit():
                continue
            try:
                if entry.stat().st_uid == me:
                    out.append(int(entry.name))
            except OSError:
                continue
        return sorted(out)
    listed = _proc_tool(["ps", "-axo", "pid=,uid="])
    if listed is None:
        return None
    out = []
    for line in listed.stdout.splitlines():
        parts = line.split()
        if len(parts) != 2:
            continue
        try:
            pid, uid = int(parts[0]), int(parts[1])
        except ValueError:
            continue
        if uid == me:
            out.append(pid)
    return sorted(out)


def process_cwds(pids) -> dict[int, str] | None:
    """The working directories of `pids` that can be read, keyed by pid.

    A pid missing from the result is one whose working directory could NOT be read — not
    one that is outside every worktree. The caller must treat the absence as "I could not
    look" and leave that process running, the same rule `process_command` lives by.

    None when the whole listing failed or timed out (GRPH-3294) — distinct from an empty
    dict, which is "nothing was asked". A failed `lsof` used to answer {}, and the sweep
    then named every candidate as uncertain with its full command line in one event.

    Linux reads `/proc/<pid>/cwd` per pid. macOS has no `/proc`, so one `lsof` call lists
    the cwd of every process it can read, which is both faster than one call per pid and
    the same answer. The extra `f` field line `lsof -d cwd` emits is ignored.
    """
    wanted = {p for p in pids if p > 0}
    if WINDOWS or not wanted:
        return {}
    if Path("/proc").is_dir():
        out = {}
        for pid in sorted(wanted):
            try:
                out[pid] = os.readlink(f"/proc/{pid}/cwd")
            except OSError:
                continue
        return out
    listed = _proc_tool(["lsof", "-a", "-d", "cwd", "-F", "pn"])
    if listed is None:
        return None
    out = {}
    pid = None
    for line in listed.stdout.splitlines():
        if line.startswith("p"):
            try:
                pid = int(line[1:])
            except ValueError:
                pid = None
        elif line.startswith("n") and pid is not None and pid in wanted:
            out[pid] = line[1:]
    return out


def _ppid_from_stat(text: str) -> int | None:
    """The ppid field of a `/proc/<pid>/stat` line.

    `comm` sits in parentheses and may itself contain spaces and parentheses, so
    the fields after the last `)` are what is stable: state, then ppid.
    """
    end = text.rfind(")")
    if end < 0:
        return None
    fields = text[end + 1:].split()
    if len(fields) < 2:
        return None
    try:
        return int(fields[1])
    except ValueError:
        return None


def process_parents() -> dict[int, int] | None:
    """Every pid whose parent this user can read, mapped to that parent.

    A pid absent from the result is one whose parent could not be read. Callers
    walking "does this belong to a live child" must treat that absence as "I
    could not tell", not as "it does not belong to one" — the same rule
    `process_cwds` lives by. The map is the whole table, not a requested subset:
    a walk has to step through ancestors the caller did not name, including ones
    this user does not own, and a chain that stops at the edge of the request
    would read as unreadable for a process whose parent is simply outside it.

    None when the listing failed or timed out (GRPH-3294), so a failed `ps`
    cannot read as an empty-but-successful table.

    Linux reads `/proc/<pid>/stat`. macOS has no `/proc`, so one `ps` lists
    every pid and its parent. Windows has no sweep (see `cwd_sweep_supported`),
    and this answers nothing there rather than guessing.
    """
    if WINDOWS:
        return {}
    proc = Path("/proc")
    if proc.is_dir():
        out: dict[int, int] = {}
        for entry in proc.iterdir():
            if not entry.name.isdigit():
                continue
            try:
                # comm can hold bytes cut inside a multi-byte character; a strict
                # decode raised and stopped the whole listing (GRPH-3298).
                text = (entry / "stat").read_bytes().decode("utf-8", "replace")
            except OSError:
                continue
            ppid = _ppid_from_stat(text)
            if ppid is not None:
                out[int(entry.name)] = ppid
        return out
    listed = _proc_tool(["ps", "-axo", "pid=,ppid="])
    if listed is None:
        return None
    out = {}
    for line in listed.stdout.splitlines():
        parts = line.split()
        if len(parts) != 2:
            continue
        try:
            pid, ppid = int(parts[0]), int(parts[1])
        except ValueError:
            continue
        out[pid] = ppid
    return out


def _marker_from_environ(raw: bytes) -> str:
    prefix = (CHILD_MARKER_ENV + "=").encode()
    for entry in raw.split(b"\0"):
        if entry.startswith(prefix):
            return entry[len(prefix):].decode("utf-8", "replace")
    return ""


def _darwin_env_marker(pid: int) -> str | None:
    """Read the same kernel record as macOS ps, before it flattens the strings.

    A space in another variable's value can introduce a convincing marker in
    `ps -E` output. KERN_PROCARGS2 preserves the NUL boundaries and the argument
    count, so even an argument spelling the marker exactly gives no proof.
    """
    import ctypes

    try:
        sysctl = ctypes.CDLL(None).sysctl
    except (OSError, AttributeError):
        return None
    mib = (ctypes.c_int * 3)(1, 49, pid)  # CTL_KERN, KERN_PROCARGS2, pid
    size = ctypes.c_size_t()
    if sysctl(mib, len(mib), None, ctypes.byref(size), None, 0) != 0:
        return None
    buffer = ctypes.create_string_buffer(size.value)
    if sysctl(mib, len(mib), buffer, ctypes.byref(size), None, 0) != 0:
        return None

    # Native int argc, then the executable path padded to pointer alignment,
    # argc NUL-terminated arguments, then the environment. Skip only the path
    # padding: an empty argv[0] or other empty argument still counts.
    raw = buffer.raw[:size.value]
    header_size = ctypes.sizeof(ctypes.c_int)
    argc = int.from_bytes(raw[:header_size], sys.byteorder, signed=True)
    strings = raw[header_size:]
    path_size = strings.find(b"\0") + 1
    if argc <= 0 or path_size <= 1:
        return None
    alignment = ctypes.sizeof(ctypes.c_void_p)
    argv_start = path_size + (-path_size % alignment)
    if strings[path_size:argv_start].strip(b"\0"):
        return None
    fields = strings[argv_start:].split(b"\0", argc)
    if len(fields) <= argc:
        return None
    # The kernel's apple strings follow the environment after an empty entry.
    # For protected binaries such as /bin/sleep, macOS can return just argv
    # even with a marker set. A missing environment is unreadable, not empty.
    environ, terminator, _ = fields[-1].partition(b"\0\0")
    return _marker_from_environ(environ) if terminator else None


def process_env_marker(pid: int) -> str | None:
    """The child marker in `pid`'s environment, if it carries one (GRPH-3294).

    The value when the marker is there; "" when the environment was readable and
    carries no marker; None when it could not be read at all. Only the marker is
    ever returned: the rest of the environment is never logged, stored or put in
    an exception, because it can hold secrets.
    """
    if pid <= 0 or WINDOWS:
        return None
    if sys.platform == "darwin":
        return _darwin_env_marker(pid)
    try:
        raw = Path(f"/proc/{pid}/environ").read_bytes()
    except OSError:
        return None
    return _marker_from_environ(raw)


def process_name(pid: int) -> str | None:
    """The program name of `pid` — never its arguments (GRPH-3294).

    Events name processes by pid and program name only. A full command line can
    hold secrets, and one failed sweep named about 520 processes with theirs in a
    single 155 KB event. None when the name could not be read.
    """
    if pid <= 0 or WINDOWS:
        return None
    if Path("/proc").is_dir():
        try:
            return Path(f"/proc/{pid}/comm").read_bytes().decode("utf-8", "replace").strip() or None
        except OSError:
            return None
    listed = _proc_tool(["ps", "-o", "comm=", "-p", str(pid)])
    if listed is None:
        return None
    text = listed.stdout.strip()
    if not text:
        return None
    return Path(text).name or None


# --- controlling a process AND everything it spawned -------------------------------

def spawn_kwargs() -> dict:
    """Extra `Popen` arguments that put the child at the head of its own group.

    POSIX: its own session, so `killpg` reaches the helpers it spawns.
    Windows: its own process group, so a CTRL_BREAK reaches them. The job object that
    does the actual killing is attached after the fact by `ProcessTree`.
    """
    if not WINDOWS:
        return {"start_new_session": True}
    return {"creationflags": subprocess.CREATE_NEW_PROCESS_GROUP}


class ProcessTree:
    """A spawned process and its descendants, as one thing that can be signalled.

    Constructed immediately after `Popen` returns. On Windows that leaves a race: a
    child that spawns a helper before it is assigned to the job would leave that helper
    outside it. The window is the microseconds between `CreateProcess` returning and the
    next Python statement, and a vendor CLI does not start helpers that fast — but it is
    a window, and closing it properly needs `PROC_THREAD_ATTRIBUTE_JOB_LIST`, which
    `subprocess` does not expose. Said plainly rather than left for someone to discover.
    """

    def __init__(
        self, process: subprocess.Popen, *, attached: bool = False, own_group: bool = False
    ) -> None:
        self.process = process
        self._job = None
        # GRPH-2484. Whether this pid leads its own console process group — i.e. it was
        # started with `spawn_kwargs()` and this code SAW that happen. Windows offers no
        # way to ask a pid afterwards, so it is declared by the one caller that knows,
        # and never assumed. An adopted pid cannot be vouched for (whoever started it may
        # not have used the flag, and the pid may since have been reused), so `attached`
        # overrides it.
        self.own_group = own_group and not attached
        # An adopted pid is already in the job its original supervisor made (or in
        # none). Assigning it here would fail or steal; stop() then falls back to
        # signalling the pid (P30 D7).
        if WINDOWS and not attached:
            self._job = _make_job()
            if self._job is not None:
                _assign(self._job, process.pid)

    @property
    def pid(self) -> int:
        return self.process.pid

    def terminate(self) -> None:
        """Ask the tree to stop, giving it a chance to flush and exit."""
        if not WINDOWS:
            _signal_group_posix(self.pid, signal.SIGTERM)
            return
        if not self.own_group:
            # GRPH-2484. `os.kill(pid, CTRL_BREAK_EVENT)` is GenerateConsoleCtrlEvent,
            # which addresses a process GROUP. Given a pid that leads no group it does
            # not fail: the event goes to every process on the console — the
            # supervisor, its siblings, the shell, and in CI the pytest runner and its
            # xdist workers, which then die with 0xC000013A and no failing test. The
            # Windows twin of `WouldSignalOurselves`. Skipping the courtesy leaves
            # `kill()`, which is the guaranteed path, to do the stopping.
            return
        if self.process.poll() is not None:
            # GRPH-3750. The child led its own group and has exited, so that group
            # is gone. GenerateConsoleCtrlEvent on a group id that no longer has a
            # live member does not fail closed: conhost can leave the ctrl flags
            # set, and the next dispatch goes to every process on the console
            # (microsoft/terminal#335), the same way a pid that never led a group
            # does (GRPH-2484). The pid is not reused here. Popen still holds the
            # process handle, and Windows keeps the pid until the last handle
            # closes. There is nothing left to stop, so send nothing.
            return
        try:
            os.kill(self.pid, signal.CTRL_BREAK_EVENT)
        except (OSError, ProcessLookupError):
            # No console to break, or already gone. Not fatal: `kill` is guaranteed and
            # is what the caller escalates to. A graceful stop is a courtesy.
            pass

    def kill(self) -> None:
        """Stop the tree now. This one must not fail quietly."""
        if not WINDOWS:
            _signal_group_posix(self.pid, signal.SIGKILL)
            return
        if self._job is not None and _terminate_job(self._job):
            return
        # No job (or terminating it failed): fall back to walking the tree by pid. This
        # only works while the leader is still alive — measured — so it is the fallback
        # and not the mechanism.
        subprocess.run(
            ["taskkill", "/PID", str(self.pid), "/T", "/F"],
            capture_output=True,
            check=False,
        )

    def close(self) -> None:
        """Release the job handle. Does NOT kill the tree: no KILL_ON_JOB_CLOSE."""
        if self._job is not None:
            _close_handle(self._job)
            self._job = None


class WouldSignalOurselves(RuntimeError):
    """The target process group contains this process. Refused."""


def _signal_group_posix(pid: int, sig: int) -> None:
    try:
        group = os.getpgid(pid)
    except ProcessLookupError:
        # Gone between the liveness check and the signal. Not an error: a worker
        # exiting on its own is the normal end of its life (D-c).
        return

    # A child that is not its own group leader is in OUR group, and `killpg` would then
    # reach this supervisor, every sibling worker, and the shell that launched it. That
    # is not a hypothetical: it is what a regression in `spawn_kwargs` produces, and the
    # symptom is the whole session dying with no output to explain it — which is how it
    # was found twice while building this.
    #
    # Refusing leaks one process. Not refusing destroys the fleet and the operator's
    # terminal. So it refuses, loudly: a worker that will not die is a visible problem,
    # and a supervisor that killed itself cannot report anything at all.
    if group == os.getpgid(0):
        raise WouldSignalOurselves(
            f"refusing to send signal {sig} to process group {group}: it is this "
            f"process's own group, so pid {pid} was never put in a session of its own. "
            "Signalling it would kill this supervisor, its other children, and whatever "
            "launched it. Check that `spawn_kwargs()` reached Popen."
        )

    try:
        os.killpg(group, sig)
    except ProcessLookupError:
        pass


if WINDOWS:  # pragma: no cover - exercised on the box, not on the CI host
    _JobObjectExtendedLimitInformation = 9
    _PROCESS_SET_QUOTA = 0x0100
    _PROCESS_TERMINATE = 0x0001

    class _IO_COUNTERS(ctypes.Structure):
        _fields_ = [(n, ctypes.c_ulonglong) for n in (
            "ReadOperationCount", "WriteOperationCount", "OtherOperationCount",
            "ReadTransferCount", "WriteTransferCount", "OtherTransferCount")]

    class _BASIC_LIMITS(ctypes.Structure):
        _fields_ = [
            ("PerProcessUserTimeLimit", ctypes.c_longlong),
            ("PerJobUserTimeLimit", ctypes.c_longlong),
            ("LimitFlags", wintypes.DWORD),
            ("MinimumWorkingSetSize", ctypes.c_size_t),
            ("MaximumWorkingSetSize", ctypes.c_size_t),
            ("ActiveProcessLimit", wintypes.DWORD),
            ("Affinity", ctypes.c_void_p),
            ("PriorityClass", wintypes.DWORD),
            ("SchedulingClass", wintypes.DWORD),
        ]

    class _EXTENDED_LIMITS(ctypes.Structure):
        _fields_ = [
            ("BasicLimitInformation", _BASIC_LIMITS),
            ("IoInfo", _IO_COUNTERS),
            ("ProcessMemoryLimit", ctypes.c_size_t),
            ("JobMemoryLimit", ctypes.c_size_t),
            ("PeakProcessMemoryUsed", ctypes.c_size_t),
            ("PeakJobMemoryUsed", ctypes.c_size_t),
        ]

    def _make_job():
        handle = _KERNEL32.CreateJobObjectW(None, None)
        if not handle:
            return None
        if JOB_LIMIT_FLAGS:
            info = _EXTENDED_LIMITS()
            info.BasicLimitInformation.LimitFlags = JOB_LIMIT_FLAGS
            _KERNEL32.SetInformationJobObject(
                wintypes.HANDLE(handle),
                _JobObjectExtendedLimitInformation,
                ctypes.byref(info),
                ctypes.sizeof(info),
            )
        return handle

    def _assign(job, pid: int) -> bool:
        rights = _PROCESS_SET_QUOTA | _PROCESS_TERMINATE
        process = _KERNEL32.OpenProcess(rights, False, pid)
        if not process:
            return False
        try:
            return bool(
                _KERNEL32.AssignProcessToJobObject(wintypes.HANDLE(job),
                                                   wintypes.HANDLE(process))
            )
        finally:
            _KERNEL32.CloseHandle(wintypes.HANDLE(process))

    def _terminate_job(job) -> bool:
        return bool(_KERNEL32.TerminateJobObject(wintypes.HANDLE(job), 1))

    def _close_handle(handle) -> None:
        _KERNEL32.CloseHandle(wintypes.HANDLE(handle))

else:
    def _make_job():  # pragma: no cover - never called off Windows
        return None

    def _assign(job, pid: int) -> bool:  # pragma: no cover
        return False

    def _terminate_job(job) -> bool:  # pragma: no cover
        return False

    def _close_handle(handle) -> None:  # pragma: no cover
        return None
