"""Running a drain under the machine's own supervisor (GRPH-844, GRPH-852).

`gbfleet until` is a long-running process that, until now, existed only for as long as the
terminal or harness that started it. That is not a detail — it is the root of GRPH-842: the
wave was a background task a harness owned, so the harness stopped it when the machine ran
short of memory, and the children went with it. Nothing in the fleet could say *run this
under launchd, restart it if it dies, and put the log here*.

The API server has had this since PRD-? (`scripts/graphban_host.py`). This is the fleet's,
and it is a SUBCOMMAND where that one is a stdlib script, for a reason that does not
generalise: `graphban_host.py` has to create the venv the console script would live in, so it
cannot be that console script. `uv tool install graphban-fleet` already gives gbfleet its own
environment, so the binary is there before anyone asks it to write a unit.

**User domain only.** LaunchAgent, `systemd --user`, Task Scheduler (`schtasks`) on Windows.
A root / Session-0 installer is a different program with different failure modes:
`docs/native-install.md` records that a privileged install was never walked even for the
server, and on Windows a `sc.exe` service runs where no vendor CLI's login lives (GRPH-852).

**Nothing in this file may write a credential into a unit file.** `until` takes its key only
from `$GBFLEET_API_KEY`, so the key goes in an owner-only environment file beside the unit and
the unit references it: `EnvironmentFile=` on systemd, and on launchd / Task Scheduler —
which have no equivalent — a shell that sources it. That asymmetry is annoying and it is the
correct trade: `scripts/graphban_systemd.py` refuses a secret in a unit because a unit is
world-readable, and putting one in `EnvironmentVariables` would be the same mistake wearing a
plist or a task XML.

**The PATH is load-bearing and is the thing most likely to be got wrong.** A launchd job does
not inherit your shell's environment; it gets a minimal PATH. Every vendor CLI the fleet exists
to run — `claude`, `cursor-agent`, `qwen`, `grok`, `agy`, `dsh` — lives somewhere that PATH does not contain
(`~/.local/bin`, `/opt/homebrew/bin`). A service installed without capturing it starts
cleanly, is reported running, and fails every adapter resolution: the exact "installs, appears
to start, does nothing" shape `graphban_service.py` was written against after a daemon served
the wrong port. So the installing shell's PATH is recorded in the unit, and `status` prints it.
"""
from __future__ import annotations

import json
import os
import plistlib
import shlex
import shutil
import subprocess
import sys
import time
# bandit B405/B314: ET only parses back the unit THIS process rendered (`secrets_in`), never
# input from anyone else, so there is no untrusted XML for an entity attack to ride in on.
import xml.etree.ElementTree as ET  # nosec B405
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Callable

from .hostos import WINDOWS, is_owner_only, restrict_to_owner, user_tag
from .state import repo_root

#: One service per name, so two clones of a repository can each have one. The default is what
#: an operator with a single drain gets without thinking about it.
DEFAULT_NAME = "drain"

#: Every unit this program writes is named `gbfleet-<name>.service`,
#: `dev.graphban.fleet.<name>.plist`, or `gbfleet-<name>.xml` (Task Scheduler), and that is
#: not cosmetic: it is what makes them ENUMERABLE. A `doctor` that only ever asks about the
#: default name reports "none installed" on a box with a broken `drain-b` on it, which is the
#: absence-reads-as-clean failure this repository names in its own guide.
UNIT_PREFIX = "gbfleet-"

#: launchd labels are a reverse-DNS namespace shared by the whole machine. `dev.graphban.api`
#: is the server's; the fleet takes its own leaf rather than a suffix on that one, because
#: `launchctl bootout dev.graphban.api` should not be able to reach a fleet.
LABEL_PREFIX = "dev.graphban.fleet"

#: Default Windows logon policy. Named in every status line so it is never guessed:
#: InteractiveToken ≈ LaunchAgent (dies at logout). "Run whether logged on" would be the
#: linger analogue — and then every vendor CLI that needs DPAPI / a profile MUST be walked;
#: until that walk exists, that mode is not offered (GRPH-852).
LOGON_WHEN_LOGGED_ON = "run only when the user is logged on"

#: Marker written into the task XML so `status` can read PATH back without assuming. A Task
#: Scheduler schema has no EnvironmentVariables element the way a launchd plist does.
_PATH_COMMENT = "gbfleet-path:"

#: `schtasks /Query /V` reports this Last Result while the action is still running.
_SCHED_S_TASK_RUNNING = 267009

#: Durable, and deliberately NOT `state.state_root()`. That lives under `tempfile.gettempdir()`,
#: which is exactly right for a lock that must not survive a reboot and exactly wrong for a
#: service's credential: `/tmp` is cleared on boot on many Linuxes and swept by macOS, and a
#: service whose environment file vanishes starts, fails to authenticate, and restarts forever.
CONFIG_DIR = Path.home() / ".config" / "gbfleet"

#: Seconds between runs, and it is the one number here an operator should actually think
#: about. `until` EXITS when there is no ready work — that is success, not a crash — so a
#: service restarts it, and the delay IS the polling interval.
#:
#: **Every cycle costs a planner agent row.** `services/fleet.py:register_agent` says it
#: plainly: *"Always creates a row. Never reuses one by label"* — for a good reason, since two
#: terminals on one key are two agents. So a 15s restart is 240 rows an hour against a project
#: with nothing to do, which is the shape of the PRD-39 walk finding (63 registrations, no
#: ready work). Five minutes trades pickup latency for that, and `--every` moves it.
#:
#: GRPH-2444: it is the pickup interval only for NEW work. A cycle that ends with work in
#: flight (a child still running, a review row held until CI answers on its head) does not
#: exit to be restarted: `until.hold_cycles` waits on events (`events.py`: CI finished, a PR
#: changed, an item's status changed) and uses this same number only as its fallback poll.
RESTART_SEC = 300

#: Consecutive cycles with nothing open before a service drain stops restarting
#: (GRPH-1645). A closed PRD stops on the first cycle; this count is only the
#: "still approved, but empty" case. Three matches `until`'s empty-tick patience
#: without being a setting.
QUIET_CYCLES = 3
REASON_PRD_CLOSED = "prd-closed"
REASON_NO_OPEN = "no-open-items"
#: Clean exits that are NOT "idle between runs". `prd-closed` and `no-open-items`
#: would otherwise print as a healthy idle, and launchd would keep starting them
#: (GRPH-1645). ``merge-pending`` is an exit 0 while a signed-off pull request is
#: still open (GRPH-1818).
_NOT_BETWEEN_RUNS = (
    "", "unready", "stalled", "stuck", "waiting", "merge-pending", "reach-refused",
    REASON_PRD_CLOSED, REASON_NO_OPEN,
)

#: Detail from `_running_launchd` / `_running_systemd` when the unit file is on disk
#: and the supervisor has no job. Not a listed job whose exit code was unreadable:
#: KeepAlive and Restart= never fire, so this must not read as "last exit unknown"
#: (GRPH-1852).
_NOT_LOADED = "not loaded"
#: UnitFileState values that mean systemd will not start the unit. `enabled` and
#: `static` are absent on purpose: a loaded, enabled unit that has exited is idle
#: or dead, and that reading stays the exit line.
_SYSTEMD_WILL_NOT_START = frozenset({
    "disabled", "not-found", "masked", "masked-runtime", "bad", "invalid",
})

#: How long `install` waits before asking whether the job survived. Not tuning: `until`
#: reaches the repo lock, the server and its first refusal in well under a second, so an
#: immediate read reports "running" for a service that is already gone.
SETTLE = 2.0

#: How long past SETTLE `install` keeps watching a job it read as running (GRPH-1312). A
#: startup refusal (a server name not in ~/.claude.json, a missing repo) exits 2 a moment
#: after the first read, and that read reported "running" for a drain already dead. A healthy
#: `until` is still running at the end of the window, so the cost is this long on success.
HEALTH_WINDOW = 8.0
HEALTH_POLL = 1.0

#: How long a reload waits for launchd to let go of the job it booted out, and for the
#: bootstrap after it to take (GRPH-2790). `launchctl bootout` returns while the old process
#: is still exiting, and a drain with children reaps them first. launchd's own default
#: `ExitTimeOut` is 20s, after which it kills; this leaves room past that.
UNLOAD_WINDOW = 90.0
UNLOAD_POLL = 1.0


def err_reason(name: str, *, limit: int = 400) -> str:
    """The last thing the drain wrote to its err log, or "" (GRPH-1312).

    `until` prints its refusal to stderr and exits; the unit appends stderr to
    `<name>.err.log`. The last non-empty line is the newest run's last word, which is the
    reason an operator went looking for. Read, never parsed: the line is quoted as written.
    """
    path = CONFIG_DIR / "logs" / f"{name}.err.log"
    try:
        with path.open("rb") as fh:
            fh.seek(0, 2)
            fh.seek(max(0, fh.tell() - 16384))
            tail = fh.read().decode("utf-8", "replace")
    except OSError:
        return ""
    lines = [ln.strip() for ln in tail.splitlines() if ln.strip()]
    if not lines:
        return ""
    last = lines[-1]
    return last if len(last) <= limit else last[: limit - 1] + "…"

def last_run(name: str) -> tuple[str, int, str]:
    """`(reason, unready_count, stall_phrase)` from the newest `until` JSON (GRPH-1698).

    Exit 0 alone is not the idle signal: a `--line` drain exits 0 with `reason: unready` when
    fixes are filed but not claimable. `stall_phrase` is empty unless that reason is
    `stalled`; it names the ready items under `refused` so status can say which one stayed
    refused (GRPH-1643). `("", 0, "")` means the log held no readable reason.
    """
    doc = _newest_summary(name)
    if doc is None:
        return "", 0, ""
    un = doc.get("unready")
    stall = ""
    if doc["reason"] == "stalled":
        stall = _stall_phrase(doc.get("refused"))
    elif doc["reason"] == "stuck":
        # GRPH-1962: the unfinished PRD items and why, the same clause shape.
        stall = _stall_phrase(doc.get("stuck"))
    elif doc["reason"] == "reach-refused":
        # GRPH-2727: the reach-refused items and why, the same clause shape.
        stall = _stall_phrase(doc.get("stuck"))
    elif doc["reason"] == "waiting":
        # GRPH-2579. The detail names the other project's item. A list of
        # sentences is the same fact when the detail was not copied onto the line.
        detail = doc.get("detail")
        if isinstance(detail, str) and detail.strip():
            stall = detail.strip()
        else:
            named = doc.get("cross_project_waits")
            if isinstance(named, list):
                stall = "; ".join(str(line) for line in named if str(line).strip())
    return doc["reason"], len(un) if isinstance(un, list) else 0, stall


def _newest_summary(name: str, *, latest: bool = False) -> dict | None:
    """The newest `until` JSON summary in the drain's stdout log, or None.

    `latest`: None when a later run's event lines follow that summary — the latest run
    was killed before printing its own (GRPH-2335).
    """
    path = CONFIG_DIR / "logs" / f"{name}.log"
    window = 65536
    try:
        with path.open("rb") as fh:
            fh.seek(0, 2)
            size = fh.tell()
            while True:
                start = max(0, size - window)
                fh.seek(start)
                lines = fh.read().decode("utf-8", "replace").splitlines()
                if start > 0 and lines:
                    # The first line may begin mid-record; only whole lines are read.
                    lines = lines[1:]
                found = _summary_in(lines, latest=latest)
                if found is _NO_LATEST:
                    return None
                if found is not None:
                    return found
                if start == 0:
                    return None
                # The newest record may be longer than the window (a large `resolutions`):
                # widen rather than answer with an older run's reason.
                window *= 4
    except OSError:
        return None


#: What status says when it found nothing written by the latest run (GRPH-2318). Older
#: text is never shown as the cause in its place.
NO_LATEST_REASON = "no reason recorded by the latest run"


def exit_reason(name: str, *, limit: int = 400) -> str:
    """Why the latest run exited, from that run's own words (GRPH-2318).

    Two sources, and only the one the latest run wrote counts. `until`'s final JSON
    summary goes to `<name>.log`; a crash before it prints one leaves a traceback in
    `<name>.err.log`. The err log is appended to forever, so its last line can be weeks
    older than the exit being explained: it is used only when it was written at or after
    the stdout log's last write, i.e. during or after the last run. Otherwise the
    summary's `reason` and `detail` are the answer — unless event lines follow it, which
    means a later run was killed before printing its own (GRPH-2335). When neither is from the latest run,
    this says so — `NO_LATEST_REASON` — rather than quoting older text as the cause.
    """
    logs = CONFIG_DIR / "logs"
    out_m = _mtime(logs / f"{name}.log")
    err_m = _mtime(logs / f"{name}.err.log")
    if err_m is not None and (out_m is None or err_m >= out_m):
        said = err_reason(name, limit=limit)
        if said:
            return said
    if out_m is not None:
        doc = _newest_summary(name, latest=True)
        if doc is not None:
            detail = doc.get("detail")
            said = doc["reason"]
            if isinstance(detail, str) and detail.strip():
                said = f"{said}: {detail.strip()}"
            return said if len(said) <= limit else said[: limit - 1] + "…"
    return NO_LATEST_REASON


def _mtime(path: Path) -> float | None:
    try:
        return path.stat().st_mtime
    except OSError:
        return None


def _drain_log(name: str) -> tuple[bool, str]:
    """`(stalled, log_state)` from the service stdout log while the pid is alive.

    `loop_silent` is the watchdog saying the loop has written nothing for longer than
    its poll window (GRPH-1786). That is stalled. A file we could not read is `unread`,
    which is not a clean running. A file that is not there yet is `absent`. Anything
    else that was actually read is `live`.
    """
    path = CONFIG_DIR / "logs" / f"{name}.log"
    try:
        text = path.read_text(encoding="utf-8", errors="replace")
    except FileNotFoundError:
        return False, "absent"
    except OSError:
        return False, "unread"
    if _last_json_event(text) == "loop_silent":
        return True, "stalled"
    return False, "live"


def _last_json_event(text: str) -> str:
    for ln in reversed(text.splitlines()):
        ln = ln.strip()
        if not ln.startswith("{"):
            continue
        try:
            doc = json.loads(ln)
        except ValueError:
            continue
        if isinstance(doc, dict) and "event" in doc:
            return str(doc.get("event") or "")
    return ""


def _stall_phrase(refused: object) -> str:
    """`GBC-125 bound_seat_refused (reach)` from a summary's `refused` list.

    One clause per item, in the order the summary recorded them. A row that is
    not an object is skipped: a bad element must not hide the ones that are real.
    """
    if not isinstance(refused, list):
        return ""
    parts: list[str] = []
    for row in refused:
        if not isinstance(row, dict):
            continue
        item = str(row.get("item") or "").strip()
        reason = str(row.get("reason") or "").strip()
        if item and reason:
            parts.append(f"{item} {reason}")
        elif item or reason:
            parts.append(item or reason)
    return "; ".join(parts)


#: `_summary_in(latest=True)` met a later run's event before any summary (GRPH-2335).
_NO_LATEST = {}


def _summary_in(lines: list[str], *, latest: bool = False) -> dict | None:
    """The newest `until` summary in `lines`, or None if they hold none.

    `latest`: only the latest run's own summary counts (GRPH-2335). An `{"event": ...}`
    line newer than every summary was written by a later run that was killed before it
    printed one, so the older summary is not its answer: `_NO_LATEST`.
    """
    for ln in reversed(lines):
        ln = ln.strip()
        if not ln.startswith("{"):
            continue
        try:
            doc = json.loads(ln)
        except ValueError:
            continue
        if not isinstance(doc, dict):
            continue
        if isinstance(doc.get("reason"), str) and doc["reason"]:
            return doc
        if latest and "event" in doc:
            return _NO_LATEST
    return None


#: What `until` is given if the operator passes nothing else. Nothing: an empty install is
#: refused, because a service running `gbfleet until` with no server, project or repo is a
#: crash loop with a unit file.
_REQUIRED_ARGS = ("--repo",)

API_KEY_ENV = "GBFLEET_API_KEY"
#: Set in the unit so `until` can tell the server it runs as THIS service, restarted every
#: `--every` seconds (GRPH-1649). That record is what lets an answered wait say "the drain is
#: between runs" rather than "no drain is running". Neither is a secret.
SERVICE_NAME_ENV = "GBFLEET_SERVICE_NAME"
SERVICE_EVERY_ENV = "GBFLEET_SERVICE_EVERY"

#: Shortest key the literal-in-unit check will look for. See `install`: below this a substring
#: search over the unit is noise rather than evidence.
_MIN_KEY = 8


#: Reimplemented rather than imported from `scripts/graphban_systemd.py`, which does the same
#: job for the server: `fleet/` is a separate distribution with its own install surface (PRD-22
#: D-e) and cannot import from `scripts/`. The markers are kept identical on purpose — a leak
#: this list catches for the server and not for the fleet is a leak.
SECRET_MARKERS = ("secret", "password", "token", "api_key", "apikey", "private")


def secrets_in(rendered: bytes) -> list[str]:
    """Anything in a unit that looks like a credential. Over what LANDS ON DISK, parsed back.

    **Assignments / element names, never raw substrings**, and that distinction is not
    fussiness: the first version grepped the rendered text and refused every install on
    macOS, because `SECRET_MARKERS` contains `private` and every path under `/private/var`
    matches it. A guard that fires on `/private/tmp` is a guard someone will disable.

    So the bytes are parsed back into the shape they were written in — a plist is walked for
    KEYS, the way `scripts/graphban_service.py` walks it; a Task Scheduler XML is walked for
    element local-names the same way; and a unit file is split on the assignments the way
    `scripts/graphban_systemd.py` splits it. `EnvironmentFile` is exempt: it names the path
    that keeps the key OUT, and a marker firing on the fix is worse than no marker.

    This finds a credential put somewhere credentials go. It cannot find one smuggled through
    an argument, which is why `install` ALSO checks for the literal key it is about to write.
    """
    if rendered[:6] == b"bplist":
        try:
            return _plist_secrets(plistlib.loads(rendered))
        except (ValueError, plistlib.InvalidFileException):
            return []
    is_utf16 = rendered[:2] in (b"\xff\xfe", b"\xfe\xff")
    is_xml = is_utf16 or rendered.lstrip()[:5] == b"<?xml"
    if is_xml and not is_utf16 and b"<plist" in rendered[:200]:
        try:
            return _plist_secrets(plistlib.loads(rendered))
        except (ValueError, plistlib.InvalidFileException):
            return []
    if is_xml:
        # Task Scheduler XML (and anything else XML-shaped that is not a plist). Walk element
        # NAMES — text content is where WorkingDirectory paths live, and "private" in a path
        # is the false positive this function exists to refuse.
        try:
            return _xml_secrets(rendered)
        except ET.ParseError:
            return []
    found: list[str] = []
    for raw in rendered.decode("utf-8", "replace").splitlines():
        line = raw.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, _, value = line.partition("=")
        key = key.strip().lower()
        if key == "environmentfile":
            continue
        target = value.partition("=")[0] if key == "environment" else key
        if any(marker in target.lower() for marker in SECRET_MARKERS):
            found.append(line)
    return found


def _plist_secrets(node, path: str = "") -> list[str]:
    """Keys that look like a credential, at any depth. Keys, because that is where one goes.

    `EnvironmentVariables` is a nested dict and is the obvious place somebody would put a key,
    which is exactly why the walk has to descend rather than check the top level.
    """
    found: list[str] = []
    if isinstance(node, dict):
        for k, v in node.items():
            if any(marker in str(k).lower() for marker in SECRET_MARKERS):
                found.append(f"{path}{k}")
            found += _plist_secrets(v, f"{path}{k}.")
    elif isinstance(node, list):
        for i, v in enumerate(node):
            found += _plist_secrets(v, f"{path}{i}.")
    return found


def _xml_secrets(rendered: bytes) -> list[str]:
    """Element local-names that look like a credential, at any depth."""
    text = rendered.decode("utf-16" if rendered[:2] in (b"\xff\xfe", b"\xfe\xff")
                           else "utf-8", "replace")
    root = ET.fromstring(text)  # nosec B314
    found: list[str] = []

    def walk(node: ET.Element, path: str) -> None:
        local = node.tag.rsplit("}", 1)[-1]
        here = f"{path}{local}"
        if any(marker in local.lower() for marker in SECRET_MARKERS):
            found.append(here)
        for child in node:
            walk(child, f"{here}.")

    walk(root, "")
    return found


class Refused(RuntimeError):
    """The install cannot be made correctly. Says which fact makes it impossible."""


@dataclass(frozen=True)
class Host:
    """Which user-domain supervisor this machine has, or why it has none."""

    kind: str = ""      #: "launchd" | "systemd" | "schtasks" | ""
    why: str = ""       #: filled only when kind is empty

    @property
    def supervised(self) -> bool:
        return bool(self.kind)


def host() -> Host:
    """What supervises a user job here.

    Windows is Task Scheduler (`schtasks`), never a Session-0 `sc.exe` service (GRPH-852). A
    Windows Service runs where no vendor CLI's login lives; the analogue of `--user` /
    LaunchAgent is a per-user scheduled task with InteractiveToken. An unsupervised host —
    no `schtasks`, no launchctl, no usable systemd — stays UNKNOWN, never "not installed".
    """
    if WINDOWS:
        if shutil.which("schtasks"):
            return Host("schtasks")
        return Host("", "no schtasks on PATH; Task Scheduler is how a drain outlives the "
                        "terminal on Windows")
    if sys.platform == "darwin":
        if shutil.which("launchctl"):
            return Host("launchd")
        return Host("", "no launchctl on PATH")
    if not shutil.which("systemctl"):
        return Host("", "no systemctl on PATH; this box has no systemd to hand a unit to")
    done = _run(["systemctl", "--user", "show-environment"])
    if done[0] != 0:
        # A container, a box with no user bus, or a session systemd cannot reach. Named
        # rather than guessed: the message it printed is the only thing that distinguishes
        # them, and writing a unit nobody will load is the failure this refuses.
        return Host("", f"`systemctl --user` is not usable here: {done[1] or 'no output'}")
    return Host("systemd")


def _run(cmd: list[str], timeout: float = 20.0) -> tuple[int, str]:
    try:
        done = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout)
    except (OSError, subprocess.SubprocessError) as exc:
        return 1, str(exc)
    return done.returncode, (done.stdout + done.stderr).strip()


def linger() -> bool | None:
    """Whether this user's services survive their last logout. None if we cannot ask.

    **The headless gotcha, and the reason `status` prints it every time.** A `systemd --user`
    unit belongs to the user's session manager, which is torn down when the last session ends
    — so a service installed over SSH runs beautifully until you disconnect, and is then
    stopped, enabled, and not running. Everything reads fine. `loginctl enable-linger` is the
    one-line fix and nothing else substitutes for it.

    macOS has no equivalent question: a LaunchAgent in `~/Library/LaunchAgents` is bound to
    the GUI login session, not to an ssh session, so `None` there means "not applicable" —
    which `status` renders rather than hiding.
    """
    if sys.platform == "darwin" or not shutil.which("loginctl"):
        return None
    code, out = _run(["loginctl", "show-user", str(os.getuid()), "--property=Linger"])
    if code != 0 or "=" not in out:
        return None
    return out.rsplit("=", 1)[1].strip().lower() == "yes"


@dataclass(frozen=True)
class Plan:
    """Everything a install would write, computed before anything is written."""

    name: str
    kind: str
    label: str
    unit_path: Path
    env_path: Path
    log_path: Path
    err_path: Path
    binary: str
    until_args: list[str]
    repo: Path
    common_dir: Path
    path_env: str
    every: int = RESTART_SEC
    #: The service whose environment file this unit loads instead of writing its own
    #: (GRPH-2293). Empty: the unit owns `<name>.env`. Set: `env_path` is that service's
    #: file, install writes no key, and uninstall never deletes it.
    credential: str = ""
    #: The operator gave no `--name` and `DEFAULT_NAME` drains something else, so this plan
    #: took `name` instead (GRPH-2553). The CLI prints it: the name is how every later
    #: `status` / `uninstall` finds this unit.
    renamed: bool = False

    @property
    def argv(self) -> list[str]:
        return [self.binary, "until", *self.until_args]


#: A hook that runs longer than this is killed (GRPH-1915).
HOOK_TIMEOUT_S = 30.0


class HookFailed(RuntimeError):
    """The `--on-notify` command exited non-zero or ran past its time limit."""


def run_hook(command: str, notice: dict, *, timeout: float = HOOK_TIMEOUT_S) -> None:
    """Run the `--on-notify` command once with `notice` as JSON on stdin (GRPH-1915).

    The command is never run through a shell. On POSIX it is split like a shell command
    line (`shlex`) and run as an argv; on Windows the string goes to CreateProcess as is,
    which splits it by the Windows rules (non-POSIX `shlex` would keep the quotes inside
    each word). An operator who wants pipes or redirects names the shell themselves
    (`sh -c '...'`). Raises `HookFailed` for a non-zero exit or a timeout; the caller logs
    it and the drain carries on. On timeout the whole process group is killed, so a child
    the hook started dies too.
    """
    import json
    import shlex
    import signal
    import subprocess
    posix = os.name == "posix"
    argv: list[str] | str
    if posix:
        try:
            argv = shlex.split(command)
        except ValueError as exc:
            raise HookFailed(f"hook command does not parse: {exc}: {command}") from exc
    else:
        argv = command.strip()
    if not argv:
        raise HookFailed("hook command is empty")
    try:
        proc = subprocess.Popen(
            argv, stdin=subprocess.PIPE, stdout=subprocess.DEVNULL,
            stderr=subprocess.PIPE, text=True, start_new_session=posix)
    except OSError as exc:
        raise HookFailed(f"hook could not run: {exc}") from exc
    try:
        _, err = proc.communicate(json.dumps(notice), timeout=timeout)
    except subprocess.TimeoutExpired as exc:
        try:
            if posix:
                os.killpg(proc.pid, signal.SIGKILL)
            else:
                proc.kill()
        except OSError:
            pass
        proc.communicate()
        raise HookFailed(f"hook killed after {timeout:g}s: {command}") from exc
    if proc.returncode != 0:
        raise HookFailed(
            f"hook exited {proc.returncode}: {command}: {(err or '').strip()[-300:]}")


def hook_for(command: str | None):
    """The `on_notice` callback for `until`, or None when no `--on-notify` was given."""
    if not command:
        return None
    return lambda notice: run_hook(command, notice)


def label_for(name: str) -> str:
    return f"{LABEL_PREFIX}.{name}"


def task_name(name: str) -> str:
    """Task Scheduler `/TN` name. Same prefix as the systemd unit stem."""
    return f"{UNIT_PREFIX}{name}"


def unit_name(name: str) -> str:
    """The systemd unit's file name. Prefixed so `installed_names` can find it again."""
    return f"{UNIT_PREFIX}{name}.service"


def unit_dir(kind: str) -> Path:
    if kind == "launchd":
        return Path.home() / "Library" / "LaunchAgents"
    if kind == "schtasks":
        # Ours, not Task Scheduler's private store: enumerable the same way the other two
        # platforms are, and redirectable in tests so a suite never touches the real scheduler
        # (GRPH-844 hygiene, GRPH-852).
        return CONFIG_DIR / "tasks"
    return Path.home() / ".config" / "systemd" / "user"


def unit_path_for(name: str, kind: str) -> Path:
    if kind == "launchd":
        return unit_dir(kind) / f"{label_for(name)}.plist"
    if kind == "schtasks":
        return unit_dir(kind) / f"{task_name(name)}.xml"
    return unit_dir(kind) / unit_name(name)


def runner_path_for(name: str) -> Path:
    """Windows cmd wrapper that sources the env file and sets PATH. Not used on POSIX."""
    return CONFIG_DIR / f"{name}.cmd"


def installed_names(kind: str = "") -> list[str]:
    """Every drain installed here, whatever it is called.

    The reason `status` and `doctor` do not take a name and ask about one: an operator who ran
    `--name nightly` and forgot has a service this program wrote and cannot see, and the
    quiet reading — "none installed" — is the reassuring one.
    """
    kind = kind or host().kind
    if not kind:
        return []
    directory = unit_dir(kind)
    if not directory.is_dir():
        return []
    names: list[str] = []
    if kind == "launchd":
        for path in directory.glob(f"{LABEL_PREFIX}.*.plist"):
            names.append(path.name[len(LABEL_PREFIX) + 1:-len(".plist")])
    elif kind == "schtasks":
        for path in directory.glob(f"{UNIT_PREFIX}*.xml"):
            names.append(path.name[len(UNIT_PREFIX):-len(".xml")])
    else:
        for path in directory.glob(f"{UNIT_PREFIX}*.service"):
            names.append(path.name[len(UNIT_PREFIX):-len(".service")])
    return sorted(n for n in names if n)


def env_path_for(name: str) -> Path:
    return CONFIG_DIR / f"{name}.env"


#: Written into every unit that borrows another service's credential file (GRPH-2293), so
#: `uninstall` and `status` read the borrowing back from disk rather than guessing it.
_CREDENTIAL_COMMENT = "gbfleet-credential:"
#: The launchd form of the same record: a plist has no comments, so it is an environment
#: variable. It names a SERVICE, never a key.
CREDENTIAL_ENV = "GBFLEET_SERVICE_CREDENTIAL"


def _credential_env_path(credential: str) -> Path:
    """The existing env file `--credential` names, or a refusal naming the missing file."""
    if not credential or any(c in credential for c in "/\\") or credential.startswith("."):
        raise Refused(
            f"--credential takes the name of an installed service (e.g. {DEFAULT_NAME}), "
            f"not a path (got {credential!r})")
    path = env_path_for(credential)
    if not path.is_file():
        raise Refused(
            f"--credential {credential}: {path} does not exist, so there is no credential "
            f"to borrow. Install that service first, or set ${API_KEY_ENV} and drop "
            "--credential. No unit was written")
    return path


def borrowed_credential(name: str, kind: str) -> str:
    """The service whose env file `name`'s installed unit loads, or "" when it owns its own.

    Read from the unit on disk. A unit with no record — every unit written before
    GRPH-2293 — owns `<name>.env`, which is what it loads.
    """
    unit = unit_path_for(name, kind)
    try:
        if not unit.is_file():
            return ""
        if kind == "launchd":
            job = plistlib.loads(unit.read_bytes())
            return str((job.get("EnvironmentVariables") or {}).get(CREDENTIAL_ENV, ""))
        for line in _unit_text(unit.read_bytes()).splitlines():
            if _CREDENTIAL_COMMENT in line:
                # The first word: systemd's line carries a note after the name.
                words = line.split(_CREDENTIAL_COMMENT, 1)[1].split("-->")[0].split()
                return words[0] if words else ""
    except (OSError, ValueError):
        return ""
    return ""


def credential_path(name: str, kind: str) -> Path:
    """The env file the installed unit for `name` loads. The path only; never its contents."""
    borrowed = borrowed_credential(name, kind)
    return env_path_for(borrowed or name)


#: What `install` says when it has no `until` arguments and no unit of that name on disk.
#: `install --name X` with no arguments reloads an existing unit instead (GRPH-1872); this
#: refusal stays for a name nothing was ever written under, because a fresh install still
#: has to be told what to run.
_NOTHING_TO_RUN = (
    "nothing to run: pass `until`'s own arguments after the command, e.g.\n"
    "  gbfleet service install -- --repo /srv/graphban --server http://host:8080 "
    "--project graphban --adapter claude --max-workers 2"
)


def _silent_cap_refusal(adapter: str, able: list[str]) -> str:
    return (f"the {adapter!r} adapter reports no token usage, so the cap could never be "
            "reached and would only look like protection. "
            + (f"Adapters that report: {', '.join(able)}" if able else ""))


def watcher_refusal(ons: list[str], cap: int | None, adapter: str, *,
                    cap_required: bool = True) -> str:
    """Why a standing watcher may not be installed or run, or "" (GRPH-P115 D2, GRPH-2288).

    One event per watcher. `cap_required` (the default) is the old install refusal: an
    adapter that reports tokens had to name `--cap`. `make_plan` passes `cap_required=False`
    (GRPH-2750), and `gbfleet until --on` does the same (GRPH-2746). With no `--cap` the
    deployment and org limits bind, and with none stated there is no ceiling. Deleting
    that argument from `make_plan` puts the required-cap sentence back.

    A known adapter that does not report tokens, with no `--cap`, installs and runs
    (GRPH-2747). There is no ceiling to pretend to enforce, and its attempts stay
    unreported rather than a measured zero. `--cap` on that adapter is still refused:
    a cap over a vendor that prints no result record can never be reached. An unknown
    name is not that case — it is still refused, with or without a cap.

    An org or deployment ceiling is not known here. The spend gate reads it each cycle.
    While one is in force on this adapter, the gate pauses and posts a notice naming
    the limit, instead of counting the window as zero and spending past it unseen
    (GRPH-2749). A limit that was absent when the process started and appears on a
    later cycle is that pause, not a second refusal at argv time.

    Every event qualifies (GRPH-2309): answer and unstick children run on seats carrying the
    watcher's tag (an unstick seat's `unstick:` wave is read under `watch-stuck-`), and the
    watcher posts each one's attempt with the tokens its stdout reported.
    """
    from .adapters import ADAPTERS, reports_tokens

    if len(ons) != 1:
        return (f"a watcher watches one event, and {len(ons)} --on flags were given. Install "
                "one watcher per event")
    if ons == ["target-moved"]:
        # Noticing starts no child, so it needs no adapter and has no cap to enforce
        # (GRPH-3561).
        return ""
    # `vendor[:model]`, as every `until --adapter` is written: the vendor is what reports.
    vendor = adapter.partition(":")[0]
    if not vendor:
        return f"--adapter is required with --on {ons[0]}"
    reports = reports_tokens(vendor)
    silent = vendor in ADAPTERS and not reports
    stated = bool(cap) and cap >= 1
    able = sorted(n for n in ADAPTERS if reports_tokens(n))
    if stated and not reports:
        return _silent_cap_refusal(adapter, able)
    if cap_required and not stated and not silent:
        return ("--cap TOKENS is required with --on: one spend cap per watcher per rolling 24 "
                "hours, and there is no default")
    if not reports and not silent:
        return _silent_cap_refusal(adapter, able)
    return ""


def make_plan(
    until_args: list[str],
    *,
    name: str | None = DEFAULT_NAME,
    kind: str = "",
    binary: str | None = None,
    path_env: str | None = None,
    every: int = RESTART_SEC,
    on_notify: str | None = None,
    credential: str = "",
) -> Plan:
    """Work out what would be written, refusing anything that cannot be right.

    Every refusal here is a failure that would otherwise be discovered by a service that
    starts, restarts, and never does any work.

    `name=None` means the operator did not choose one (GRPH-2553): the plan takes
    `DEFAULT_NAME` unless a unit of that name already drains another repository or project,
    and then the first free `drain-N`. A name that WAS given and belongs to another
    repository or project is refused, never replaced.
    """
    kind = kind or host().kind
    if not kind:
        raise Refused(host().why)
    chosen = name is None
    if every < 1:
        raise Refused(
            f"--every must be at least 1 second (got {every}); a zero delay makes a unit that "
            "fails at startup respawn as fast as the supervisor can fork it")
    if not until_args:
        raise Refused(_NOTHING_TO_RUN)
    if chosen:
        # Before the credential check, which compares against the name.
        name = _free_name(until_args, kind)
    if credential == name:
        # Borrowing your own file is owning it, and uninstall would then keep a key it wrote.
        credential = ""
    env_path = _credential_env_path(credential) if credential else env_path_for(name)
    if on_notify:
        # `until` runs the hook; the unit just carries the flag, quoted like any argument.
        until_args = [*until_args, "--on-notify", on_notify]
    ons = [until_args[i + 1] for i, a in enumerate(until_args)
           if a == "--on" and i + 1 < len(until_args)]
    ons += [a.split("=", 1)[1] for a in until_args if a.startswith("--on=")]
    if ons or "--on" in until_args:
        cap = _value_of(until_args, "--cap")
        problem = watcher_refusal(
            ons, int(cap) if cap and cap.isdigit() else None,
            _value_of(until_args, "--adapter") or "",
            cap_required=False)
        if problem:
            raise Refused(problem)
    if "--strict-spend" in until_args and not ons:
        # `until` refuses the flag without --on at every start; a unit carrying it would be
        # a service that fails on every restart (GRPH-2713).
        raise Refused(
            "--strict-spend needs --on: it changes a standing watcher's spend hold, and a "
            "unit without --on drains one scope and has none")
    if _value_of(until_args, "--drain") and (
            _value_of(until_args, "--prd") is not None or "--line" in until_args
            or any(a.startswith("--line=") for a in until_args)):
        # GRPH-2395. `until` refuses the pair at every start; a unit that carries it would
        # be a service that fails on every restart.
        raise Refused(
            "--drain takes its scopes from the drain record; it cannot be combined with "
            "--prd or --line. Install the drain with --drain alone, and add each PRD or line "
            "to it with add_to_drain")
    # `until --on ruling-wanted --all-projects` drains no repository (GRPH-3434): the unit
    # runs from the config directory and needs no clone.
    repoless = "--all-projects" in until_args
    missing = [] if repoless else [flag for flag in _REQUIRED_ARGS if flag not in until_args]
    if missing:
        raise Refused(
            f"{' and '.join(missing)} must be given: a unit has no working directory worth "
            "inheriting, so a service without an explicit repository would drain whatever "
            "the supervisor happened to start it in")
    if repoless:
        CONFIG_DIR.mkdir(parents=True, exist_ok=True)
        repo = str(CONFIG_DIR)
    else:
        repo = _value_of(until_args, "--repo")
    if repo is None or not Path(repo).is_absolute():
        raise Refused(
            f"--repo must be an absolute path (got {repo!r}). A relative one is resolved "
            "against the supervisor's working directory, not yours, and the service would "
            "silently work on a different repository or none at all")
    root = Path(repo)
    if not root.exists():
        raise Refused(f"--repo {root} does not exist")
    # RESOLVED, and the resolved form is what the unit carries. `/srv/repo/fleet/..` is
    # absolute and passes every check above while reading as a different directory to
    # everyone who opens the file, including the person debugging why the wrong repository
    # is being drained.
    root = root.resolve()
    until_args = install_args(until_args)
    binary = binary or _this_gbfleet()
    if repoless:
        common = root
    else:
        try:
            common = repo_root(root)
        except Exception as exc:  # noqa: BLE001 — reported as a refusal, not a traceback
            raise Refused(f"--repo {root} is not inside a git repository ({exc})") from exc
    clash = install_clash(name, kind, until_args)
    if clash:
        # Replacing it would drop the other project's unit AND its key file, silently.
        raise Refused(
            f"a service named {name!r} is already installed ({unit_path_for(name, kind)}) "
            f"and {clash}. Installing over it would replace that unit and its environment "
            "file. Pick another --name, or `gbfleet service uninstall --name "
            f"{name}` first if that drain is finished with")
    return Plan(
        name=name,
        kind=kind,
        label=label_for(name),
        unit_path=unit_path_for(name, kind),
        env_path=env_path,
        log_path=CONFIG_DIR / "logs" / f"{name}.log",
        err_path=CONFIG_DIR / "logs" / f"{name}.err.log",
        binary=binary,
        until_args=list(until_args),
        repo=root,
        common_dir=common,
        # Captured, never defaulted. See the module docstring: the vendor CLIs are not on a
        # supervisor's PATH, and every one of them is the reason this service exists.
        path_env=path_env if path_env is not None else os.environ.get("PATH", ""),
        every=every,
        credential=credential,
        renamed=chosen and name != DEFAULT_NAME,
    )


_IDENTITY_FLAGS = ("--repo", "--project")


def install_clash(name: str, kind: str, until_args: list[str]) -> str:
    """Why installing `until_args` as `name` would replace somebody else's drain (GRPH-2553).

    Empty when there is no unit of that name, or when it drains the same repository and the
    same project — that is a reinstall, and replacing it is the point. A unit whose arguments
    cannot be read back is not judged: there is nothing to compare, and refusing would make
    a hand-edited unit impossible to reinstall.
    """
    if not unit_path_for(name, kind).exists():
        return ""
    existing = until_args_of(name, kind)
    if existing is None:
        return ""
    for flag in _IDENTITY_FLAGS:
        have, want = _identity(existing, flag), _identity(until_args, flag)
        if have != want:
            return f"drains {flag} {have or '(none)'}, not {want or '(none)'}"
    return ""


def _identity(args: list[str], flag: str) -> str | None:
    value = _value_of(args, flag)
    if flag == "--repo" and value:
        return str(Path(value).resolve())
    return value


def _free_name(until_args: list[str], kind: str) -> str:
    """`DEFAULT_NAME`, or the first `drain-N` no other repository or project holds."""
    candidate, n = DEFAULT_NAME, 1
    while install_clash(candidate, kind, until_args):
        n += 1
        candidate = f"{DEFAULT_NAME}-{n}"
    return candidate


def _this_gbfleet() -> str:
    """The gbfleet that will run in the unit. THIS one, wherever possible.

    Three sources, in this order, and the order is the point:

    1. `sys.argv[0]`, when it is an executable called `gbfleet`. The operator typed a program;
       installing a different one is not a thing to do quietly.
    2. The console script beside `sys.executable` — the same environment's `bin/gbfleet`. This
       is the `python -m gbfleet.cli` case, where argv[0] is a source file no supervisor can
       exec, and it is also every venv that is not on PATH. Without it, a checkout's own
       gbfleet is invisible while a `uv tool` copy elsewhere gets installed instead.
    3. `shutil.which`, the ambient answer, last.

    Reaching PATH first would install a DIFFERENT gbfleet than the one that is running — a
    `uv tool` copy while you stand in a checkout's venv, which is exactly the situation this
    gets developed in.
    """
    running = Path(sys.argv[0])
    if running.name.startswith("gbfleet") and running.is_file():
        resolved = running.resolve()
        # `os.access(X_OK)` is not the right question on Windows: a console script is a
        # launcher `.exe`, and the extensionless name is not what CreateProcess will run.
        if WINDOWS or os.access(resolved, os.X_OK):
            return str(resolved)
    # NOT `.resolve()` — a venv's `bin/python` is a symlink to the interpreter it was made
    # from, so resolving lands in that interpreter's bin and the venv's own console script
    # becomes invisible. Measured: it fell through to PATH and picked the `uv tool` copy.
    # pip writes `gbfleet.exe` on Windows, not an extensionless shim.
    for script in ("gbfleet", "gbfleet.exe"):
        sibling = Path(sys.executable).parent / script
        if sibling.is_file() and (WINDOWS or os.access(sibling, os.X_OK)):
            return str(sibling)
    found = shutil.which("gbfleet")
    if not found:
        raise Refused(
            "cannot find an absolute path to gbfleet. A unit cannot run a name it has to "
            "look up on a PATH it does not have — install it with "
            "`uv tool install graphban-fleet` and try again")
    return str(Path(found).resolve())


def install_args(until_args: list[str]) -> list[str]:
    """The `until` argv a unit carries for `until_args`, worked out without the disk.

    `make_plan` installs exactly this, so `drain create` can compare it with its dry run
    before anything is cloned (GRPH-1975). `--repo` is resolved the way `make_plan`
    resolves it; `Path.resolve` does not need the directory to exist yet.
    """
    repo = _value_of(until_args, "--repo")
    if repo is None:
        return list(until_args)
    return _replace_value(until_args, "--repo", str(Path(repo).resolve()))


def _replace_value(args: list[str], flag: str, value: str) -> list[str]:
    out = list(args)
    for i, arg in enumerate(out):
        if arg == flag and i + 1 < len(out):
            out[i + 1] = value
            return out
        if arg.startswith(f"{flag}="):
            out[i] = f"{flag}={value}"
            return out
    return out


def _value_of(args: list[str], flag: str) -> str | None:
    for i, arg in enumerate(args):
        if arg == flag:
            return args[i + 1] if i + 1 < len(args) else None
        if arg.startswith(f"{flag}="):
            return arg.split("=", 1)[1]
    return None


def render(plan: Plan) -> bytes:
    if plan.kind == "launchd":
        return _render_launchd(plan)
    if plan.kind == "schtasks":
        return _render_schtasks(plan)
    return _render_systemd(plan).encode()


def _iso_duration(seconds: int) -> str:
    """Task Scheduler wants `PnYnMnDTnHnMnS`. Prefer whole minutes when the delay is one."""
    if seconds >= 60 and seconds % 60 == 0:
        return f"PT{seconds // 60}M"
    return f"PT{seconds}S"


def _render_schtasks_runner(plan: Plan) -> str:
    """cmd.exe wrapper: source the owner-only env file, set PATH, run until once.

    Task Scheduler has no EnvironmentFile and no Restart=always. The env file stays out of
    the task XML (world-readable via `schtasks /Query /XML` on some hosts); PATH is set here
    AND marked in the XML comment so `status` can read it back. The task's LogonTrigger
    Repetition is what restarts after `until` exits — including exit 0, which is idle success.
    """
    env = str(plan.env_path)
    path = plan.path_env.replace('"', "")
    binary = str(plan.binary)
    args = " ".join(f'"{a}"' if (" " in a or "\\" in a) else a for a in plan.until_args)
    # `for /f` reads KEY=VALUE lines; the env file is exactly one such line today.
    return (
        "@echo off\r\n"
        f"rem {_PATH_COMMENT}{path}\r\n"
        + (f"rem {_CREDENTIAL_COMMENT}{plan.credential}\r\n" if plan.credential else "")
        + f'if exist "{env}" for /f "usebackq eol=# tokens=1,* delims==" %%a in ("{env}") '
        f'do set "%%a=%%b"\r\n'
        f'set "PATH={path}"\r\n'
        f'set "{SERVICE_NAME_ENV}={plan.name}"\r\n'
        f'set "{SERVICE_EVERY_ENV}={plan.every}"\r\n'
        f'"{binary}" until {args}\r\n'
    )


def _render_schtasks(plan: Plan) -> bytes:
    """Task Scheduler 1.2 XML. InteractiveToken, never a Session-0 service.

    **LogonType=InteractiveToken** is the LaunchAgent analogue: the task runs in the logged-on
    user's session, where vendor CLI logins live, and stops at logout. S4U / password-based
    "run whether logged on" is the linger analogue and is NOT offered until a walk proves the
    vendor CLIs survive it — DPAPI and profile-scoped settings die there (GRPH-852).

    **No `sc.exe`, no service account.** A Windows Service is Session 0; that is the refusal
    this replaces, not an implementation option.

    Repetition on the LogonTrigger is `--every`: `until` exits when idle, IgnoreNew skips a
    fire while a run is still going, and the next interval starts the next cycle.
    """
    runner = runner_path_for(plan.name)
    interval = _iso_duration(plan.every)
    # UTF-16 LE with BOM is what `schtasks /Create /XML` accepts most reliably.
    path_comment = f"{_PATH_COMMENT}{plan.path_env}"
    credential_comment = (f"<!-- {_CREDENTIAL_COMMENT}{plan.credential} -->\n"
                          if plan.credential else "")
    xml = f"""<?xml version="1.0" encoding="UTF-16"?>
<!-- {path_comment} -->
{credential_comment}<Task version="1.2" xmlns="http://schemas.microsoft.com/windows/2004/02/mit/task">
  <RegistrationInfo>
    <URI>\\{task_name(plan.name)}</URI>
    <Description>Graphban fleet drain ({plan.name}) — user-domain Task Scheduler, not a Session-0 service</Description>
  </RegistrationInfo>
  <Triggers>
    <LogonTrigger>
      <Enabled>true</Enabled>
      <Repetition>
        <Interval>{interval}</Interval>
        <StopAtDurationEnd>false</StopAtDurationEnd>
      </Repetition>
    </LogonTrigger>
    <RegistrationTrigger>
      <Enabled>true</Enabled>
    </RegistrationTrigger>
  </Triggers>
  <Principals>
    <Principal id="Author">
      <LogonType>InteractiveToken</LogonType>
      <RunLevel>LeastPrivilege</RunLevel>
    </Principal>
  </Principals>
  <Settings>
    <MultipleInstancesPolicy>IgnoreNew</MultipleInstancesPolicy>
    <DisallowStartIfOnBatteries>false</DisallowStartIfOnBatteries>
    <StopIfGoingOnBatteries>false</StopIfGoingOnBatteries>
    <ExecutionTimeLimit>PT0S</ExecutionTimeLimit>
    <StartWhenAvailable>true</StartWhenAvailable>
    <RestartOnFailure>
      <Interval>{interval}</Interval>
      <Count>3</Count>
    </RestartOnFailure>
  </Settings>
  <Actions Context="Author">
    <Exec>
      <Command>{_xml_escape(os.environ.get("ComSpec", r"C:\\Windows\\System32\\cmd.exe"))}</Command>
      <Arguments>/d /c "{_xml_escape(str(runner))}"</Arguments>
      <WorkingDirectory>{_xml_escape(str(plan.repo))}</WorkingDirectory>
    </Exec>
  </Actions>
</Task>
"""
    return xml.encode("utf-16")


def _xml_escape(value: str) -> str:
    return (value.replace("&", "&amp;")
                 .replace("<", "&lt;")
                 .replace(">", "&gt;")
                 .replace('"', "&quot;"))


def _unit_text(unit: bytes) -> str:
    """Decode a unit for literal searches. UTF-16 for Task Scheduler; UTF-8 otherwise."""
    if unit[:2] in (b"\xff\xfe", b"\xfe\xff"):
        return unit.decode("utf-16", "replace")
    return unit.decode("utf-8", "replace")


def _render_systemd(plan: Plan) -> str:
    """The unit.

    **No `User=`.** A `--user` unit already runs as that user, and naming one makes systemd
    try to set supplementary groups it may not have — every start dies `216/GROUP`, *Failed at
    step GROUP … Operation not permitted*. Learned on a real install of the server's unit and
    written down there; repeated here because the next person to add `User=` will be doing it
    for the same reasonable-sounding reason.

    `EnvironmentFile` rather than `Environment=`: the key lives in a file only this user can
    read, and a unit file may never carry one.
    """
    borrowed = (f"# {_CREDENTIAL_COMMENT} {plan.credential} — borrowed; uninstall never "
                f"deletes {plan.env_path}\n" if plan.credential else "")
    return f"""{borrowed}[Unit]
Description=Graphban fleet drain ({plan.name})
Documentation=https://github.com/asc-me/graphban/blob/main/fleet/README.md
After=network-online.target
Wants=network-online.target

[Service]
Type=simple
WorkingDirectory={plan.repo}
# The vendor CLIs are not on a supervisor's PATH. Captured from the shell that installed
# this; without it every adapter resolution fails and the service busy-restarts.
Environment=PATH={plan.path_env}
# Which service this is and how often it restarts, declared by `until` to the server so an
# answered wait reads "between runs" while the next cycle is due (GRPH-1649).
Environment={SERVICE_NAME_ENV}={plan.name}
Environment={SERVICE_EVERY_ENV}={plan.every}
# The API key, in a file only this user can read. NEVER `Environment=` — a unit file is
# world-readable, and `scripts/graphban_systemd.py:secrets_in` exists to keep it that way.
EnvironmentFile={plan.env_path}
ExecStart={' '.join(shlex.quote(a) for a in plan.argv)}
# `until` EXITS when there is no ready work, and that is success, not a crash. `on-failure`
# would therefore stop the drain the first time the backlog emptied. `always` plus a delay
# makes it a poller — and the delay is the polling interval, not just a spin guard. Each
# cycle registers one planner agent, so this number is a real cost, not a formality.
Restart=always
RestartSec={plan.every}
StandardOutput=append:{plan.log_path}
StandardError=append:{plan.err_path}

[Install]
WantedBy=default.target
"""


def _render_launchd(plan: Plan) -> bytes:
    """The job description.

    **`RunAtLoad` and `KeepAlive` are both required** — one alone gives you a service that
    looks installed and is not running. **No `UserName`**: that is a LaunchDaemon key, and
    naming it on an agent asks launchd for a privilege it will not give. Both facts are the
    server's, paid for on a real install (`scripts/graphban_service.py`).

    `sh -c` is here for one reason: launchd has no `EnvironmentFile`, and the alternative is
    `EnvironmentVariables` with a live API key inside a plist. The shell sources the same
    owner-only file the systemd unit reads, so there is one place a credential lives on this
    machine rather than two shapes of one.
    """
    sourced = (
        f"set -a; . {shlex.quote(str(plan.env_path))}; set +a; "
        f"exec {' '.join(shlex.quote(a) for a in plan.argv)}"
    )
    job = {
        "Label": plan.label,
        "ProgramArguments": ["/bin/sh", "-c", sourced],
        "WorkingDirectory": str(plan.repo),
        "RunAtLoad": True,
        "KeepAlive": True,
        # launchd's `Restart=always` plus systemd's `RestartSec`. Without it launchd uses its
        # own 10s floor, and the two platforms would back off at different rates from the
        # same unit description — a difference nobody would find until one of them was the
        # one hammering a server that was down.
        "ThrottleInterval": plan.every,
        "StandardOutPath": str(plan.log_path),
        "StandardErrorPath": str(plan.err_path),
        # PATH and the service's own name and interval (GRPH-1649). Nothing here is a secret
        # and nothing here may become one.
        "EnvironmentVariables": {"PATH": plan.path_env,
                                 SERVICE_NAME_ENV: plan.name,
                                 SERVICE_EVERY_ENV: str(plan.every)},
    }
    if plan.credential:
        # A service name, not a key: what uninstall reads to leave that file alone.
        job["EnvironmentVariables"][CREDENTIAL_ENV] = plan.credential
    return plistlib.dumps(job, sort_keys=True)


@dataclass
class Installed:
    """What actually happened, including the parts that are warnings."""

    plan: Plan
    running: bool | None = None
    detail: str = ""
    warnings: list[str] = field(default_factory=list)
    #: The full reading taken after the load, so the caller can tell an idle drain from a
    #: dead one without asking a second time and getting a different answer.
    state: "Status | None" = None


def write_env(plan: Plan, api_key: str) -> list[str]:
    """The credential file. Returns warnings, never raises on a permission it could not set."""
    plan.env_path.parent.mkdir(parents=True, exist_ok=True)
    restrict_to_owner(plan.env_path.parent)
    # Atomic (GRPH-1974): a temp file in the same directory, created owner-only, then renamed
    # over the target. A reader — the unit starting, or a second `drain create` — sees the old
    # file or the new one, never a half-written key, and the key is never on disk under a
    # wider mode for the moment between a write and a chmod.
    tmp = plan.env_path.with_name(f".{plan.env_path.name}.{os.getpid()}.tmp")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(f"{API_KEY_ENV}={api_key}\n")
        restrict_to_owner(tmp)
        os.replace(tmp, plan.env_path)
    except BaseException:
        try:
            tmp.unlink()
        except OSError:
            pass
        raise
    restrict_to_owner(plan.env_path)
    # Asked for, then CHECKED. The platform where the request quietly does nothing is exactly
    # the platform where nobody was looking (GRPH-584), and this file holds a live key.
    if not is_owner_only(plan.env_path):
        return [f"{plan.env_path} could not be restricted to you and may be readable by "
                f"others on this host; it contains a live API key"]
    return []


def installed_unit_path(name: str, *, kind: str = "") -> Path:
    """The unit file already written for `name`.

    Refuses with ``nothing to run`` when that file is not there: `install --name X`
    with no `until` arguments is a reload, and a reload of a unit nobody wrote is
    still a fresh install that has not been told what to run (GRPH-1872).
    """
    found = host()
    kind = kind or found.kind
    if not kind:
        raise Refused(found.why)
    path = unit_path_for(name, kind)
    if not path.is_file():
        raise Refused(_NOTHING_TO_RUN)
    return path


def refresh_env(name: str, api_key: str, *, kind: str = "") -> list[str]:
    """Rewrite the unit's own `<name>.env` from `api_key` (a reload picks up a drifted key).

    A unit that borrows another service's credential does not own that file, so it is left
    alone; so is a reload with no key. Returns warnings, like `write_env`.
    """
    kind = kind or host().kind
    if not api_key or not kind or borrowed_credential(name, kind):
        return []
    from types import SimpleNamespace
    return write_env(SimpleNamespace(env_path=env_path_for(name)), api_key)  # type: ignore[arg-type]


def reload_installed(name: str, *, kind: str = "") -> Status:
    """Load the unit already on disk for `name`, without rewriting it.

    This is what `gbfleet service install --name X` does when no `until` arguments
    follow. Status prints that command for a unit that is installed but not loaded;
    the arguments are already in the unit, and asking for them again is why the
    remedy used to refuse. launchd gets `bootstrap gui/<uid>`; systemd gets
    `--user enable --now`. The file's bytes are not touched.
    """
    found = host()
    kind = kind or found.kind
    path = installed_unit_path(name, kind=kind)
    _load_existing(name, kind, path)
    return _status_after_load(name, kind)


def _status_after_load(name: str, kind: str) -> Status:
    """Whether the job stayed up, read after it has had a chance to exit or settle.

    Accepted is not running. `until` exits when there is no ready work, and a read
    in the same instant as the load is a coin flip (GRPH-1312).
    """
    time.sleep(SETTLE)
    state = status(name, kind=kind)
    waited = 0.0
    while state.running and waited < HEALTH_WINDOW:
        time.sleep(HEALTH_POLL)
        waited += HEALTH_POLL
        state = status(name, kind=kind)
    return state


def _load_existing(name: str, kind: str, path: Path) -> str:
    """Hand the supervisor the unit file that is already written. Do not render another.

    The return is the supervisor's own words. Whether it took is `status`'s to say.
    """
    if kind == "launchd":
        domain = _launchd_gui_domain()
        if domain is None:
            raise Refused(
                "launchd domain needs a numeric uid; os.getuid is absent, so this unit "
                "cannot be bootstrapped")
        # The plist path is the job. No bootout first: this is the not-loaded case,
        # and bootout of a label launchd does not have is not the load.
        # A job launchd already has is left alone, and status is the verdict on it.
        return _bootstrap_launchd(domain, label_for(name), path, booted_out=False)[1]
    if kind == "schtasks":
        tn = task_name(name)
        # `/Create /F` re-registers the task from the XML already on disk. It does
        # not write that file; a `/Change` of a task the scheduler has dropped
        # would refuse, which is the not-loaded case again.
        code, out = _run(["schtasks", "/Create", "/TN", tn, "/XML", str(path), "/F"])
        if code != 0:
            return out
        _code, run_out = _run(["schtasks", "/Run", "/TN", tn])
        return (out + ("\n" + run_out if run_out else "")).strip()
    # A unit file systemd has dropped (LoadState=not-found) is invisible to
    # `enable` until the user manager re-reads the directory. That re-read is not
    # a rewrite of the file.
    _run(["systemctl", "--user", "daemon-reload"])
    _code, out = _run(["systemctl", "--user", "enable", "--now", unit_name(name)])
    return out


def _print_err(line: str) -> None:
    print(line, file=sys.stderr)


def push_check(repo: Path) -> tuple[bool | None, str]:
    """GRPH-2640. Can `repo` create a branch on its remote? `(answer, line to print)`.

    The same probe `until` runs at start (`doctor.probe_push`): a dry-run push of a new
    ref. None when there is no remote to ask. The line is a fixed sentence plus the remedy;
    none of git's text, which can carry a credential.
    """
    # Imported here: doctor imports this module.
    from . import doctor as doctor_mod
    from .worktree import remote_for

    try:
        remote = remote_for(repo)
    except Exception:  # noqa: BLE001 - a check that cannot run is said, never raised
        remote = ""
    if not remote:
        return None, f"push check: {repo} has no remote to push to; not checked"
    probe = doctor_mod.probe_push(repo, remote)
    if probe.ok:
        return True, f"push check: {remote} accepts a new branch from {repo}"
    return False, (f"push check FAILED ({probe.cause}): {probe.detail}. A drain here spawns "
                   f"no builder until it can push. {probe.remedy}")


def install(plan: Plan, api_key: str, *,
            report: Callable[[str], None] | None = None) -> Installed:
    """Write, load, and then ask the supervisor whether it is actually running.

    **Accepted is not running**, on both platforms. `launchctl bootstrap` returning 0 means
    launchd took the job, not that it stayed up; `systemctl --user enable --now` succeeds for
    a unit that exits immediately. So the last step is a fresh `status()` read, and its answer
    is what gets reported.
    """
    if not api_key and not plan.credential:
        raise Refused(
            f"${API_KEY_ENV} is not set in this shell. The service needs it, and it is read "
            "from your environment now rather than typed on a command line, because argv is "
            f"world-readable. To reuse an installed service's key instead, pass "
            f"`--credential <service>` (e.g. `--credential {DEFAULT_NAME}`)")
    if plan.credential and not plan.env_path.is_file():
        # Checked at plan time too; re-read here because the file can go in between.
        raise Refused(
            f"--credential {plan.credential}: {plan.env_path} does not exist. "
            "No unit was written")
    unit = render(plan)
    # Two guards, and the second is the one that cannot be fooled. `secrets_in` finds a
    # credential put where credentials go; this finds THIS key wherever it ended up —
    # smuggled through an `until` argument, say, which is a shape no marker list covers.
    #
    # Length-gated, because a substring search over a whole unit file is only meaningful for
    # a string long enough not to occur by accident. Found on the walk: `GBFLEET_API_KEY=x`
    # refused the install, since "x" appears in every path in the file. A real key is
    # `gbk_` plus entropy; anything shorter than `_MIN_KEY` is not one, and letting a
    # nonsense key through this check costs nothing — it will fail at the server instead.
    #
    # Decoded, not raw bytes: Task Scheduler XML is UTF-16, and a UTF-8 search over it would
    # miss a key that is sitting in the file in plain sight (GRPH-852).
    if len(api_key) >= _MIN_KEY and api_key in _unit_text(unit):
        raise Refused(
            "refusing to write a unit that contains the API key itself. It reached the file "
            "through an argument rather than the environment file; a unit is world-readable")
    leaked = secrets_in(unit)
    if leaked:
        raise Refused(
            "refusing to write a unit that would carry a credential: "
            + "; ".join(leaked)
            + ". A unit file is world-readable; the key belongs in the environment file")
    # GRPH-2640. Before anything is written: a drain whose push credential is read-only
    # fails every new-branch spawn, and nothing said so. Reported, not refused — a
    # review-only drain needs no push — and printed now, then again as a warning.
    if "--all-projects" in plan.until_args:
        pushable, push_line = None, ""  # no repository, nothing to push (GRPH-3434)
    else:
        pushable, push_line = push_check(plan.repo)
        (report or _print_err)(push_line)
    # A borrowed credential is never written: the file belongs to the service that owns it,
    # and a second copy of the same key is what `--credential` exists to avoid (GRPH-2293).
    warnings = [] if plan.credential else write_env(plan, api_key)
    if pushable is False:
        warnings.append(push_line)
    plan.log_path.parent.mkdir(parents=True, exist_ok=True)
    plan.unit_path.parent.mkdir(parents=True, exist_ok=True)
    plan.unit_path.write_bytes(unit)
    if plan.kind == "schtasks":
        # The runner holds PATH and sources the env file. Written beside the env file, removed
        # with uninstall, never handed to a test that did not ask for a real scheduler.
        runner = runner_path_for(plan.name)
        runner.write_text(_render_schtasks_runner(plan), encoding="utf-8", newline="\r\n")
        restrict_to_owner(runner)
        detail = _load_schtasks(plan)
    elif plan.kind == "launchd":
        loaded, detail = _load_launchd(plan)
        if not loaded:
            # Not asked of `status` alone: a job still being torn down is listed with a pid,
            # and that is the OLD drain, which nothing will start again (GRPH-2790).
            state = replace(status(plan.name, kind=plan.kind), running=False, last_exit=None,
                            not_loaded=True)
            return Installed(plan=plan, running=False, detail=detail, warnings=warnings,
                             state=state)
    else:
        detail = _load_systemd(plan)
    # A beat before asking, then the health window (GRPH-1312). One reading is a coin flip
    # for a job that refuses at startup: it reads "running" and is gone a second later.
    state = _status_after_load(plan.name, plan.kind)
    if plan.kind == "systemd" and linger() is False:
        warnings.append(
            "this user has no linger, so systemd stops your services when your last session "
            f"ends — a drain installed over ssh dies at logout. Fix it with "
            f"`loginctl enable-linger {user_tag()}`")
    if plan.kind == "schtasks":
        warnings.append(
            f"logout policy: {LOGON_WHEN_LOGGED_ON} — the LaunchAgent analogue; the task "
            "stops when this user logs out. \"Run whether logged on\" is not offered: vendor "
            "CLIs that need a profile have not been walked in that mode")
    return Installed(plan=plan, running=state.running, detail=detail, warnings=warnings,
                     state=state)


def quiet_state_path(name: str) -> Path:
    """Where a service drain remembers how many empty cycles it has already seen."""
    return CONFIG_DIR / "quiet" / f"{name}.json"


def note_quiet_cycle(name: str, prd: str) -> int:
    """Count one more cycle in which `prd` had nothing open. A different PRD starts at 1.

    Each launchd start is a fresh process, so the count has to live on disk. A
    read that fails is cycle 1, not a silent zero that never reaches the stop.
    """
    path = quiet_state_path(name)
    data: dict = {}
    try:
        loaded = json.loads(path.read_text(encoding="utf-8"))
        if isinstance(loaded, dict):
            data = loaded
    except (OSError, json.JSONDecodeError):
        data = {}
    if data.get("prd") != prd:
        data = {"prd": prd, "cycles": 0}
    data["cycles"] = int(data.get("cycles") or 0) + 1
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data), encoding="utf-8")
    return int(data["cycles"])


def notice_state_path(name: str) -> Path:
    """Where a service drain keeps the last notice it sent (GRPH-1916)."""
    return CONFIG_DIR / "notice" / f"{name}.json"


def record_notice(name: str, notice: dict) -> None:
    """Remember the notice `until` just sent, so `service status` can read it back.

    Written only when the server said the notice changed something, so the file is the
    last change of state. `working` is kept too: it supersedes an older drained/stalled.
    A write that fails is dropped; the notice itself already went out.
    """
    path = notice_state_path(name)
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(notice), encoding="utf-8")
    except OSError:
        return


def last_notice(name: str) -> dict | None:
    """The last recorded notice, or None when there is none or it cannot be read."""
    try:
        loaded = json.loads(notice_state_path(name).read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return None
    return loaded if isinstance(loaded, dict) and loaded.get("outcome") else None


def notice_lines(notice: dict | None) -> list[str]:
    """What `service status` prints for the last notice. "stalled (held)" is a drain stall;
    "stalled (silent)" is the `loop_silent` check and is never printed here."""
    if not notice:
        return []
    outcome = str(notice.get("outcome") or "")
    when = str(notice.get("sent_at") or "unknown time")
    if outcome == "drained":
        return [f"  last notice: drained, sent {when}"]
    if outcome == "stalled":
        lines = [f"  last notice: stalled (held), sent {when}"]
        stuck = notice.get("no_progress")
        if isinstance(stuck, dict):
            # GRPH-2428. The stall was the drain going nowhere: the passes and what they cost.
            spend = stuck.get("spend") if isinstance(stuck.get("spend"), dict) else {}
            lines.append(
                f"    no progress for {stuck.get('count')} passes; spent "
                f"{spend.get('tokens', 0)} tokens over {spend.get('children', 0)} children")
        for row in notice.get("open") or []:
            if isinstance(row, dict):
                lines.append(f"    {row.get('item')}: {row.get('reason')}")
        return lines
    return [f"  last notice: {outcome}, sent {when}"]


# ---- GRPH-2428: a drain that stopped for no progress reads `stalled`, not `running` ----
#
# Its own file, not the last notice: every later cycle may post another notice (`stuck`,
# `working` for another item) and overwrite that one, while the stall is still in force.
# `until` writes this when the count reaches its limit and removes it on the first pass
# that makes progress, or once a person clears a stopped item.

def no_progress_state_path(name: str) -> Path:
    """Where a service drain keeps the no-progress stall in force."""
    return CONFIG_DIR / "no-progress" / f"{name}.json"


def record_no_progress(name: str, stall: dict) -> None:
    """Remember the stall (`count`, `reason`, `items`, `spend`, `refusals`). A write that
    fails is dropped; the notice and the item blockers already say it."""
    path = no_progress_state_path(name)
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(stall), encoding="utf-8")
    except OSError:
        return


def clear_no_progress(name: str) -> None:
    """The drain moved again, or a person let its items go."""
    try:
        no_progress_state_path(name).unlink()
    except OSError:
        return


def last_no_progress(name: str) -> dict | None:
    """The stall in force, or None when there is none or it cannot be read."""
    try:
        loaded = json.loads(no_progress_state_path(name).read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return None
    return loaded if isinstance(loaded, dict) and loaded.get("count") else None


# ---- GRPH-2457: the stage totals of the last item the drain completed ----

def stage_totals_state_path(name: str) -> Path:
    """Where a service drain keeps the stage totals of the last item it saw merged."""
    return CONFIG_DIR / "stage-timings" / f"{name}.json"


def record_stage_totals(name: str, completed: dict) -> None:
    """Remember `{item, completed_at, totals}`. A write that fails is dropped."""
    path = stage_totals_state_path(name)
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(completed), encoding="utf-8")
    except OSError:
        return


def last_stage_totals(name: str) -> dict | None:
    """The last completed item's totals, or None when none is recorded or readable."""
    try:
        loaded = json.loads(stage_totals_state_path(name).read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return None
    return loaded if isinstance(loaded, dict) and loaded.get("item") else None


def stage_lines(completed: dict | None) -> list[str]:
    """What `service status` prints for the last completed item: every stage, in order."""
    from .drain_outcome import stage_totals_line

    line = stage_totals_line(completed)
    return [f"  last completed: {line}"] if line else []


def reset_quiet_cycle(name: str) -> None:
    """The PRD has open items again. The empty-cycle count does not carry over."""
    try:
        quiet_state_path(name).unlink()
    except OSError:
        return


def _launchd_gui_domain() -> str | None:
    """`gui/<numeric uid>` for launchctl, or None where `os.getuid` does not exist.

    Windows has no `os.getuid`. A test that forces `host()` to launchd still
    runs this branch there, and `hostos.user_tag()` is a name on Windows.
    launchctl's domain is `gui/<numeric uid>`, so a missing uid is not a name.
    """
    getuid = getattr(os, "getuid", None)
    if getuid is None:
        return None
    return f"gui/{getuid()}"


def stop_restarting(name: str) -> str:
    """Unload this service so a clean exit is not started again (GRPH-1645).

    The unit file keeps `KeepAlive` / `Restart=always`. An already-installed job
    stops because this process boots it out, not because anybody re-renders the
    plist. A one-off `until` does not call this. An unknown host is a no-op.
    """
    found = host()
    if found.kind == "launchd":
        domain = _launchd_gui_domain()
        if domain is None:
            return "launchd domain needs a numeric uid; os.getuid is absent"
        _code, out = _run(["launchctl", "bootout", f"{domain}/{label_for(name)}"])
        return out
    if found.kind == "systemd":
        _code, out = _run(["systemctl", "--user", "disable", "--now", unit_name(name)])
        return out
    if found.kind == "schtasks":
        tn = task_name(name)
        _run(["schtasks", "/End", "/TN", tn])
        _code, out = _run(["schtasks", "/Change", "/TN", tn, "/DISABLE"])
        return out
    return found.why


def _launchd_lacks(printed: str) -> bool:
    """`launchctl print` looked and the job is not there, as opposed to not answering."""
    return "could not find service" in printed.lower()


def _bootstrap_launchd(domain: str, label: str, unit: Path, *,
                       booted_out: bool) -> tuple[bool, str]:
    """Bootstrap `unit` once launchd no longer has `label`. `(loaded, launchctl's words)`.

    BOOTOUT IS ASYNCHRONOUS. A bootstrap while the old job is still exiting fails with a
    message that names the wrong problem ("Bad request", "service already loaded"), and an
    immediate retry fails the same way when the old job is a drain reaping its children
    (GRPH-2790). So after a bootout this polls ``launchctl print`` until the label is gone,
    then bootstraps, and retries a refused bootstrap, all inside `UNLOAD_WINDOW`.

    With ``booted_out=False`` a label launchd already has is simply loaded.
    """
    deadline = time.monotonic() + UNLOAD_WINDOW
    gone = not booted_out
    while True:
        code, printed = _run(["launchctl", "print", f"{domain}/{label}"])
        # An exit 0 that describes nothing is not a job.
        if code == 0 and printed.strip():
            if gone:
                # The old job had left, so this one is ours, whatever bootstrap exited with.
                return True, printed
            said = f"launchd still has the old job {UNLOAD_WINDOW:.0f}s after bootout"
        else:
            # A print that could not answer is not proof the old job left, so it does not
            # set `gone`. Trying the bootstrap is harmless either way: launchd refuses it.
            gone = gone or _launchd_lacks(printed)
            code, said = _run(["launchctl", "bootstrap", domain, str(unit)])
            if code == 0:
                return True, said
            said = said or f"launchctl bootstrap exited {code}"
        if time.monotonic() >= deadline:
            return False, said
        time.sleep(UNLOAD_POLL)


def _bootout_and_bootstrap(label: str, unit: Path) -> tuple[bool, str]:
    """Replace a launchd job with the unit on disk. Never ``kickstart``.

    ``launchctl kickstart -k`` on a job whose state is ``spawn scheduled`` blocks
    until ``ThrottleInterval`` elapses. That interval is the drain's poll, minutes
    by default, and there is no ``until`` process while launchd waits, so the
    command looks hung (GRPH-2592). ``bootout`` drops the scheduled spawn;
    ``bootstrap`` loads the plist again and ``RunAtLoad`` starts it without that wait.

    False means launchd does not have the new job. Nothing will load it later: KeepAlive
    does not apply to a job that was booted out, so the caller has to say so.
    """
    domain = _launchd_gui_domain()
    if domain is None:
        raise Refused(
            "launchd domain needs a numeric uid; os.getuid is absent, so this unit "
            "cannot be bootstrapped")
    # Idempotent: booting out something that is not loaded is not interesting.
    _run(["launchctl", "bootout", f"{domain}/{label}"])
    return _bootstrap_launchd(domain, label, unit, booted_out=True)


def _load_launchd(plan: Plan) -> tuple[bool, str]:
    return _bootout_and_bootstrap(plan.label, plan.unit_path)


def not_loaded_line(name: str, kind: str, unit: Path | None, why: str) -> str:
    """A reload that left the unit on disk with no job behind it, and what fixes it."""
    # launchctl answers over several lines; this is one.
    said = " ".join(why.split()) or "the supervisor gave no reason"
    return (f"{name}: installed but NOT loaded, so it will not restart ({kind}, {unit}) — "
            f"{said}. Run `gbfleet service install --name {name}`")


#: What ``launchctl print`` says while KeepAlive is waiting out ThrottleInterval.
#: ``launchctl list`` shows the same job as ``-`` in the PID column, which is also how an
#: exited drain looks, so the restart path has to read ``print`` (GRPH-2592).
_SPAWN_SCHEDULED = "spawn scheduled"


@dataclass(frozen=True)
class Restarted:
    """What ``gbfleet service restart`` found after the reload, without waiting the throttle.

    ``running is None`` means the supervisor would not say. That is not "not running"
    and not "scheduled": a missing answer is nobody looked.
    """

    name: str
    kind: str
    running: bool | None = None
    scheduled: bool = False
    #: UTC ``YYYY-MM-DDTHH:MM:SSZ``, set only when ``scheduled``.
    next_start: str = ""
    detail: str = ""
    unit_path: Path | None = None
    #: The reload took and the unit is in a state install already accepts: running,
    #: idle between cycles, or an unsettled clean exit. Distinct from ``running`` so an
    #: idle drain is not reported as a failed restart.
    accepted: bool = False

    def line(self) -> str:
        if self.running:
            return f"{self.name}: running ({self.kind}, {self.unit_path})"
        if self.scheduled and self.next_start:
            return (f"{self.name}: scheduled, next start {self.next_start} "
                    f"(spawn scheduled)")
        if self.running is None:
            why = self.detail or "the supervisor would not say"
            return (f"{self.name}: installed at {self.unit_path}, running unknown — {why}")
        return self.detail or f"{self.name}: NOT running ({self.kind}, {self.unit_path})"


def restart(name: str = DEFAULT_NAME, *, kind: str = "") -> Restarted:
    """Reload an installed service and return without waiting on a spawn throttle.

    On launchd this is bootout, a wait of at most `UNLOAD_WINDOW` for the old job to
    leave, bootstrap, then one ``launchctl print``. A job launchd does not have at the end
    is reported as not loaded and is never `accepted` (GRPH-2790). A job
    still in ``spawn scheduled`` is reported with its next start (now plus the
    unit's ``ThrottleInterval``). It does not call ``kickstart -k`` (GRPH-2592).
    """
    found = host()
    kind = kind or found.kind
    if not kind:
        raise Refused(found.why)
    path = installed_unit_path(name, kind=kind)
    if kind == "launchd":
        return _restart_launchd(name, path)
    if kind == "schtasks":
        tn = task_name(name)
        _run(["schtasks", "/End", "/TN", tn])
        _run(["schtasks", "/Run", "/TN", tn])
    else:
        _run(["systemctl", "--user", "restart", unit_name(name)])
    state = status(name, kind=kind)
    # Idle and unsettled are what `until` does after a clean exit. systemctl restart
    # returning into that state is the reload having taken, not a failure.
    accepted = bool(state.running or state.idle or state.unsettled)
    return Restarted(name=name, kind=kind, running=state.running, scheduled=False,
                     accepted=accepted, detail=state.line(), unit_path=path)


def _restart_launchd(name: str, path: Path) -> Restarted:
    label = label_for(name)
    loaded, said = _bootout_and_bootstrap(label, path)
    if not loaded:
        # No print here: while the old job is still exiting, print describes that one.
        return _restarted_not_loaded(name, path, said)
    domain = _launchd_gui_domain()
    target = f"{domain}/{label}" if domain else label
    code, printed = _run(["launchctl", "print", target])
    return _restarted_from_launchd_print(name, path, code, printed)


def _restarted_not_loaded(name: str, path: Path, why: str) -> Restarted:
    return Restarted(name=name, kind="launchd", running=False, unit_path=path,
                     detail=not_loaded_line(name, "launchd", path, why))


def _launchctl_value(text: str, key: str) -> str:
    """The value of the first ``key = value`` line in ``launchctl print`` output."""
    want = key.strip().lower()
    for line in text.splitlines():
        if "=" not in line:
            continue
        left, _, right = line.partition("=")
        if left.strip().lower() == want:
            return right.strip()
    return ""


def _throttle_seconds(unit: Path) -> int:
    """The unit's ``ThrottleInterval``, or the drain default when the plist does not say."""
    try:
        job = plistlib.loads(unit.read_bytes())
    except (OSError, ValueError, plistlib.InvalidFileException):
        return RESTART_SEC
    raw = job.get("ThrottleInterval") if isinstance(job, dict) else None
    if isinstance(raw, int) and not isinstance(raw, bool) and raw > 0:
        return raw
    return RESTART_SEC


def _next_start_utc(unit: Path) -> str:
    """When a throttled spawn is due: now plus the unit's ThrottleInterval, in UTC.

    ``launchctl print`` names the state and not a clock time. The interval is the
    wait ``kickstart -k`` would have blocked on. After bootout the throttle starts
    over, so the full interval is the next start, not a leftover of the old wait.
    """
    when = time.time() + _throttle_seconds(unit)
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(when))


def _restarted_from_launchd_print(name: str, path: Path, code: int, printed: str) -> Restarted:
    state = _launchctl_value(printed, "state").lower()
    try:
        pid = int(_launchctl_value(printed, "pid"))
    except ValueError:
        pid = 0
    if state == "running" or pid > 0:
        return Restarted(name=name, kind="launchd", running=True, accepted=True,
                         unit_path=path, detail=printed)
    if state == _SPAWN_SCHEDULED:
        return Restarted(name=name, kind="launchd", running=False, scheduled=True,
                         accepted=True, next_start=_next_start_utc(path), unit_path=path,
                         detail=printed)
    if code != 0 and _launchd_lacks(printed):
        return _restarted_not_loaded(name, path, printed)
    why = printed or f"launchctl print exited {code}"
    return Restarted(name=name, kind="launchd", running=None, unit_path=path, detail=why)


def _load_systemd(plan: Plan) -> str:
    _run(["systemctl", "--user", "daemon-reload"])
    code, out = _run(["systemctl", "--user", "enable", "--now", unit_name(plan.name)])
    if code != 0:
        return out
    return _run(["systemctl", "--user", "restart", unit_name(plan.name)])[1]


def _load_schtasks(plan: Plan) -> str:
    """Register the XML with Task Scheduler. Never `sc.exe`.

    `/F` replaces an existing task of the same name so re-install is idempotent. `/Create`
    alone does not always start it (RegistrationTrigger should, and does not always); `/Run`
    is the enable --now equivalent.
    """
    tn = task_name(plan.name)
    code, out = _run(["schtasks", "/Create", "/TN", tn, "/XML", str(plan.unit_path), "/F"])
    if code != 0:
        return out
    run_code, run_out = _run(["schtasks", "/Run", "/TN", tn])
    return (out + ("\n" + run_out if run_out else "")).strip() or f"registered {tn}"


#: ``idle`` consults this set: ``_NOT_BETWEEN_RUNS``. ``""`` is "the log was read and
#: named nothing" (GRPH-1698). ``stalled`` exits non-zero, so it is excluded from idle
#: defensively and is not unsettled. ``merge-pending`` exits 0 while a signed-off pull
#: request is still open (GRPH-1818): reading it as idle is how that PR was left behind.
#: ``prd-closed`` and ``no-open-items`` are the same exclusion (GRPH-1645).
_NOT_A_DRAINED_EXIT = frozenset(_NOT_BETWEEN_RUNS)
_UNSETTLED_EXIT = frozenset({"", "unready", "merge-pending", "reach-refused"})


@dataclass(frozen=True)
class Status:
    """Three answers about a service, never two.

    `installed=None` and `running=None` both mean *nobody could ask*, which is not the same as
    *no* — a box with no user-domain supervisor and a box with a stopped service look
    identical to anything that reports a bare boolean.
    """

    name: str
    kind: str
    installed: bool | None = None
    running: bool | None = None
    unit_path: Path | None = None
    detail: str = ""
    linger: bool | None = None
    path_env: str = ""
    #: What it exited with last time, or None if nobody could say. **The field that makes
    #: `running: False` readable.** `until` exits when there is no ready work, so a healthy
    #: drain is NOT running for most of every cycle — and reporting that as a fault would
    #: make the check cry wolf at exactly the moment the fleet is behaving correctly. Zero
    #: means idle between runs; non-zero means it died.
    last_exit: int | None = None
    #: Windows logout policy, named rather than guessed (GRPH-852). Empty on POSIX.
    logon_policy: str = ""
    #: Why it died, when it is not running and last exited non-zero (GRPH-1312): the
    #: latest run's summary, or its stderr when that was written during or after the run
    #: (GRPH-2318); `NO_LATEST_REASON` when neither is from the latest run. Empty otherwise.
    reason: str = ""
    #: The newest `until` run's JSON `reason` from the drain's log (GRPH-1698). None means the
    #: log was not consulted; "" means it was and held no reason.
    run_reason: str | None = None
    unready: int = 0
    #: `GBC-125 bound_seat_refused (reach)` when `run_reason` is `stalled` (GRPH-1643).
    #: Empty when the log named the stall without a `refused` row. On `stuck` (GRPH-1962)
    #: it names each unfinished item and its reason, from the summary's `stuck` list.
    stall: str = ""
    #: The process is alive and the loop has logged `loop_silent` (GRPH-1786). A pid is
    #: not a working drain: launchd kept the 2026-11-20 process as running for 50 minutes
    #: after it stopped writing.
    stalled: bool = False
    #: The last drain notice written under GRPH-1912, or None (GRPH-1916).
    notice: dict | None = None
    #: "live", "stalled", "absent", "unread", or "" when status did not look at the log.
    #: Empty is the constructed-Status default and still reads as running.
    log_state: str = ""
    #: The unit file exists and the supervisor has no job, so it will not restart
    #: (GRPH-1852). False is not "loaded": a listed job that has exited stays False
    #: and keeps its exit line. Only True is the fault.
    not_loaded: bool = False
    #: The environment file the installed unit loads (GRPH-2293). The path only — status
    #: never reads or prints the key. None when not installed.
    env_path: Path | None = None
    #: The service whose file that is, when the unit borrowed it with `--credential`.
    credential: str = ""
    #: The no-progress stall in force (GRPH-2428): `{count, reason, items, spend, ...}`, or
    #: None. The drain spawned children for several passes and nothing moved, so it stopped
    #: spawning for those items and told a person. Read before `running`: the process is
    #: restarted every interval, and on GBC-P24 it read `running` for seven hours.
    no_progress: dict | None = None
    #: GRPH-2457. `{item, completed_at, totals}` for the last item this drain saw merged:
    #: seconds per stage, waiting to be picked through waiting to merge. None when none.
    stage_totals: dict | None = None

    @property
    def no_progress_phrase(self) -> str:
        """`no progress for 3 passes in a row (...); spent ...; the children were told: ...`"""
        stall = self.no_progress or {}
        return str(stall.get("reason") or
                   f"no progress for {stall.get('count')} passes in a row")

    @property
    def idle(self) -> bool:
        """Installed, not running, and last exited cleanly: the normal state between cycles.

        A closed PRD and a PRD with nothing open for several cycles are clean exits
        that must not read as "idle between runs" — that reading is what kept
        launchd restarting them (GRPH-1645). A clean exit whose reason is
        ``merge-pending`` is not this either (GRPH-1818): the pull request is still open.
        A unit file with no job behind it is not idle either: nothing will start it.
        """
        if self.not_loaded:
            return False
        if self.no_progress:
            # GRPH-2428. Stopped and waiting on a person is not the pause between cycles.
            return False
        return self._exited_clean and self.run_reason not in _NOT_A_DRAINED_EXIT

    @property
    def _exited_clean(self) -> bool:
        return bool(self.installed) and self.running is False and self.last_exit == 0

    @property
    def unsettled(self) -> bool:
        """Exited 0 but NOT idle: `unready`, `merge-pending`, no readable reason, or a
        no-progress stall in force (GRPH-2428).

        Not a crash either — the drain ran and exited cleanly — so install and doctor must not
        report it as dead; they print `line()` instead. ``merge-pending`` (GRPH-1818) is a
        signed-off pull request still open, the same shape as ``unready`` (GRPH-1698): exit 0,
        queue not drained.
        """
        if self._exited_clean and self.no_progress:
            # GRPH-2428. Exited 0 and stopped for no progress: not idle, and not a crash.
            return True
        return self._exited_clean and self.run_reason in _UNSETTLED_EXIT

    def line(self) -> str:
        where = self.kind
        if self.logon_policy:
            where = f"{self.kind}, {self.logon_policy}"
        if not self.kind:
            return f"{self.name}: unknown — {self.detail}"
        if not self.installed:
            return f"{self.name}: not installed ({where})"
        if self.not_loaded:
            # Distinct from "last exit unknown": that one is a loaded job whose exit
            # launchd would not say. This one will not be restarted (GRPH-1852).
            return (
                f"{self.name}: installed but not loaded, so it will not restart "
                f"({where}, {self.unit_path}). "
                f"Run `gbfleet service install --name {self.name}` again."
            )
        if self.running is None:
            return f"{self.name}: installed at {self.unit_path}, running unknown — {self.detail}"
        if self.no_progress and (self.running or self.last_exit in (None, 0, 1)):
            # GRPH-2428. Before `running` and before `idle`. Exit 0 and 1 are a drain's own
            # outcomes; any other exit is a start-up refusal or a crash, and that is said.
            return (f"{self.name}: stalled: {self.no_progress_phrase} "
                    f"({where}, {self.unit_path})")
        if self.running:
            if self.stalled:
                return f"{self.name}: stalled ({where}, {self.unit_path})"
            if self.log_state == "unread":
                return f"{self.name}: running, log unread ({where}, {self.unit_path})"
            if self.log_state == "absent":
                return f"{self.name}: running, no log yet ({where}, {self.unit_path})"
            return f"{self.name}: running ({where}, {self.unit_path})"
        if self.run_reason == "stalled":
            phrase = self.stall or "a ready item stayed refused"
            return f"{self.name}: stalled: {phrase} ({where}, {self.unit_path})"
        if self.run_reason == "stuck":
            # GRPH-1962. Not idle: the PRD still has build items that are not done
            # and not parked on a person.
            phrase = self.stall or "the PRD has unfinished items"
            return f"{self.name}: stuck: {phrase} ({where}, {self.unit_path})"
        if self.run_reason == "waiting":
            # GRPH-2579. Not idle: the only remaining work waits on a linked
            # project's item, and the phrase names that item.
            phrase = self.stall or "waiting on a linked project's item"
            return f"{self.name}: waiting: {phrase} ({where}, {self.unit_path})"
        if self.run_reason == "reach-refused":
            # GRPH-2727. Not idle between runs: only reach-refused items remain, and a
            # planner's ack_reach or a person clears them — a restart re-reads the same
            # prose and gets the same refusal.
            phrase = self.stall or "only reach-refused items remain"
            return (f"{self.name}: reach-refused: {phrase}; a planner's ack_reach or a "
                    f"person clears it ({where}, {self.unit_path})")
        if self.run_reason == REASON_PRD_CLOSED:
            return (f"{self.name}: PRD closed; not restarting "
                    f"({where}, {self.unit_path})")
        if self.run_reason == REASON_NO_OPEN:
            return (f"{self.name}: no open items for {QUIET_CYCLES} cycles; not restarting "
                    f"({where}, {self.unit_path})")
        if self.idle:
            return (f"{self.name}: idle between runs, last exit 0 ({where}, "
                    f"{self.unit_path})")
        if self.unsettled:
            if self.run_reason == "unready":
                return (f"{self.name}: unready, last exit 0, {self.unready} line item(s) "
                        f"filed but not claimable ({where}, {self.unit_path})")
            if self.run_reason == "merge-pending":
                return (f"{self.name}: merge-pending, last exit 0, a signed-off pull "
                        f"request is still open ({where}, {self.unit_path})")
            return (f"{self.name}: last exit 0, reason unknown ({where}, {self.unit_path})")
        exit_code = "unknown" if self.last_exit is None else str(self.last_exit)
        said = f" — {self.reason}" if self.reason else ""
        return (f"{self.name}: NOT running, last exit {exit_code} ({where}, "
                f"{self.unit_path}){said}")


def status(name: str = DEFAULT_NAME, *, kind: str = "") -> Status:
    found = host()
    kind = kind or found.kind
    policy = LOGON_WHEN_LOGGED_ON if kind == "schtasks" else ""
    if not kind:
        return Status(name=name, kind="", detail=found.why)
    unit = unit_path_for(name, kind)
    if not unit.exists():
        return Status(name=name, kind=kind, installed=False, unit_path=unit,
                      linger=linger(), path_env=_path_in(unit, kind),
                      logon_policy=policy)
    if kind == "launchd":
        alive, detail, last_exit = _running_launchd(label_for(name))
    elif kind == "schtasks":
        alive, detail, last_exit = _running_schtasks(name)
    else:
        alive, detail, last_exit = _running_systemd(name)
    # The runners say `_NOT_LOADED` only when they looked and the job was absent.
    # A failed `launchctl` stays `running is None` and must not land here.
    not_loaded = detail == _NOT_LOADED
    died = alive is False and last_exit not in (None, 0)
    # Read the summary whenever the process has exited, not only on exit 0. A stall
    # exits non-zero (GRPH-1643); looking only at exit 0 left that log unread and
    # status said "NOT running" with no item.
    if alive is False and last_exit is not None:
        run_reason, unready, stall = last_run(name)
    else:
        run_reason, unready, stall = None, 0, ""
    stalled, log_state = _drain_log(name) if alive else (False, "")
    borrowed = borrowed_credential(name, kind)
    return Status(name=name, kind=kind, installed=True, running=alive, unit_path=unit,
                  detail=detail, linger=linger(), path_env=_path_in(unit, kind),
                  last_exit=last_exit, logon_policy=policy,
                  reason=exit_reason(name) if died else "",
                  run_reason=run_reason, unready=unready, stall=stall,
                  stalled=stalled, log_state=log_state, not_loaded=not_loaded,
                  notice=last_notice(name), env_path=env_path_for(borrowed or name),
                  credential=borrowed, no_progress=last_no_progress(name),
                  stage_totals=last_stage_totals(name))


def _path_in(unit: Path, kind: str) -> str:
    """The PATH the installed unit carries, read back from disk rather than assumed.

    Printed by `status` because a service that cannot find `claude` is the failure this whole
    module is most likely to produce, and the evidence is one line in a file nobody opens.
    """
    if not unit.exists():
        return ""
    try:
        if kind == "launchd":
            job = plistlib.loads(unit.read_bytes())
            return str((job.get("EnvironmentVariables") or {}).get("PATH", ""))
        if kind == "schtasks":
            raw = unit.read_bytes()
            text = raw.decode("utf-16" if raw[:2] in (b"\xff\xfe", b"\xfe\xff")
                              else "utf-8", "replace")
            for line in text.splitlines():
                if _PATH_COMMENT in line:
                    return line.split(_PATH_COMMENT, 1)[1].split("-->")[0].strip()
            return ""
        for line in unit.read_text(encoding="utf-8").splitlines():
            if line.startswith("Environment=PATH="):
                return line.split("=", 2)[2]
    except (OSError, ValueError):
        return ""
    return ""


def _running_systemd(name: str) -> tuple[bool | None, str, int | None]:
    code, out = _run(["systemctl", "--user", "is-active", unit_name(name)])
    if out == "activating":
        # GRPH-2555. `activating` is also the RestartSec wait after the main process
        # exited: SubState=auto-restart, no process in the cgroup, for the whole
        # `--every` gap. That is a drain between runs (exit 0) or a dead one (non-zero),
        # never a running one. Only a main PID is proof a gbfleet process is up.
        return _activating_systemd(name)
    if out == "active":
        return True, out, None
    if out in ("inactive", "failed", "deactivating"):
        # `inactive` is also what systemd prints for a unit file it has never
        # loaded. The exit code of a job it does not have is the wrong story
        # (GRPH-1852): Restart= will not fire. None from the probe is "could
        # not ask", which stays the exit line rather than this alarm.
        if _systemd_job_loaded(name) is False:
            return False, _NOT_LOADED, None
        return False, out, _last_exit_systemd(name)
    return None, out or f"systemctl said nothing (exit {code})", None


#: The SubState systemd holds a unit in while it waits RestartSec to start it again.
_SYSTEMD_AUTO_RESTART = "auto-restart"
#: Detail for a unit in that wait. Not running; the exit that put it there is `last_exit`.
_WAITING_TO_RESTART = "waiting to restart (auto-restart)"


def _systemd_show(name: str, *props: str) -> dict[str, str] | None:
    """`systemctl --user show` for `props` as a dict, or None when systemd will not say."""
    code, out = _run(["systemctl", "--user", "show", unit_name(name),
                      *(f"--property={p}" for p in props)])
    if code != 0 or "=" not in out:
        return None
    fields: dict[str, str] = {}
    for line in out.splitlines():
        if "=" not in line:
            continue
        key, _, value = line.partition("=")
        fields[key.strip()] = value.strip()
    return fields


def _activating_systemd(name: str) -> tuple[bool | None, str, int | None]:
    """Read an `is-active` of `activating` from SubState and MainPID (GRPH-2555).

    `auto-restart` is the wait between runs: not running, and ExecMainStatus is the exit
    that ended the last run, so status can say idle (0) or name the failure (non-zero).
    Any other activating SubState is running only with a main PID. When systemd will not
    say, running is unknown — `activating` alone is not proof.
    """
    fields = _systemd_show(name, "ActiveState", "SubState", "MainPID", "ExecMainStatus")
    if fields is None:
        return None, "activating; systemctl show would not say whether a process is up", None
    sub = fields.get("SubState", "")
    last: int | None
    try:
        last = int(fields.get("ExecMainStatus", ""))
    except ValueError:
        last = None
    if sub == _SYSTEMD_AUTO_RESTART:
        return False, _WAITING_TO_RESTART, last
    try:
        pid = int(fields.get("MainPID", "0") or 0)
    except ValueError:
        pid = 0
    if pid > 0:
        return True, f"activating ({sub or 'unknown'}), pid {pid}", None
    return None, f"activating ({sub or 'unknown'}) with no main process", None


def _systemd_job_loaded(name: str) -> bool | None:
    """Whether systemd has this unit loaded and will start it.

    False when LoadState is not ``loaded``, or the unit file is disabled, masked,
    or not-found: the file on disk is not a job. None when ``systemctl show``
    will not say — that is not "not loaded".
    """
    code, out = _run(["systemctl", "--user", "show", unit_name(name),
                      "--property=LoadState", "--property=UnitFileState"])
    if code != 0 or "=" not in out:
        return None
    fields: dict[str, str] = {}
    for line in out.splitlines():
        if "=" not in line:
            continue
        key, _, value = line.partition("=")
        fields[key.strip()] = value.strip()
    load = fields.get("LoadState")
    unit_file = fields.get("UnitFileState")
    if load is None and unit_file is None:
        return None
    if load not in (None, "", "loaded"):
        return False
    if unit_file in _SYSTEMD_WILL_NOT_START:
        return False
    return True


def _last_exit_systemd(name: str) -> int | None:
    """`ExecMainStatus` — what the last run returned. None when systemd will not say."""
    code, out = _run(["systemctl", "--user", "show", unit_name(name),
                      "--property=ExecMainStatus"])
    if code != 0 or "=" not in out:
        return None
    try:
        return int(out.rsplit("=", 1)[1].strip())
    except ValueError:
        return None


def _running_launchd(label: str) -> tuple[bool | None, str, int | None]:
    """`launchctl list` prints `PID Status Label`, and a crash-looping job is still listed.

    A `-` in the PID column is a job launchd knows about and is not running — which is why
    presence in the listing is not the answer. The server's installer reported "installed"
    against exactly that row.

    The middle column is the LAST EXIT STATUS, and for this service it is the whole story: a
    drain that exits 0 is idle between cycles, and one that exits non-zero is broken. Both
    look identical from the PID column alone.
    """
    code, out = _run(["launchctl", "list"])
    if code != 0:
        return None, out, None
    for line in out.splitlines():
        parts = line.split(None, 2)
        if len(parts) == 3 and parts[2] == label:
            try:
                last = int(parts[1])
            except ValueError:
                last = None
            if parts[0] == "-":
                return False, f"last exit {parts[1]}", last
            return True, f"pid {parts[0]}", last
    # The plist can outlive the job. KeepAlive never restarts a label launchd
    # does not have, which is not "we could not read the exit code" (GRPH-1852).
    return False, _NOT_LOADED, None


def _running_schtasks(name: str) -> tuple[bool | None, str, int | None]:
    """`schtasks /Query /V /FO LIST` — Status and Last Result.

    Last Result `267009` (`SCHED_S_TASK_RUNNING`) means the action is still going; that is
    not an exit code. Ready + Last Result 0 is idle between cycles, the same reading
    launchd's `- 0 label` row gives.
    """
    code, out = _run(["schtasks", "/Query", "/TN", task_name(name), "/V", "/FO", "LIST"])
    if code != 0:
        lowered = out.lower()
        if "cannot find" in lowered or "does not exist" in lowered or "cannot be found" in lowered:
            return False, "not registered with Task Scheduler", None
        return None, out or f"schtasks said nothing (exit {code})", None
    status_word = ""
    last_raw = ""
    for line in out.splitlines():
        if ":" not in line:
            continue
        key, _, value = line.partition(":")
        key = key.strip().lower()
        value = value.strip()
        if key == "status":
            status_word = value
        elif key in ("last result", "last run result"):
            last_raw = value
    last: int | None = None
    if last_raw:
        try:
            # schtasks prints decimal, sometimes with leading spaces; also accept 0xHEX.
            last = int(last_raw, 0)
        except ValueError:
            last = None
    if last == _SCHED_S_TASK_RUNNING:
        last = None
    word = status_word.lower()
    if word.startswith("running"):
        return True, status_word or "Running", last
    if word.startswith("ready") or word.startswith("queued") or word.startswith("disabled"):
        return False, f"last exit {last_raw or 'unknown'}", last
    if not status_word:
        return None, out or "schtasks returned no Status line", last
    return None, status_word, last


def until_args_of(name: str, kind: str) -> list[str] | None:
    """The `until` arguments an installed unit runs, read back from disk (GRPH-1296).

    `teardown` takes nothing but a service name, so everything it acts on — the clone, the
    server, the PRD, the wave — has to come out of the unit this module wrote. None when the
    unit is missing or carries no `until` invocation this parser recognises: a guess here is
    a guess about which directory to delete.
    """
    unit = unit_path_for(name, kind)
    try:
        if kind == "launchd":
            if not unit.exists():
                return None
            job = plistlib.loads(unit.read_bytes())
            program = job.get("ProgramArguments") or []
            line = str(program[-1]) if program else ""
            if "exec " not in line:
                return None
            argv = shlex.split(line.split("exec ", 1)[1])
        elif kind == "schtasks":
            runner = runner_path_for(name)
            if not runner.exists():
                return None
            argv = []
            for line in runner.read_text(encoding="utf-8").splitlines():
                if " until " in line and not line.lstrip().lower().startswith("rem"):
                    argv = [part.strip('"') for part in shlex.split(line, posix=False)]
        else:
            if not unit.exists():
                return None
            argv = []
            for line in unit.read_text(encoding="utf-8").splitlines():
                if line.startswith("ExecStart="):
                    argv = shlex.split(line[len("ExecStart="):])
    except (OSError, ValueError, IndexError):
        return None
    if len(argv) < 2 or argv[1] != "until":
        return None
    return argv[2:]


def value_of(args: list[str], flag: str) -> str | None:
    """`--flag value` or `--flag=value` from an argv, the way `make_plan` reads `--repo`."""
    return _value_of(args, flag)


def uninstall(name: str = DEFAULT_NAME, *, kind: str = "", keep_env: bool = False) -> list[str]:
    """Stop it and remove what was written. Returns what was actually removed.

    **The environment file goes too** — when this unit wrote it. It exists only to feed this
    unit, and a live API key left in `~/.config` after an uninstall is the kind of leftover
    nobody goes looking for. A unit installed with `--credential` (GRPH-2293) borrowed
    another service's file, and deleting it would break that service: it is left alone, and
    so is any `<name>.env` the borrowing unit never wrote. On Windows the cmd runner that
    sources it is removed with it.

    This deletes files only; it never asks the server anything. `uninstall_revoking` is the
    command's path: it revokes the key this service was minted first (GRPH-2697), and passes
    `keep_env=True` when that revoke did not happen, so the file is not deleted while the key
    it holds is still live.
    """
    found = host()
    kind = kind or found.kind
    if not kind:
        raise Refused(found.why)
    removed: list[str] = []
    unit = unit_path_for(name, kind)
    # Read BEFORE the unit goes: the record of a borrowed credential lives in it.
    borrowed = borrowed_credential(name, kind)
    if kind == "launchd":
        # Windows has no os.getuid; a launchd host forced there has nothing to boot out.
        domain = _launchd_gui_domain()
        if domain is not None:
            _run(["launchctl", "bootout", f"{domain}/{label_for(name)}"])
    elif kind == "schtasks":
        _run(["schtasks", "/Delete", "/TN", task_name(name), "/F"])
    else:
        _run(["systemctl", "--user", "disable", "--now", unit_name(name)])
    paths = [unit] if borrowed or keep_env else [unit, env_path_for(name)]
    if kind == "schtasks":
        paths.append(runner_path_for(name))
    for path in paths:
        if path.exists():
            path.unlink()
            removed.append(str(path))
    if kind == "systemd":
        _run(["systemctl", "--user", "daemon-reload"])
    return removed


@dataclass
class Uninstalled:
    """What `uninstall_revoking` did. `lines` go to stdout, `problems` to stderr; any problem
    means the service's own key is still live and the command exits non-zero."""

    removed: list[str] = field(default_factory=list)
    lines: list[str] = field(default_factory=list)
    problems: list[str] = field(default_factory=list)

    @property
    def ok(self) -> bool:
        return not self.problems


def revoke_server_path(name: str) -> Path:
    """The server `name`'s recorded key is revoked on. Not a secret. It outlives the unit."""
    return CONFIG_DIR / f"{name}.revoke-server"


def _revoke_server(name: str, kind: str, gban_url) -> str:
    """The server holding `name`'s key, or "" when nothing says (GRPH-2800).

    The unit says, while it exists; what it said is written beside the key id, because a
    failed revoke removes the unit and keeps the key. With no unit and no record the default
    login is NOT an answer: another server says "not one of your keys" about a live key.
    """
    saved = revoke_server_path(name)
    args = until_args_of(name, kind)
    if args is None:
        try:
            return saved.read_text(encoding="utf-8").strip()
        except OSError:
            return ""
    server = value_of(args, "--server") or gban_url()
    if server:
        saved.parent.mkdir(parents=True, exist_ok=True)
        saved.write_text(f"{server}\n", encoding="utf-8")
    return server


def uninstall_revoking(name: str = DEFAULT_NAME, *, kind: str = "") -> Uninstalled:
    """`gbfleet service uninstall`: revoke the key minted for this service, then remove it.

    GRPH-2697. Deleting `<name>.env` without asking the server left a credential with no
    expiry valid for anyone holding a copy. So, before the file goes:

    - **Only a key gbfleet minted for this service is revoked**, named by the id `drain
      create` recorded beside it (`<name>.key-id`), through the same checks `drain remove`
      uses (`drain.resolve_key_id`). A key from `$GBFLEET_API_KEY` has no record: it is the
      person's own, and is never revoked. A borrowed credential (`--credential`) belongs to
      another service and is neither revoked nor removed. A key another installed service's
      env file also holds is not revoked: that would stop the other service.
    - **Revoke, then delete.** When the revoke cannot happen — no server, no session, a
      record that does not check out — the unit is still stopped and removed, but the env
      file and its record are kept, the problem says the key is still live and how to revoke
      it, and the caller exits non-zero. Running uninstall again retries, on the server the
      unit named (`<name>.revoke-server`); with neither, it says so and asks no server.
    """
    found = host()
    kind = kind or found.kind
    if not kind:
        raise Refused(found.why)
    from . import client as client_mod
    from . import drain as drain_mod

    done = Uninstalled()
    env = env_path_for(name)
    # Read BEFORE the unit goes: the borrowing and the server both live in it.
    borrowed = borrowed_credential(name, kind)
    record = drain_mod.key_id_path(name)
    recorded = "" if borrowed else drain_mod._recorded_key_id(name)
    keep_env = False
    if borrowed:
        done.lines.append(f"key: borrowed from {borrowed!r}; not revoked, and its file is "
                          "left alone")
    elif not recorded:
        if env.exists():
            done.lines.append(f"key: not revoked: no {record.name} records a key gbfleet "
                              "minted for this service, so the key in its file is yours "
                              f"(from ${API_KEY_ENV}). Revoke it in Settings > API keys if "
                              "nothing else uses it")
    else:
        key = drain_mod._read_key(env)
        others = drain_mod.sharers(name, key, kind) if key else []
        if others:
            done.lines.append(f"key: {recorded} NOT revoked: the env file of "
                              f"{', '.join(others)} holds the same key, and revoking it "
                              "would stop them")
        else:
            server = _revoke_server(name, kind, client_mod.gban_url)
            if not server:
                keep_env = True
                done.problems.append(
                    f"key {recorded} was NOT revoked and is still LIVE: no unit or "
                    f"{revoke_server_path(name).name} says which server this drain used, so "
                    "none was asked. Revoke it in Settings > API keys on that server, then "
                    f"delete {env} and {record}")
            else:
                why = _revoke_recorded(drain_mod, client_mod, server, name, key, kind, done)
                if why:
                    keep_env = True
                    done.problems.append(
                        f"key {recorded} was NOT revoked and is still LIVE on {server}: "
                        f"{why}. Revoke it in Settings > API keys, or run `gbfleet service "
                        f"uninstall --name {name}` again once that is fixed. {env} is kept "
                        "until then")
        key = ""
    done.removed = uninstall(name, kind=kind, keep_env=keep_env)
    if not keep_env and not borrowed:
        for path in (record, revoke_server_path(name)):
            try:
                path.unlink()
                done.removed.append(str(path))
            except OSError:
                pass
    return done


def _revoke_recorded(drain_mod, client_mod, server: str, name: str, key: str, kind: str,
                     done: Uninstalled) -> str:
    """Revoke `name`'s recorded key on `server`. "" when revoked, else why it was not."""
    try:
        ledger = drain_mod.open_ledger(server)
    except client_mod.NoSession as exc:
        return f"{exc}; run `gban --server {server} login` first"
    except (client_mod.ServerUnreachable, client_mod.ToolFailed) as exc:
        return f"cannot reach the server: {exc}"
    lookup = drain_mod.resolve_key_id(ledger, name, key, kind)
    if not lookup.key_id:
        return lookup.why
    try:
        ledger.revoke_key(lookup.key_id)  # type: ignore[attr-defined]
    except (client_mod.ServerUnreachable, client_mod.ToolFailed) as exc:
        return f"the revoke failed: {exc}"
    shown = f", prefix {lookup.prefix}" if lookup.prefix else ""
    done.lines.append(f"key: revoked {lookup.key_id}{shown}")
    return ""
