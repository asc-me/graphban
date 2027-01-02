"""`gbfleet review-test`: the one way a security reviewer runs the project's own code (GRPH-3797,
GRPH-P165 "The reviewer").

A local test gets a temporary database and nothing else: no network, no key, no password and no
other secret, a write area that is its own temporary folder, and 5 minutes. A limit this host
cannot apply means the test does not run; a limit the test hit means it was stopped. Either way
the result is `not verified` and names the limit, never a pass.

Sabotage: add `--share-net` after `--unshare-all` and `test_a_network_connection_is_stopped`
fails; drop the `env` scrub in `run_limited` and `test_a_secret_in_the_environment_is_not_seen`
fails; empty `SECRET_DIRS` and `test_a_key_file_in_a_home_directory_is_not_readable` fails;
bind the whole of `/` read-write and `test_a_write_outside_the_temporary_folder_is_stopped`
fails; drop the `os.killpg` and `test_a_test_past_its_limit_is_stopped_with_what_it_started`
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

#: The whole time one local test has.
TIME_LIMIT = 5 * 60

VERIFIED = "verified"
NOT_VERIFIED = "not verified"

#: The only environment names a test is given. Nothing that looks like a key or password is
#: ever passed, and the allowlist is the rule rather than a denylist of secret-looking names.
SAFE_ENV = ("PATH", "LANG", "LC_ALL", "TERM", "TZ")

#: Where a key file may live under a home directory; a macOS profile denies reading them.
SECRET_DIRS = (".ssh", ".aws", ".gnupg", ".config", ".netrc", ".npmrc", ".pypirc", ".docker",
               ".kube", ".claude", ".gbfleet", ".git-credentials")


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


def _linux_argv(argv: list[str], project: Path, tmp: Path) -> list[str] | None:
    bwrap = shutil.which("bwrap")
    if not bwrap:
        return None
    hidden: list[str] = []
    for base in {Path.home(), Path("/root")}:  # key files stay behind empty folders
        for name in SECRET_DIRS:
            path = base / name
            if _exists(path) and not str(project).startswith(str(path)):
                hidden += ["--tmpfs" if path.is_dir() else "--ro-bind",
                           *([str(path)] if path.is_dir() else ["/dev/null", str(path)])]
    return [bwrap, "--unshare-all", "--die-with-parent", "--new-session",
            "--ro-bind", "/", "/", "--dev", "/dev", "--proc", "/proc",
            *hidden, "--tmpfs", "/tmp",  # nosec B108 - an empty mount over /tmp, not a file there
            "--ro-bind", str(project), str(project),
            "--bind", str(tmp), str(tmp), "--setenv", "TMPDIR", str(tmp),
            "--chdir", str(project), *argv]


def _mac_profile(project: Path, tmp: Path) -> str:
    home = str(Path.home())
    denied = " ".join(f'(subpath "{home}/{d}")' for d in SECRET_DIRS)
    return ("(version 1)(allow default)(deny network*)(deny file-write*)"
            f'(allow file-write* (subpath "{tmp}") (literal "/dev/null"))'
            f"(deny file-read* {denied})")


def _mac_argv(argv: list[str], project: Path, tmp: Path) -> list[str] | None:
    sandbox = shutil.which("sandbox-exec")
    if not sandbox:
        return None
    return [sandbox, "-p", _mac_profile(project, tmp), *argv]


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
            try:
                os.killpg(proc.pid, signal.SIGKILL)
            except (ProcessLookupError, PermissionError):
                proc.kill()
            out, _ = proc.communicate()
            return Result(NOT_VERIFIED, f"time ({timeout:g} seconds)",
                          f"the test ran past {timeout:g} seconds and was stopped",
                          output=_text(out))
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
