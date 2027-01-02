"""Launching a child on a seat the server issued, and killing it when the time comes.

PRD-22 D-b, D-c, D-d, D-f. The supervisor holds no authority here: it starts a process
holding a seat the *server* minted, to do work the *server* arbitrates. What it owns is
the process — starting it in its own worktree, noticing when it never registered, and
ending it.

**Exit is the normal end of a worker's life, not a failure** (D-c). A spawned worker
takes `wait_seconds=0`, works what it claims and exits on empty; the idling moves to
the supervisor, which is a few MB of Python and free.

**Killing never cleans up.** The worktree is left exactly as it is and salvage happens
at reap (`worktree.reap`). A kill that tidied would be a kill that could destroy work,
and the four cases below all happen when something has already gone sideways.
"""

from __future__ import annotations

import os
import secrets
import shutil
import signal
import subprocess
import tempfile
import time
from contextlib import suppress
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from enum import Enum
from pathlib import Path
from typing import Any, Callable

from . import seat as seat_mod
from . import observe
from .hostos import (CHILD_MARKER_ENV, WINDOWS, ProcessTree, is_owner_only, pid_is_alive,
                     pid_is_zombie, process_identity_match, process_start_token, spawn_kwargs)
from .progress import Output
from . import shim as shim_mod
from .seat import Seat

#: How long a child gets to register before it is presumed broken. Seconds, not the
#: seat's 30 minutes: S2 requires that a broken adapter fail loudly rather than produce
#: a child that runs and never registers — the silent drop, which is indistinguishable
#: from a slow start until something puts a bound on "slow".
REGISTRATION_WINDOW = 90.0

#: Between SIGTERM and SIGKILL. Long enough for a vendor CLI to flush and exit.
TERM_GRACE = 10.0

_STDOUT = "stdout.log"
_STDERR = "stderr.log"


class Reason(str, Enum):
    """The only four things that kill a child (PRD-22 D-d).

    `fleet_idle` is deliberately absent: the worker exits itself on empty per D-c, and
    two things owning one transition is how they come to disagree about it.
    """

    ASKED = "asked"  # an explicit `stop`
    LEASE_LAPSED = "lease_lapsed"  # deadline reached with no successful heartbeat
    SCALED_DOWN = "scaled_down"  # --max-workers lowered
    SHUTDOWN = "shutdown"  # the supervisor is going away
    NEVER_REGISTERED = "never_registered"  # the bounded window above
    #: PRD-22 §7 authorises a max wall-clock per child as one of the three things the
    #: supervisor "enforces because it can measure them" — and D-d's list of kill cases
    #: does not include it. The two sections disagree. Following §7, because the whole
    #: point it argues is that a limit people rely on which silently does not bind is
    #: worse than no limit at all, and a wall-clock cap that never fires is exactly that.
    WALL_CLOCK = "wall_clock"
    #: The server is reachable, answering, and no longer counts this child — while its
    #: process is still alive. D-d's backstop (GRPH-452).
    #:
    #: Deliberately NOT named `seat_revoked`, because the supervisor cannot prove that.
    #: A revoked seat, a revoked credential and a child whose MCP client died all look
    #: identical from here: the roster stops listing it, or lists it `offline`. What is
    #: observable is that the server has stopped counting it, and all three mean the same
    #: thing operationally — the claim is gone and the process is spending money without
    #: one. Naming it for the cause would be asserting something unmeasured.
    SEAT_GONE = "seat_gone"
    #: The item this child was building is already `done`. A process left alive keeps
    #: committing on the same branch, and the next push moves that branch past the fix
    #: (GRPH-1053). `review` is not this reason: the child stays up to publish the
    #: revision (GRPH-987) and to review other work (PRD-39). The push guard refuses a
    #: review push that would clobber a commit already in the trunk.
    ITEM_LANDED = "item_landed"
    #: The server answered the supervisor's roster read with a tool error (GRPH-1669). A
    #: child the supervisor cannot see is one nobody supervises: no wall clock, no reap, no
    #: push. Stopped rather than orphaned.
    SERVER_ERROR = "server_error"


#: How often an adopted pid that is not our child is re-read with `ps` for a zombie state.
ZOMBIE_RECHECK_SECONDS = 5.0


class AttachedProcess:
    """A pid another supervisor spawned, duck-typed as `Popen` for `stop` / `running`.

    P30 D7. The original `Popen` died with the previous supervisor. A live pid stays
    running while its token or marker matches, or identity is unknown. A reused pid
    is dead to us, not ours to signal (GRPH-3298).
    """

    def __init__(self, pid: int, start_token: str | None, *, marker: str = "") -> None:
        self.pid = pid
        self.start_token = start_token
        self._marker = marker
        self.returncode: int | None = None
        #: `waitpid` said this pid is not our child, so only `ps` can see it as a zombie.
        self._not_ours = False
        self._zombie_checked = float("-inf")

    def poll(self) -> int | None:
        if self.returncode is not None:
            return self.returncode
        reaped = self._reap()
        if reaped is not None:
            self.returncode = reaped
            return reaped
        if not pid_is_alive(self.pid):
            self.returncode = 0
            return 0
        if self._is_zombie():
            # GRPH-2494. `kill(pid, 0)` succeeds on a zombie, so `pid_is_alive` alone kept
            # an exited reviewer in `live` and its review rows waiting on it for 17 minutes.
            self.returncode = 0
            return 0
        now = process_start_token(self.pid)
        # A false exit drops the child from the keep list and sweeps its helpers.
        match = process_identity_match(self.pid, self.start_token, now, self._marker)
        if match is False:
            self.returncode = 0
            return 0
        if match is True and now:
            self.start_token = now
        return None

    def _reap(self) -> int | None:
        """The exit code when this pid is OUR child and has exited, reaping it (GRPH-2494).

        A drain cycle re-adopts the children its previous cycle spawned, in the same
        process, so the adopted pid is often still ours to `waitpid`. Nothing else would
        reap it: the original `Popen` is gone. None when it is running or not our child.
        """
        if WINDOWS or self.pid <= 0:
            return None
        try:
            pid, status = os.waitpid(self.pid, os.WNOHANG)
        except ChildProcessError:
            self._not_ours = True
            return None
        except OSError:
            return None
        if pid == 0:
            return None
        return os.waitstatus_to_exitcode(status)

    def _is_zombie(self) -> bool:
        """Whether the pid has exited and a parent that is not us has not reaped it. Read
        with `ps`, so at most once per `ZOMBIE_RECHECK_SECONDS`. Our own child never gets
        here as a zombie: `_reap` collected it."""
        if not self._not_ours:
            return False
        now = time.monotonic()
        if now - self._zombie_checked < ZOMBIE_RECHECK_SECONDS:
            return False
        self._zombie_checked = now
        return pid_is_zombie(self.pid)

    def wait(self, timeout: float | None = None) -> int:
        if self.poll() is not None:
            return int(self.returncode or 0)
        deadline = None if timeout is None else time.monotonic() + timeout
        while True:
            if self.poll() is not None:
                return int(self.returncode or 0)
            if deadline is not None and time.monotonic() >= deadline:
                raise subprocess.TimeoutExpired(f"pid {self.pid}", timeout)
            time.sleep(0.05)

    def identity_match(self) -> bool | None:
        """Positive identity for `stop` (GRPH-3302): True only on a matching start token or
        marker. Unknown (None) or a proven mismatch (False) both mean "do not signal". The
        legacy re-read is on so an rc23 token still proves identity after an upgrade."""
        now = process_start_token(self.pid)
        return process_identity_match(self.pid, self.start_token, now, self._marker, read_legacy=True)


class LaunchFailed(RuntimeError):
    """The child could not be started, or died before registering.

    Names the adapter, the exit code and the tail of stderr, because the planner must
    be able to tell *your adapter is broken* from *the supervisor is gone* (D-a).
    """


class NeverRegistered(LaunchFailed):
    """The child exited, or was killed at its window, without calling `register_agent`.

    GRPH-2118. A subclass so every `except LaunchFailed` keeps working. It carries the
    adapter and the last line the child printed, so a drain can count consecutive ones per
    adapter and name a vendor that refuses every call (a 403 on the model) as a dead adapter
    instead of logging the same `never_registered` forever.
    """

    def __init__(self, message: str, adapter: str = "", said: str = "") -> None:
        super().__init__(message)
        self.adapter = adapter
        self.said = said


class VendorRefused(NeverRegistered):
    """The vendor's API refused the model before the child could register (GRPH-2629).

    Still a `NeverRegistered`: a drain that sees three of these still marks the adapter
    dead. A subclass so a bench run can name it `vendor_refused` instead of plumbing.
    qwen-code exits 0, prints `[API Error: 403 ...]` on stdout, and always warns about
    `--yolo` on stderr — the warning is not this failure.
    """


class ModelLimited(LaunchFailed):
    """One model's usage limit, not a dead adapter and not the whole account (GRPH-2665).

    Not a `NeverRegistered`: three of those mark the adapter dead, and a Fable limit is
    not Opus being broken. `reset_at` is the parsed instant the model can be offered
    again; None means the vendor's clock could not be read and the hold lasts this process.
    """

    def __init__(self, message: str, adapter: str = "", said: str = "", model: str = "",
                 reset_text: str = "", reset_at=None) -> None:
        super().__init__(message)
        self.adapter = adapter
        self.said = said
        self.model = model
        self.reset_text = reset_text
        self.reset_at = reset_at


class VendorLimit(LaunchFailed):
    """The VENDOR ACCOUNT is out of quota — not a broken adapter (GRPH-829).

    A subclass, so every existing `except LaunchFailed` keeps working and this can only ever
    make a failure MORE specific. The distinction is worth a type rather than a flag because
    the two call for opposite responses: a broken adapter is a config to fix and the wave
    should stop and say so; an exhausted account is a clock, and spawning the next child into
    the same account will fail identically in under a second.

    `reset` is whatever the vendor said about when it comes back, quoted rather than parsed.
    A timezone-bearing phrase like `12:20pm (America/New_York)` is more useful to the operator
    as the vendor's own words than as this package's guess at a datetime.
    """

    def __init__(self, message: str, adapter: str = "", said: str = "") -> None:
        super().__init__(message)
        self.adapter = adapter
        self.said = said


def build_holdings(agent: dict) -> list[dict]:
    """The agent's BUILD leases only — never its review claims (GRPH-1001).

    The roster reports both kinds since GRPH-1001, tagged `hold: build | review`, because a
    review claim stops an item as surely as a lease does and a supervisor could not see it.
    Everything in gbfleet that consumes `holdings`, though, was written when the list could
    only be build leases, and acts on them accordingly: it salvages a reaped child's branch
    onto them, releases them, and counts them as work in progress. A review claim is none of
    those things — releasing one is `claim_review`'s business, and attaching a reviewer's
    salvage branch to the item it was reviewing would file the reviewer's work under the
    BUILDER's name.

    An older server sends no `hold` at all. Default to "build", because that is what every
    holding meant before the field existed — treating an unlabelled hold as a review claim
    would make a current supervisor stop salvaging against an older deployment.
    """
    return [h for h in (agent.get("holdings") or [])
            if (h or {}).get("hold", "build") != "review"]


def review_holdings(agent: dict) -> list[dict]:
    """The agent's REVIEW claims only — the complement of `build_holdings` (GRPH-1413).

    A review-only seat never holds a build lease, so its `held_items` stays empty for its
    whole life. Whether a reviewer has claimed is read from here instead. Kept apart from
    `held_items` because salvage and release act on that list.
    """
    return [h for h in (agent.get("holdings") or [])
            if (h or {}).get("hold", "build") == "review"]


@dataclass(frozen=True)
class Launch:
    """Everything one adapter needs to start one child. GRPH-449 builds these."""

    adapter: str
    argv: list[str]
    #: Absolute. Inside the worktree only where a vendor forces it (Cursor).
    seat_path: Path
    config: dict
    instruction: str
    #: The on-disk language `seat_path` must be written in. Carried on the Launch rather
    #: than inferred from the suffix: a `.toml` path written as JSON is a file the vendor
    #: silently ignores, and guessing from an extension is how that mistake gets made
    #: twice. `adapters.Adapter.seat_format` is the source, and a test asserts every
    #: adapter's `launch()` actually passes its own.
    seat_format: str = seat_mod.JSON
    #: What `--version` reported for the binary that will run. Carried so the child's
    #: record can name the build (S6), not just the vendor.
    binary_version: str = ""
    #: The model the CALLER named, or "" for the vendor default. Carried for the same
    #: reason as `binary_version`: a record naming the vendor but not the model cannot
    #: answer "was this the cheap one?" — which is the whole point of naming it.
    model: str = ""
    #: Fed to the child on stdin. This is how the enrolment CODE reaches a vendor whose
    #: only prompt channel is a command-line argument: argv is readable by every process
    #: on the machine, stdin is not. `grok` takes `--prompt-file` and needs neither.
    stdin_file: Path | None = None
    env: dict[str, str] = field(default_factory=dict)
    #: Variables removed from the inherited environment before `env` is laid over it. A
    #: launch on one stored entitlement must not hand the child another record's API-key
    #: variable (GRPH-P72, "The launch selects the handle").
    env_unset: tuple[str, ...] = ()
    #: Seconds this vendor's child gets to register, or None for `REGISTRATION_WINDOW`.
    #: Per launch because startup cost is per vendor (GRPH-1400): a claude child measured
    #: 67s to `register_agent` on a loaded machine, and the 90s default SIGKILLed the slow
    #: tail of healthy children with empty logs. An explicit `Limits.registration_window`
    #: still wins over this.
    registration_window: float | None = None
    #: Where this vendor was told to write a debug log, or None when it has no flag for
    #: one. `None` is a real answer and the supervisor reports it: `cursor-agent` and
    #: `gbagent` have no debug flag at all, and an operator who asked for `--debug` and
    #: silently got nothing from half the fleet has been misled about how much they can
    #: see (GRPH-579).
    debug_path: Path | None = None
    #: A private directory one adapter keeps per-child state in (OpenCode's session
    #: database and logs, GRPH-3801). Removed with the worktree, never while the child is
    #: running. None for adapters whose state lives inside the worktree or their home.
    data_dir: Path | None = None


#: Variables no child inherits, whatever its launch says (GRPH-2334). A supervisor run by
#: `gbfleet service` carries its own service name in these; a child that inherited them
#: would make every `gbfleet` command and fleet test it runs believe it IS that service,
#: and `until`'s quiet path, `service install` and `service uninstall` each answer that by
#: running `launchctl bootout` on the real job. A child is never the service.
SERVICE_ONLY_ENV = ("GBFLEET_SERVICE_NAME", "GBFLEET_SERVICE_EVERY")


def inherited_environment(launch: Launch, base: dict[str, str] | None = None) -> dict[str, str]:
    """The child's environment before the shim: this process's, minus `env_unset` and the
    service's own variables (`SERVICE_ONLY_ENV`), plus `env`."""
    base = dict(os.environ) if base is None else base
    drop = {*launch.env_unset, *SERVICE_ONLY_ENV}
    return {**{k: v for k, v in base.items() if k not in drop}, **launch.env}


TEST_SECONDS_FILE = "test-seconds"


def timed_test_seconds(log_dir: Path | str) -> float | None:
    """Total seconds the child's declared test commands ran, or None when none were timed.

    None is not zero: a vendor CLI that runs its own tests is not timed, and reporting 0 for it
    would claim a measurement nobody made.
    """
    try:
        lines = (Path(log_dir) / TEST_SECONDS_FILE).read_text(encoding="utf-8").split()
        return round(sum(float(x) for x in lines), 3) if lines else None
    except (OSError, ValueError):
        return None


@dataclass
class Child:
    adapter: str
    worktree: Path
    branch: str
    #: The commit the worktree was cut from, carried so what the child changed can be
    #: measured after the worktree itself is gone.
    base: str
    seat_path: Path
    process: subprocess.Popen
    started_at: float
    log_dir: Path
    #: Control over the child AND everything it spawned. A vendor CLI's helpers are its
    #: own children, and signalling only the leader leaves them running and working.
    #: POSIX gets this from a session and `killpg`; Windows from a job object. `None`
    #: only for a `Child` built by hand, which `stop` handles by falling back to the pid.
    tree: "ProcessTree | None" = None
    #: Reads the child's log files to answer "is it producing anything?" — the only
    #: liveness signal that needs no network and no cooperation from the vendor. See
    #: `progress.Output` for why silence is reported and never acted on.
    output: "Output | None" = None
    #: Where the vendor was told to write its debug log, when it can. None means this
    #: adapter has no such flag, which is reported rather than left to be inferred.
    debug_path: Path | None = None
    agent_id: str | None = None
    #: PRD-36 D15: what the roster says a bound seat handed this child, captured when it
    #: registered. None when the seat was unbound or the roster predates PRD-36.
    assigned: dict | None = None
    binary_version: str = ""
    #: The enrolment's ROW id, read off the roster once the child registers. Never the
    #: code: a code is single-use and short-lived, and a log file is neither.
    seat_id: str | None = None
    #: **The load-bearing observability field** (S6). A child that never registers is a
    #: process that runs, burns money and produces nothing, while the roster simply
    #: shows one agent fewer than expected. This is what separates that from a slow
    #: start; without it the two are indistinguishable from outside.
    registration_latency: float | None = None
    #: When the roster first read this child `offline`, or None while the server still
    #: counts it. The backstop needs SUSTAINED silence rather than one reading, because
    #: `offline` is derived from `last_seen_at` and a busy child produces it exactly as a
    #: revoked one does (GRPH-452). Cleared when the child reappears, so two unrelated
    #: quiet spells are never summed into one.
    offline_since: float | None = None
    stopped_because: Reason | None = None
    #: True when this Child was rebuilt around a pid another supervisor spawned
    #: (P30 D7). `stop` must not try to put it in a new Windows job.
    attached: bool = False
    #: The unique random marker put in this child's environment at spawn (GRPH-3294).
    #: Every process the child starts inherits it, even into a new session, so the
    #: worktree sweep can prove which processes are this child's leaks. Recorded in the
    #: roster so a takeover keeps the proof. "" for a child that predates the marker or
    #: was assembled by hand — its tree is then not swept. Not a credential.
    marker: str = ""
    #: GRPH-3781. This child's own TMPDIR, made by `spawn` and removed by the drain after
    #: the child has exited. None for a Child built without one (adopt, tests).
    tmpdir: Path | None = None
    #: GRPH-3801. The child's private data directory from its Launch, removed once its
    #: worktree is reaped and never while the child is running. None for most adapters.
    data_dir: Path | None = None
    #: Last non-empty holdings the roster reported for this agent (P30 D9 bounce).
    #: `_roster` is overwritten after `release_item`, so reap must not read live
    #: holdings — those are empty and the salvage subject would have no item keys.
    held_items: list = field(default_factory=list)
    #: Items this child has CLAIMED FOR REVIEW, as the roster last read them (GRPH-1413).
    #: Not in `held_items`: a reviewer's claim is not a lease to salvage or release.
    review_items: list = field(default_factory=list)
    #: The roster has read this child holding a build or a review claim at least once
    #: (GRPH-2993). `review_items` is the current reading and is empty again after a
    #: sign-off, so it cannot say that a finished reviewer did claim.
    ever_claimed: bool = False
    #: Items this child still held when it was reaped, released for somebody else to build.
    gave_back: list = field(default_factory=list)
    #: Every item the roster has EVER read this child holding, in first-seen order (GRPH-1079).
    #: `held_items` is only the latest reading, so a bound child that hands its item to
    #: review and claims another has dropped the first one from it — and the first one is
    #: the work on the branch. Reap compares the branch against this, not the latest reading.
    #: `adopt` writes it into the children file and restores it on takeover (GRPH-1085). A
    #: rebuilt Child used to start from a fresh empty list, so the handed-off item's files
    #: were judged against whatever the child held after the restart.
    ever_held: list = field(default_factory=list)
    #: False only when this Child was rebuilt from a roster that did not record `ever_held`.
    #: A child this process spawned knows its own history, including while the list is still
    #: empty — empty-and-known is "watched, held nothing". Empty-and-unknown is "the file
    #: did not say", and reap asks the server which items this agent authored rather than
    #: treating that silence as a complete history.
    ever_held_known: bool = True
    #: worker | reviewer (P30 D2). Until must not start both as a simultaneous cohort.
    role: str = "worker"
    #: The turn budget this child was launched with, when the adapter takes one. Posted with
    #: the exit report so a child that stopped AT its budget is distinguishable from one that
    #: finished early — the same number read two ways otherwise.
    turn_budget: int | None = None
    #: Per-child wall-clock cap override (seconds). When set, watch_tick uses this instead
    #: of limits.child_wall_clock. Allows frontier/effort-8 spawns to request more time
    #: without changing the global default (GRPH-849).
    wall_clock_cap: float | None = None
    #: PRD-38 D3: this child's exit has already been reported. A flag rather than a set held
    #: by the caller, because `watch_tick` is shared by `up` and the MCP supervisor and the
    #: two would keep separate sets that disagree after an adopt.
    reported: bool = False
    #: This child's worktree has been reaped — salvaged onto its branch and removed. A flag
    #: for the same reason `reported` is one, and checked by BOTH surfaces so the wave-end
    #: reap and the on-exit reap cannot run over each other.
    reaped: bool = False
    #: The model the operator ASKED for, carried from the launch (GRPH-982). Kept so the reap
    #: can compare it with the model that actually answered: `-m bogus-name` runs the
    #: configured default with no warning anywhere, so a request and a result can differ and
    #: only the child's own record knows which.
    model: str = ""
    #: PRD-41 S1. Set by the on-exit reap so the exit post can carry the diff; None
    #: until then, which the server stores as null rather than as a zero-file shape.
    diff_shape: dict | None = None
    #: GRPH-2981. Seconds spent preparing the worktree before launch; None when not measured
    #: (an adopted child). Not persisted.
    setup_seconds: float | None = None
    #: GRPH-3731. The text the child was told, sent on the launch post. None reads as not recorded.
    instructions: str | None = None
    #: Monotonic time this process last posted `kind=lease` (GRPH-1116). 0 means it
    #: has not, so the next watch tick posts immediately. Not persisted: an adopted
    #: child starts at 0 and posts on the first tick, which is the right gap to close
    #: after a supervisor restart.
    lease_kept_at: float = 0.0
    #: GRPH-2840, `piece_report`: the block this child is the parent of (None unread, False
    #: none), when its pieces were last read, what was last logged and posted, and whether
    #: the server refused the report for good. Not persisted: an adopted child is read again,
    #: and the ledger takes the same attempts twice as one.
    block_handout: object = None
    pieces_read_at: float | None = None
    pieces_logged: dict | None = None
    pieces_posted: list | None = None
    pieces_refused: bool = False
    #: GRPH-2454 (P125 Batched hotspots). `(item, delegation id)` for every item this child
    #: was handed on a batch seat, in build order; empty for a child with one item. The
    #: roster shows this child under ONE of the seats it registered on, so without this the
    #: drain knows one item only. Not persisted: an adopted child starts empty, and a
    #: rework of one of its other items then starts fresh, as it did before batching.
    batch: tuple = ()
    #: GRPH-3576. `{item: agent id}` for the batch items this child's agents hold, one seat
    #: registration each, from the last roster read. None until a roster has been read.
    #: Not persisted, like `batch`.
    batch_holders: dict | None = None
    #: GRPH-2454. The adapter session this child was started to RESUME, or "" for a fresh
    #: child. A batch worker's session is on every item it built, so a second rework that
    #: names the same session waits for this child to exit: one session, one writer.
    resumed_session: str = ""

    @property
    def pid(self) -> int:
        return self.process.pid

    @property
    def running(self) -> bool:
        return self.process.poll() is None

    def stdout_text(self) -> str:
        path = self.log_dir / _STDOUT
        if not path.exists():
            return ""
        return path.read_text(encoding="utf-8", errors="replace")

    def tail(self, name: str = _STDERR, lines: int = 20) -> str:
        path = self.log_dir / name
        if not path.exists():
            return ""
        return "\n".join(path.read_text(encoding="utf-8", errors="replace").splitlines()[-lines:])


#: GRPH-3781. Share of the temp folder's space, or of its file limit, above which the drain
#: says so. One event per kind until the share falls back under it.
TMP_PRESSURE_SHARE = 0.80
CHILD_TMP_PREFIX = "child-tmp-"
_pressure_reported: set[str] = set()


def tmp_pressure(path: Path, share: float = TMP_PRESSURE_SHARE) -> list[dict]:
    """Which of space or file limit is above `share` on the folder's filesystem, with numbers.

    Each kind is reported once; it is reported again only after it has dropped below `share`.
    Where the filesystem has no statvfs, or reports no inode limit, nothing is said.
    """
    try:
        st = os.statvfs(path)
    except (AttributeError, OSError):
        return []
    found = []
    for kind, total, free in (("space", st.f_blocks, st.f_bavail),
                              ("files", st.f_files, st.f_ffree)):
        if not total:
            _pressure_reported.discard(kind)
            continue
        used = total - free
        if used / total >= share:
            if kind not in _pressure_reported:
                _pressure_reported.add(kind)
                unit = st.f_frsize or 1
                found.append({
                    "kind": kind, "path": str(path), "share": round(used / total, 3),
                    "used": used * unit if kind == "space" else used,
                    "total": total * unit if kind == "space" else total,
                })
        else:
            _pressure_reported.discard(kind)
    return found


def report_tmp_pressure(path: Path, share: float = TMP_PRESSURE_SHARE) -> None:
    for f in tmp_pressure(path, share):
        observe.emit(
            "tmp_pressure", limit=f["kind"], path=f["path"], share=f["share"],
            used=f["used"], total=f["total"],
            detail=(f"the temp folder's {'space' if f['kind'] == 'space' else 'file limit'} is "
                    f"{f['share']:.0%} used ({f['used']} of {f['total']})"),
        )


def _git(args: list[str], cwd: Path) -> tuple[int, str]:
    try:
        r = subprocess.run(["git", *args], cwd=str(cwd), capture_output=True, text=True,
                           timeout=60)
    except (OSError, subprocess.SubprocessError):
        return 1, ""
    return r.returncode, r.stdout


def _within(path: str | Path, root: Path) -> bool:
    """Whether `path` resolves to `root` or to somewhere under it."""
    top = os.path.normcase(os.path.realpath(root))
    try:
        return os.path.commonpath([os.path.normcase(os.path.realpath(path)), top]) == top
    except ValueError:  # another drive
        return False


def _path_of_remote(url: str) -> str | None:
    """The path a remote URL names on this machine; None when it names another host.

    Git's own rule: `file://` and a bare path are local, any other scheme is a host, and
    `host:path` is ssh unless a slash comes before the colon (or it is a Windows drive).
    """
    if url.startswith("file://"):
        path = url[len("file://"):]
        return path[1:] if WINDOWS and path[2:3] == ":" else path
    if "://" in url:
        return None
    head, colon, _rest = url.partition(":")
    if colon and "/" not in head and "\\" not in head and not (WINDOWS and len(head) == 1):
        return None
    return url


def _remotes_elsewhere(here: Path, root: Path) -> list[str] | None:
    """`rev-list` arguments naming the remotes whose refs show a commit is held elsewhere.

    A remote kept under `root` is removed with it, so a push to it is not held anywhere else.
    None when the remotes cannot be read.
    """
    rc, listed = _git(["remote", "-v"], here)
    if rc:
        return None
    local: dict[str, bool] = {}
    for line in listed.splitlines():
        name, _tab, url = line.partition("\t")
        url = url.rsplit(" (", 1)[0].strip()  # drop "(fetch)" or "(push)"
        path = _path_of_remote(url)
        inside = not url or (path is not None and _within(os.path.join(here, path), root))
        local[name] = local.get(name, False) or inside
    # A name `rev-list` would read as a pattern cannot be named to it, so it shows nothing.
    return [f"--remotes={name}" for name, inside in local.items()
            if not inside and not set(name) & set("*?[\\")]


#: More reflog entries than this in a linked worktree are not judged: the checkout is kept.
_REFLOG_TIPS = 400
_UNREAD = "its state could not be read"
_UNSAVED = "it has uncommitted or untracked files"
_UNPUSHED = "it has a commit, a stash or a reflog entry that is on no remote outside this directory"


def _why_kept(here: Path, root: Path, bare: bool = False) -> str:
    """Why the repository at `here` must outlive `root`; "" when removing it loses nothing.

    What is judged is what goes when `root` goes. A repository stored under `root` loses
    every commit it can reach, so all of them are checked: each ref (branches, tags, the
    stash, notes), each HEAD (a detached one is listed by no branch) and each reflog (older
    stashes, a commit left behind by `reset --hard` or a checkout). A worktree whose
    repository is stored outside `root` loses only its own files, its HEAD and its HEAD
    reflog; the outer repository's branches and stash stay where they are. Anything that
    cannot be read is a reason to keep.
    """
    rc, common = _git(["rev-parse", "--git-common-dir"], here)
    elsewhere = _remotes_elsewhere(here, root)
    if rc or not common.strip() or elsewhere is None:
        return _UNREAD
    if not bare:
        rc, dirty = _git(["status", "--porcelain"], here)
        if rc:
            return _UNREAD
        if dirty.strip():
            return _UNSAVED
    if _within(os.path.join(here, common.strip()), root):
        tips = ["--all", "--reflog"]
    else:
        rc, walked = _git(["rev-list", "-g", "HEAD"], here)
        tips = sorted(set(walked.split()))
        if rc or len(tips) > _REFLOG_TIPS:
            return _UNREAD
        tips.append("HEAD")
    rc, ahead = _git(["rev-list", "-n", "1", *tips, "--not", *elsewhere], here)
    if rc:
        return _UNREAD
    return _UNPUSHED if ahead.strip() else ""


def _kept_checkouts(root: Path) -> list[tuple[Path, str]]:
    """Each git repository under `root` that must not be removed, with the reason."""
    found = []
    for dirpath, dirnames, filenames in os.walk(root):
        here = Path(dirpath)
        if ".git" in dirnames or ".git" in filenames:
            if ".git" in dirnames:
                dirnames.remove(".git")
            why = _why_kept(here, root)
        elif "HEAD" in filenames and "objects" in dirnames and "refs" in dirnames:
            dirnames[:] = []  # a bare repository: it has no files of its own to judge
            why = _why_kept(here, root, bare=True)
        else:
            continue
        if why:
            found.append((here, why))
    return found


def _unpushed_checkouts(root: Path) -> list[Path]:
    """Git checkouts under `root` holding work that is on no remote (or that cannot be judged)."""
    return [here for here, _why in _kept_checkouts(root)]


def _writable(func, path, _exc):
    # Git marks object files read-only; Windows refuses to delete those.
    try:
        os.chmod(path, 0o700)
        func(path)
    except OSError:
        pass


def clear_child_tmp(child: Child) -> bool:
    """Remove the child's own temp directory once it has exited. True when it is gone.

    A directory holding a git checkout with work on no remote is kept and reported. Only the
    directory `spawn` made for this child is ever touched.
    """
    tmp = getattr(child, "tmpdir", None)
    if tmp is None or child.running or not tmp.is_dir() or tmp.is_symlink():
        return True
    kept = _kept_checkouts(tmp)
    if kept:
        observe.emit("child_tmp_kept", path=str(tmp), branch=child.branch,
                     checkouts=[str(here) for here, _why in kept],
                     reasons=[why for _here, why in kept],
                     detail="a checkout in the child's temp directory has work on no remote")
        return False
    shutil.rmtree(tmp, onerror=_writable)
    return not tmp.exists()


def clear_child_data(child: Child) -> bool:
    """Remove the child's private data directory once its worktree is gone (GRPH-3801).

    True when it is gone. A running child's directory is never touched. The directory is
    the one the adapter made for this launch, so only that path is removed.
    """
    path = getattr(child, "data_dir", None)
    if path is None:
        return True
    path = Path(path)
    if getattr(child, "running", False):
        return False
    if path.is_symlink() or path.is_file():
        try:
            path.unlink()
        except OSError:
            return False
        return not path.exists()
    if not path.exists():
        return True
    shutil.rmtree(path, onerror=_writable)
    return not path.exists()


def spawn(
    launch: Launch, worktree: Path, branch: str, log_dir: Path, base: str = "",
    shim_dir: Path | None = None
) -> Child:
    """Start one child in its own worktree, holding its own seat.

    stdout and stderr go to FILES rather than pipes. A pipe nobody drains fills its
    buffer and blocks the writer, and a headless vendor CLI is exactly the sort of
    long-running chatty process that would hit that — a child wedged on a full pipe
    looks identical to a child thinking hard about something.

    The child is put at the head of its own process group so `stop` can signal the whole
    tree. A vendor CLI that spawns its own helpers is the normal case, and signalling
    only the leader leaves them running. How that is spelled — a new session on POSIX, a
    new process group plus a job object on Windows — lives in `hostos`.
    """
    worktree = Path(worktree)
    log_dir = Path(log_dir)
    log_dir.mkdir(parents=True, exist_ok=True)

    seat_mod.write(launch.seat_path, launch.config, launch.seat_format)
    # Verified, not assumed. `seat.write` asks for the restriction; this checks it took.
    # The two are separate because the platform where the request silently did nothing is
    # exactly the platform where nobody was checking (GRPH-584). Reported rather than
    # refused: D-k says this is not a security boundary, and a workspace on a filesystem
    # with no permissions at all must not stop the fleet — it must not be quiet either.
    if not is_owner_only(launch.seat_path):
        observe.emit(
            "credential_unrestricted",
            path=str(launch.seat_path),
            what="api key",
            adapter=launch.adapter,
            detail=(
                "the seat file could not be restricted to this user and may be readable "
                "by others on this host"
            ),
        )

    # The shim goes on LAST so nothing downstream can put the real binary back in front
    # (GRPH-818). One place, because a second env-building site is a second thing to forget.
    env = shim_mod.environment(inherited_environment(launch), shim_dir)
    # GRPH-2981: where a child's declared test runs append their duration. Beside its logs,
    # never inside the worktree, which is salvaged into the child's own branch.
    env["GBFLEET_TEST_SECONDS_FILE"] = str(log_dir / TEST_SECONDS_FILE)
    # GRPH-3294: the proof of ownership the worktree sweep stops processes on. Unique per
    # child, inherited by everything it starts. Set here, after the shim, so nothing
    # downstream can drop it; recorded on the Child and persisted with the roster.
    marker = secrets.token_hex(16)
    env[CHILD_MARKER_ENV] = marker
    started = time.monotonic()
    stdin = subprocess.DEVNULL
    if launch.stdin_file is not None:
        stdin = open(launch.stdin_file, "rb")
    tmpdir = None
    try:
        # GRPH-3781: slots reuse their log directory. A previous child may have left a
        # checkout there, so only a directory created exclusively for this launch is ours.
        tmpdir = Path(tempfile.mkdtemp(prefix=CHILD_TMP_PREFIX, dir=log_dir))
        for name in ("TMPDIR", "TEMP", "TMP"):
            env[name] = str(tmpdir)
        report_tmp_pressure(tmpdir)
        process = subprocess.Popen(
            launch.argv,
            cwd=str(worktree),
            env=env,
            stdin=stdin,
            stdout=open(log_dir / _STDOUT, "wb"),
            stderr=open(log_dir / _STDERR, "wb"),
            **spawn_kwargs(),
        )
    except OSError as exc:
        if tmpdir is not None:
            with suppress(OSError):
                tmpdir.rmdir()  # No child to reap. Only discard an empty directory.
        if launch.data_dir is not None and Path(launch.data_dir).exists():
            shutil.rmtree(launch.data_dir, onerror=_writable)
        raise LaunchFailed(
            f"adapter {launch.adapter!r}: could not start {launch.argv[0]!r}: {exc}"
        ) from exc
    finally:
        if stdin is not subprocess.DEVNULL:
            stdin.close()  # the child holds its own dup

    return Child(
        adapter=launch.adapter,
        model=launch.model,
        worktree=worktree,
        branch=branch,
        base=base,
        seat_path=Path(launch.seat_path),
        process=process,
        started_at=started,
        log_dir=log_dir,
        # `spawn_kwargs()` above made it a group leader; a CTRL_BREAK stays in it.
        tree=ProcessTree(process, own_group=True),
        output=Output.watching(
            [p for p in (log_dir / _STDOUT, log_dir / _STDERR, launch.debug_path) if p],
            started_at=started,
        ),
        debug_path=launch.debug_path,
        binary_version=launch.binary_version,
        marker=marker,
        tmpdir=tmpdir,
        data_dir=Path(launch.data_dir) if launch.data_dir is not None else None,
    )


def _resolved(path: str) -> str:
    """One spelling for one directory. Falls back to the string when it cannot resolve."""
    try:
        return os.path.realpath(path) if path else path
    except OSError:
        return path


def _model_limit(line: str):
    """A named-model usage limit in the child's last line, or None (GRPH-2665).

    Imported here: `drain_outcome` does not import `spawn`, and a module-level import
    the other way would close that loop the first time both load.
    """
    if not line:
        return None
    from .drain_outcome import parse_model_limit

    return parse_model_limit(line)


def _account_limit(child: Child) -> str:
    """What the child's adapter makes of its output, or "" when the adapter is unknown here.

    Unknown adapter is "" rather than an error: `make_launch_factory` builds children whose
    `adapter` is a stand-in name for tests and probes, and a lookup that raised would turn a
    diagnostic into a crash on exactly the path that is already failing.
    """
    from .adapters import ADAPTERS

    adapter = ADAPTERS.get(child.adapter)
    if adapter is None:
        return ""
    return adapter.account_limit(child.stdout_text(), child.tail(_STDERR, 200))


#: GRPH-1040. Words a vendor prints when the ACCOUNT, not the adapter, stopped a child before
#: it registered. Matched as exact tokens (case-sensitive), never the bare word "limit": a
#: real crash that says "recursion limit" stays a crash. `insufficient_quota` is the
#: measured DashScope 429; `rate_limit` is the API error-type token; `Not logged in` is the
#: vendor CLI's own auth refusal.
_VENDOR_QUOTA_MARKS = ("insufficient_quota", "rate_limit")
_VENDOR_AUTH_MARKS = ("Not logged in",)
VENDOR_QUOTA = "vendor_quota"
VENDOR_AUTH = "vendor_auth"
#: GRPH-2629. The vendor API refused the model. Not plumbing, and not a quota clock.
VENDOR_REFUSED = "vendor_refused"
#: GRPH-2716. A tool the child needed was blocked because a headless run cannot ask for
#: approval. Measured on grok 2.0.21: the child exits 0 with an error result record whose
#: `result` is its own opening prose ("I'll register on the bound seat, ..."), while stderr
#: says `permission required: graphban__register_agent was not run, as a headless run cannot
#: ask for approval`. The prose is not the failure — this line is. Matched as the stable
#: phrase, never the bare word "permission": a crash that mentions permissions stays a crash.
_VENDOR_PERMISSION_MARKS = ("headless run cannot ask for approval",)
VENDOR_PERMISSION = "vendor_permission"


def _vendor_said(record: dict) -> str:
    """The words inside a claude/grok result record: `result`, else its error text."""
    said = record.get("result")
    if isinstance(said, str) and said.strip():
        return said.strip()
    errors = record.get("errors")
    if isinstance(errors, list):
        joined = "; ".join(str(e).strip() for e in errors if str(e).strip())
        if joined:
            return joined
    error = record.get("error")
    if isinstance(error, str) and error.strip():
        return error.strip()
    if isinstance(error, dict) and isinstance(error.get("message"), str):
        return error["message"].strip()
    return ""


def readable_stdout(stdout: str) -> str:
    """Stdout with a `--output-format json` result record replaced by the words in it.

    GRPH-2308 launches claude and grok with `--output-format json`, so a child that exits
    before registering prints its refusal INSIDE a JSON record: claude's on one long line
    whose `result` comes late in key order (a 240-char cut kept only timings), grok's
    pretty-printed so its last line is `}`. The diagnostics below read lines, so the record
    is swapped for its `result` (or error) text; any line printed beside it is kept.
    """
    from .adapters import result_record_span  # lazy: adapters import this module

    found = result_record_span(stdout)
    if found is None:
        return stdout or ""
    record, first, last = found
    lines = (stdout or "").splitlines()
    said = _vendor_said(record)
    return "\n".join([*lines[:first], *lines[last + 1:], *([said] if said else [])])


def unregistered_exit_reason(stdout: str, stderr: str) -> tuple[str, str]:
    """`(reason, line)` for a child that exited before `register_agent` (GRPH-1040).

    `reason` is `vendor_quota`, `vendor_auth`, `vendor_refused`, `vendor_permission` or
    `never_registered`; `line` is the vendor's own line that decided it, or "". Quota
    outranks auth: an exhausted plan is the clock an operator waits on, and a login prompt
    printed beside it is not the cause. A vendor API error (`[API Error:`) outranks a plain
    never-registered exit (GRPH-2629): qwen-code prints it on stdout and a yolo warning
    on stderr, and the warning is not the cause. A headless permission refusal
    (GRPH-2716) is read from either stream: grok prints it on stderr while its stdout
    record carries only prose, and quoting that prose as the death reason is the bug.
    """
    raw = stdout or ""
    stdout = readable_stdout(raw)
    for reason, marks in ((VENDOR_QUOTA, _VENDOR_QUOTA_MARKS), (VENDOR_AUTH, _VENDOR_AUTH_MARKS)):
        for stream in (stdout or "", stderr or ""):
            for line in stream.splitlines():
                if any(mark in line for mark in marks):
                    return reason, line.strip()
    for stream in (stdout or "", stderr or ""):
        for line in stream.splitlines():
            if any(mark in line for mark in _VENDOR_PERMISSION_MARKS):
                return VENDOR_PERMISSION, line.strip()
    from .adapters import vendor_api_error  # lazy: adapters import this module

    said = vendor_api_error(raw)
    if said:
        return VENDOR_REFUSED, said
    return Reason.NEVER_REGISTERED.value, ""


def _ahead_of_stderr(message: str, refusal: str) -> str:
    """Quote `refusal` before the stderr tail. Empty `refusal` leaves `message` unchanged.

    Bench keeps 200 characters of this message. The stderr tail used to come first, so
    a qwen-code yolo warning filled the cut and the 403 on stdout was never shown.
    """
    if not refusal:
        return message
    head, sep, tail = message.partition("stderr tail:")
    if not sep:
        return f"{message}\nvendor_refused: {refusal}"
    return f"{head}vendor_refused: {refusal}\nstderr tail:{tail}"


def last_output_line(stdout: str, stderr: str) -> str:
    """The last non-blank line the child printed: stdout first, then stderr (GRPH-2118).

    Stdout first because the measured refusals (`[API Error: 403 ...]`, GRPH-829's 67
    bytes) were printed there, while a vendor CLI's stderr is often runtime noise. A crash
    with nothing on stdout still names its traceback's last line from stderr. A JSON
    result record on stdout is read for its words, not its last line (GRPH-2308).
    """
    for stream in (readable_stdout(stdout), stderr or ""):
        for line in reversed(stream.splitlines()):
            if line.strip():
                return line.strip()
    return ""


#: A row the server still lists, and that cannot be a child that just started (GRPH-1088).
#: `offline` is derived from `last_seen_at`; `quarantined` is a stored refusal. Either way
#: the process we just spawned is not that row.
_ABSENT_STATES = ("offline", "quarantined")

#: The child's clock and the server's clock are not the same reading. A row written in the
#: same second the child started is this child; a row from the previous run is hours older.
_REGISTRATION_SLACK = timedelta(seconds=2)


def _started_wall(child: Child) -> datetime:
    """Wall time of `child.started_at`. That field is monotonic, not a timestamp."""
    elapsed = max(0.0, time.monotonic() - child.started_at)
    return datetime.now(timezone.utc) - timedelta(seconds=elapsed)


def _registered_at(agent: dict) -> datetime | None:
    """The roster's `registered_at`, or None when the row does not carry one.

    None does not mean "old". Fixtures and servers from before this field omit it, and
    treating that omission as "registered before the child" would refuse every child.
    A value that does not parse is the same: unknown, not earlier.
    """
    raw = agent.get("registered_at")
    if not isinstance(raw, str) or not raw.strip():
        return None
    text = raw.strip().replace("Z", "+00:00")
    try:
        parsed = datetime.fromisoformat(text)
    except ValueError:
        return None
    if parsed.tzinfo is None:
        return parsed.replace(tzinfo=timezone.utc)
    return parsed


def _cannot_be_this_child(agent: dict, child: Child, started_wall: datetime) -> bool:
    """True when this roster row is some other run's agent on the same directory.

    A reused wave name reuses the worktree path. The previous row stays listed, often
    still `working`, until presence lapses — and the first row with that path is the
    previous run (GRPH-1088). Skipping it is the match. Waiting for it to disappear
    is how the new child got stopped under the old id.
    """
    if agent.get("retired") or agent.get("dismissed"):
        return True
    if agent.get("state") in _ABSENT_STATES:
        return True
    seat = child.seat_id
    enrolment = agent.get("enrolment_id")
    # Set only when this process already knows the seat (adopt, or a test). A fresh
    # child learns `seat_id` FROM the row, so an empty seat does not filter.
    if seat and enrolment and enrolment != seat:
        return True
    registered = _registered_at(agent)
    if registered is not None and registered < started_wall - _REGISTRATION_SLACK:
        return True
    return False


def _pick_this_child(candidates: list[dict]) -> dict | None:
    """One row that can be this child, or None when the roster does not say.

    A stamp wins over an unstamped row: the server emits `registered_at`, and the
    latest one is the registration that just happened. One unstamped row still
    matches, because that is every fixture from before the field existed. Several
    unstamped rows on one path do not: taking the first is the bug.
    """
    if not candidates:
        return None
    dated: list[tuple[datetime, dict]] = []
    for agent in candidates:
        when = _registered_at(agent)
        if when is not None:
            dated.append((when, agent))
    if dated:
        return max(dated, key=lambda pair: pair[0])[1]
    if len(candidates) == 1:
        return candidates[0]
    return None


def await_registration(
    child: Child,
    roster: Callable[[], dict],
    window: float = REGISTRATION_WINDOW,
    poll: float = 1.0,
    sleep: Callable[[float], None] = time.sleep,
    clock: Callable[[], float] = time.monotonic,
) -> dict:
    """Block until the child appears on the roster, or kill it and say which adapter.

    `clock` is read for the deadline check only, on the same scale as `child.started_at`
    (monotonic). Injected so a test can advance time by its polls rather than by the wall
    clock (GRPH-2586): a loaded runner descheduled for longer than a short window used to
    give up before the first poll.

    **Matched on the worktree, then on which row can be this child.** The worktree is
    what the child reports and what this supervisor created. It is not unique across
    runs (GRPH-1088): the previous agent's row is still there, and the first row with
    that path is the previous run. Offline, quarantined, retired, dismissed, registered
    before this child started, or sitting on a different seat — none of those is this
    child. When `child.seat_id` is already set, that seat is the stronger key.

    The enrolment id has been on the roster since GRPH-451. A fresh child does not
    know it until this match reads it, so the production path filters on
    `registered_at` rather than waiting for a seat id the child does not have yet.
    It is self-reported by the child, so this is cooperative identification and not
    authentication — which is all it needs to be, since the child is ours and the
    server is what actually decides anything.
    """
    # Compared RESOLVED (GRPH-718 walk finding): the child reports `os.path.realpath` of its
    # worktree, and a supervisor started with `--workspace ../x` or through a symlink carries
    # the unresolved spelling — the same directory, two strings, and a child that registered
    # was reported never_registered and killed.
    target = _resolved(str(child.worktree))
    deadline = child.started_at + window

    def matched() -> dict | None:
        started_wall = _started_wall(child)
        candidates = []
        for agent in roster().get("agents") or []:
            if _resolved(str(agent.get("worktree") or "")) != target:
                continue
            if _cannot_be_this_child(agent, child, started_wall):
                continue
            candidates.append(agent)
        agent = _pick_this_child(candidates)
        if agent is None:
            return None
        child.agent_id = agent.get("id")
        # Available since GRPH-451 put the seat on the roster. Before that,
        # `enrolled` was a bare boolean and a supervisor could not name the seat
        # its own child had redeemed.
        child.seat_id = agent.get("enrolment_id")
        got = agent.get("assigned")
        child.assigned = got if isinstance(got, dict) else None
        child.registration_latency = time.monotonic() - child.started_at
        held = [h.get("id") for h in build_holdings(agent) if h.get("id")]
        if held:
            child.held_items = held
            child.ever_held += [i for i in held if i not in child.ever_held]
        child.review_items = [h.get("id") for h in review_holdings(agent) if h.get("id")]
        if held or child.review_items:
            child.ever_claimed = True
        return agent

    while True:
        if not child.running:
            # **Ask the roster before concluding it never registered.** A worker that
            # registers, finds nothing to claim and exits is doing the normal thing —
            # D-c says exiting on empty is the normal end of a worker's life, not a
            # failure — and a fast one can be gone before the first poll. Checking
            # liveness first reported exactly that child as a broken adapter, which is
            # both wrong and the most expensive way to be wrong: the operator goes
            # looking at the vendor.
            #
            # Found by the acceptance walk (PRD-22 §9) on its third step. No mock caught
            # it because mocked children sleep and mocked rosters always answer.
            if (agent := matched()) is not None:
                return agent
            code = child.process.returncode
            stop(child, Reason.NEVER_REGISTERED)
            # GRPH-829: ask the adapter whether the VENDOR said something about the account
            # before blaming the adapter. Both streams, because the one measured instance of
            # this printed 67 bytes to stdout and nothing at all to stderr — so the report
            # read `child exited 1 before registering. stderr tail:` followed by nothing, and
            # sent the operator to debug a CLI that was working perfectly.
            said = _account_limit(child)
            # GRPH-1040. Said on the log as its own class, so a seat whose child the vendor
            # refused reads as the vendor's doing — the seat was never redeemed and is still
            # good for a replacement child inside its expiry.
            out, err = child.stdout_text(), child.tail(_STDERR, 200)
            why, line = unregistered_exit_reason(out, err)
            # GRPH-2118. No marker matched is not "said nothing": the last line it printed is
            # what an operator needs (a 403 on the model read as an empty `said` for 105 children).
            last = line or last_output_line(out, err)
            # GRPH-2716. `ran_seconds` is spawn to the poll that saw the exit, so an upper
            # bound within one poll. The three grok children behind a dead verdict each ran
            # about 7s and exited 0, and the log could not say so: a slot's stdout is
            # replaced by its next child, and this row carried the exit code alone.
            observe.emit("child_exit_unregistered", adapter=child.adapter, pid=child.pid,
                         exit_code=code, reason=why, said=last[:240],
                         ran_seconds=round(max(0.0, time.monotonic() - child.started_at), 1),
                         seat_redeemable=True)
            if not said and why == VENDOR_QUOTA:
                said = line
            if said:
                raise VendorLimit(
                    f"adapter {child.adapter!r}: the vendor account is out of quota, so no "
                    f"child can start until it resets. It said: {said}",
                    adapter=child.adapter, said=said,
                )
            # GRPH-2665. A named model's usage limit (Fable, not the session) is that model
            # only. Checked after the account limit so "session limit" stays VendorLimit.
            limited = _model_limit(last)
            if limited is not None:
                raise ModelLimited(
                    f"adapter {child.adapter!r}: model {limited.model!r} is at its usage "
                    f"limit until {limited.reset_text}. It said: {last[:240]}",
                    adapter=child.adapter, said=last[:240], model=limited.model,
                    reset_text=limited.reset_text, reset_at=limited.reset_at,
                )
            # Both streams named, and both PRINTED. An empty stderr used to be rendered as
            # an empty tail with no hint that the other stream existed, which is how a
            # message sitting in stdout.log stayed unread through a whole wave.
            # A vendor API error is quoted AHEAD of the stderr tail (GRPH-2629): qwen-code's
            # stderr is the yolo warning, and a 200-character cut kept only that warning.
            refusal = line if why == VENDOR_REFUSED else ""
            message = _ahead_of_stderr(
                f"adapter {child.adapter!r}: child exited {code} before registering.\n"
                f"stderr tail:\n{child.tail()}\n"
                f"stdout tail:\n{child.tail(_STDOUT)}",
                refusal,
            )
            kind = VendorRefused if refusal else NeverRegistered
            raise kind(message, adapter=child.adapter, said=last[:240])

        if (agent := matched()) is not None:
            return agent

        if clock() >= deadline:
            stop(child, Reason.NEVER_REGISTERED)
            out, err = child.stdout_text(), child.tail(_STDERR, 200)
            why, line = unregistered_exit_reason(out, err)
            refusal = line if why == VENDOR_REFUSED else ""
            # A matched vendor line (quota/auth/permission) is the cause; quote it ahead of
            # whatever the last output line happens to be (GRPH-2716).
            said = refusal or line or last_output_line(out, err)
            message = _ahead_of_stderr(
                f"adapter {child.adapter!r}: still not registered after {window:.0f}s "
                f"(pid {child.pid}). Killed. A child that runs without registering is "
                "the silent drop — it burns money and produces nothing while the roster "
                f"just shows one agent fewer.\nstderr tail:\n{child.tail()}\n"
                f"stdout tail:\n{child.tail(_STDOUT)}",
                refusal,
            )
            kind = VendorRefused if refusal else NeverRegistered
            raise kind(message, adapter=child.adapter, said=said[:240])
        sleep(poll)


@dataclass(frozen=True)
class Stopped:
    reason: Reason
    escalated: bool
    exit_code: int | None


def _may_signal(child: Child, reason: Reason) -> bool:
    """An adopted PID needs positive identification before each signal."""
    if not child.attached or not isinstance(child.process, AttachedProcess):
        return True
    if child.process.identity_match() is True:
        return True
    observe.emit(
        "stop_refused_unknown_identity", pid=child.pid, branch=child.branch,
        reason=reason.value,
        detail="no matching start token or marker; signal withheld",
    )
    return False


def stop(child: Child, reason: Reason, grace: float = TERM_GRACE) -> Stopped:
    """Ask the child's whole tree to stop, then make it.

    An adopted child is signalled only on a positive identity match (GRPH-3302); an
    unknown identity sends no signal and is reported, so a reused pid's new holder is
    never killed.

    Signals the TREE, not the pid: a vendor CLI's helper processes are children of the
    child, and killing only the leader leaves them holding file handles and, worse,
    still working.

    On Windows this ordering is not merely tidy, it is required. Measured there:
    `Popen.terminate()` kills the leader and leaves the grandchild running, and
    `taskkill /T` against a leader that has already exited fails with "process not
    found" — so a graceful step that kills the leader outright destroys the only handle
    the forceful step had. `hostos.ProcessTree` sidesteps that with a job object, which
    can terminate the tree whatever state the leader is in.

    **Cleans up nothing.** No seat file removed, no worktree touched, no branch deleted.
    Every path into here is a path where something already went wrong, and tidying at
    that moment is how uncommitted work disappears. Salvage happens at reap.
    """
    child.stopped_because = reason
    if not child.running:
        return Stopped(reason=reason, escalated=False, exit_code=child.process.returncode)

    if not _may_signal(child, reason):
        return Stopped(reason=reason, escalated=False, exit_code=None)

    tree = child.tree or ProcessTree(child.process, attached=child.attached)
    tree.terminate()
    try:
        code = child.process.wait(timeout=grace)
        return Stopped(reason=reason, escalated=False, exit_code=code)
    except subprocess.TimeoutExpired:
        pass

    # The PID can change hands during the grace period (GRPH-3302).
    if not _may_signal(child, reason):
        return Stopped(reason=reason, escalated=False, exit_code=None)
    tree.kill()
    try:
        code = child.process.wait(timeout=grace)
    except subprocess.TimeoutExpired:  # pragma: no cover - a killed tree does not linger
        code = None
    return Stopped(reason=reason, escalated=True, exit_code=code)
