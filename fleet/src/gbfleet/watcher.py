"""Standing watchers (GRPH-P115 D1): `gbfleet until --on <event>`.

A watcher polls. Each cycle it reads the server's current state and decides from that state
alone, so a network blip or a restart costs one cycle and loses nothing. It has no model in
its loop: it starts `gbfleet until --prd X` as a child process, the same command a person
would type, under the watcher's own project credential.

The one thing kept on the box is a pidfile per started drain. That is not memory of events —
it answers "is a drain for this PRD running right now", which the server cannot see.

**The watcher outlives its drains** (`watch`). An installed service is a systemd unit with the
default `KillMode=control-group` (or a launchd job): when the watcher's main process exits, the
manager kills everything left in its cgroup, and `start_new_session` moves a child out of the
process group, not the cgroup. A watcher that ran one cycle and exited would therefore have its
drain killed the moment it was started. So the watcher keeps cycling in-process, every
`--every` seconds, for as long as a drain it started is alive, and exits only once none is —
then the service's own restart delay is the poll interval, as for any other drain.

**One `until` per clone.** `until` holds a per-repository lock (lock.py), so a second drain in
the same clone is refused at start. The watcher therefore starts at most one drain, and none
while any drain — its own or one a person started — is live in this repository.
"""
from __future__ import annotations

import subprocess
import sys
import time
from pathlib import Path
from typing import Callable, Protocol

from .client import Graphban, ToolFailed
from .hostos import pid_is_alive, pid_is_zombie
from .lock import RepoLocked, probe
from .service import CONFIG_DIR

PRD_APPROVED = "prd-approved"
WAIT_DECISION = "wait-decision"
STUCK = "stuck"
EVENTS = (PRD_APPROVED, WAIT_DECISION, STUCK)

#: Stuck reasons. `stuck` is `gbfleet service status` reporting `stuck:` and counts at once;
#: the others must hold for two cycles in a row (`IDLE_CYCLES`).
REASON_STUCK = "stuck"
REASON_IDLE = "idle"
REASON_REVIEW = "review-unclaimed"
IDLE_CYCLES = 2

UNSTICK_PROMPT = ("Run the graphban-unstick skill on the stuck drain {drain} (reason: {reason}). "
                  "Fix only what an agent can: start a reviewer, rerun CI under the red-CI rules, "
                  "release a stale lease or claim, open bug or follow-up tickets naming the "
                  "drain's PRD, and list each in your finish notice. Never owner-close, adopt, "
                  "set reach or acknowledge reach: those are Response Needed for the person.")

ANSWER_PROMPT = ("Run the graphban-answer skill on the open wait:decision item {wait}. Answer it only "
                 "from the sources the skill names. If they do not decide, leave the wait open.")

#: The reads a watcher makes, and nothing else.
WATCHER_TOOLS: frozenset[str] = frozenset({"search_items", "get_prd"})

_OPEN = ("backlog", "next", "in_progress", "review", "blocked")


class View(Protocol):
    def prds(self) -> list[dict]:
        """Each PRD with filed tasks: id, status, watcher_opt_in, task_count."""


class WaitView(Protocol):
    def waits(self) -> list[str]:
        """The ids of the open `wait:decision` items."""


class StuckView(Protocol):
    def stuck(self) -> list[dict]:
        """One row per drain/reason that looks stuck: `drain`, `reason`, `prd`, `ci_running`,
        `live` (a live child or lease), `open_decision`, `person_act` (the action a person must
        take, with its item, or empty), `seat` (the server's recorded unstick attempt state for
        this drain and reason: `unused`, `consumed`, or None) and `alert_open`."""

    def post_alert(self, drain: str, reason: str, text: str) -> None:
        """Post Response Needed for this drain and reason."""


class ServerView:
    """The server's current state, read through the watcher's own credential.

    It finds PRDs by their open items (`search_items`), because no MCP tool lists a project's
    PRDs. So an approved, opted-in PRD with no open tasks never appears here at all, and the
    "no tasks filed" log line in `cycle()` fires only for a view that reports such a PRD (the
    tests' fake). For the real watcher that PRD is simply not a candidate, which is the same
    outcome: nothing is started for it."""

    def __init__(self, client: Graphban) -> None:
        self.client = client

    def waits(self) -> list[str]:
        """Open decision waits, as the server defines them (backend `waits._open_decision_state`):
        an item tagged `wait:decision` in any status but done, with no answer yet. A wait is filed
        `backlog` by default, so reading only `blocked` would miss most of them."""
        ids: list[str] = []
        for status in _OPEN:
            got = self.client.call("search_items", tags=["wait:decision"], status=status,
                                   fields="full", limit=10_000)
            for r in got.get("results") or []:
                rid = r.get("id")
                if not rid or (r.get("decision") or {}).get("answer"):
                    continue
                if str(rid) not in ids:
                    ids.append(str(rid))
        return ids

    def prds(self) -> list[dict]:
        counts: dict[str, int] = {}
        for status in _OPEN:
            got = self.client.call("search_items", status=status, fields="full", limit=10_000)
            for item in got.get("results") or []:
                prd = item.get("prd_id")
                if prd:
                    counts[prd] = counts.get(prd, 0) + 1
        out = []
        for prd, count in sorted(counts.items()):
            try:
                got = self.client.call("get_prd", prd_id=prd)
            except ToolFailed:
                continue
            out.append({
                "id": prd,
                "status": got.get("status", ""),
                "watcher_opt_in": bool(got.get("watcher_opt_in")),
                "task_count": count,
            })
        return out


class ServiceStuckView:
    """`--on stuck` read from the box: each installed drain whose `gbfleet service status`
    reports `stuck:` is a stuck drain, which counts at once. The seat record comes from the
    server's seat list (`unstick_attempt`); it posts nothing itself, so Response Needed goes
    through `alert`, which the caller supplies."""

    def __init__(self, client: Graphban, alert: Callable[[str, str, str], None],
                 seat_of: Callable[[str, str], str | None] = lambda drain, reason: None) -> None:
        self.client = client
        self.alert = alert
        self.seat_of = seat_of

    def stuck(self) -> list[dict]:
        from . import service as service_mod

        rows = []
        for name in service_mod.installed_names():
            st = service_mod.status(name)
            if st.run_reason != "stuck":
                continue
            rows.append({"drain": name, "reason": REASON_STUCK, "prd": "",
                         "seat": self.seat_of(name, REASON_STUCK), "alert_open": False})
        return rows

    def post_alert(self, drain: str, reason: str, text: str) -> None:
        self.alert(drain, reason, text)


#: The one way a drain is started; a seam for tests, which must not patch `subprocess` itself
#: (the liveness check shells out to `ps`).
Popen = subprocess.Popen


def state_dir(name: str) -> Path:
    return CONFIG_DIR / "watchers" / name


def _alive(pid: int) -> bool:
    # A zombie still answers kill(pid, 0); it has exited, so it is not a running drain.
    return pid > 0 and pid_is_alive(pid) and not pid_is_zombie(pid)


def drain_running(directory: Path, prd: str) -> bool:
    try:
        return _alive(int((directory / f"{prd}.pid").read_text().strip()))
    except (OSError, ValueError):
        return False


def own_drains(directory: Path) -> list[str]:
    """The PRDs whose drain this watcher started and which are still running."""
    try:
        names = sorted(p.stem for p in directory.glob("*.pid"))
    except OSError:
        return []
    return [prd for prd in names if drain_running(directory, prd)]


def clone_busy(repo: Path | str, directory: Path) -> str | None:
    """Why no drain may start in this clone now, or None when one may (one `until` per clone)."""
    live = own_drains(directory)
    if live:
        return f"this watcher's drain for {live[0]} is still running"
    try:
        probe(repo)
    except RepoLocked as exc:
        return f"another supervisor holds this clone ({exc})"
    return None


def child_argv(argv: list[str], prd: str) -> list[str]:
    """The watcher's own `until` argv with `--on` swapped for `--prd PRD`."""
    out: list[str] = []
    skip = False
    for arg in argv:
        if skip:
            skip = False
        elif arg == "--on":
            skip = True
        elif arg.startswith("--on="):
            continue
        else:
            out.append(arg)
    return [*out, "--prd", prd]


def spawn_drain(argv: list[str], directory: Path, prd: str) -> subprocess.Popen:
    directory.mkdir(parents=True, exist_ok=True)
    cmd = [sys.argv[0] if Path(sys.argv[0]).name.startswith("gbfleet") else "gbfleet",
           "until", *child_argv(argv, prd)]
    proc = Popen(cmd, start_new_session=True, stdin=subprocess.DEVNULL)
    (directory / f"{prd}.pid").write_text(str(proc.pid))
    return proc


#: Vendors whose headless one-shot prompt the watcher knows how to start without a template:
#: `BINARY [--model M] -p PROMPT`. Any other adapter needs a template after `--`; a guessed
#: argv would start nothing, or start the wrong thing, on every cycle.
PROMPT_ADAPTERS: frozenset[str] = frozenset({"claude"})


def answer_command(adapter: str, binary: str | None = None) -> list[str]:
    """The answer child's executable and model flags, resolved through the adapter layer.

    `adapter` is written `vendor[:model]` exactly as for every other `until`. The vendor's
    binary is found and version-checked HERE, at watcher start, so a bad one refuses once
    by name instead of failing at every cycle. Raises `AdapterError`."""
    from .adapters import AdapterError, resolve

    vendor, _, model = adapter.partition(":")
    if vendor not in PROMPT_ADAPTERS:
        raise AdapterError(
            f"--on {WAIT_DECISION} has no default answer command for adapter {vendor!r} "
            f"(it knows {', '.join(sorted(PROMPT_ADAPTERS))}). Pass the command after `--`, "
            "with {prompt} where the prompt goes and {wait} for the wait's id.")
    found = resolve(vendor, binary=binary, model=model)
    return [str(found.binary), *found.adapter.model_argv(model)]


def answer_argv(template: list[str], wait: str, command: list[str] | None = None) -> list[str]:
    """The answer child's command: the operator's template with `{wait}`/`{prompt}` filled in,
    or `COMMAND -p PROMPT` (from `answer_command`) when none was given."""
    prompt = ANSWER_PROMPT.format(wait=wait)
    if not template:
        return [*(command or ["claude"]), "-p", prompt]
    return [a.replace("{wait}", wait).replace("{prompt}", prompt) for a in template]


def spawn_answer(template: list[str], directory: Path, wait: str,
                 command: list[str] | None = None) -> subprocess.Popen:
    directory.mkdir(parents=True, exist_ok=True)
    proc = Popen(answer_argv(template, wait, command), start_new_session=True,
                 stdin=subprocess.DEVNULL)
    (directory / f"{wait}.pid").write_text(str(proc.pid))
    return proc


def cycle_waits(view: WaitView, *, directory: Path, start: Callable[[str], object],
                log: Callable[[str], None] = print) -> list[str]:
    """One poll for `--on wait-decision`: one answer child per open wait, none twice.

    The watcher only reads. It never answers or closes a wait: a child that cannot settle one
    leaves it open and the Response Needed alert stands. A pidfile left by a finished child is
    how the watcher knows it already tried, so it does not spend again on the same wait; the
    file is removed once the wait is no longer open."""
    started: list[str] = []
    open_ids = view.waits()
    try:
        stale = [p for p in directory.glob("*.pid") if p.stem not in open_ids]
    except OSError:
        stale = []
    for path in stale:
        path.unlink(missing_ok=True)
    for wait in open_ids:
        if (directory / f"{wait}.pid").exists():
            state = "is still running" if drain_running(directory, wait) else "ran and left it open"
            log(f"watcher: {wait} skipped: its answer child {state}")
            continue
        try:
            start(wait)
        except OSError as exc:
            # One bad start is logged and tried again next cycle, never a crash loop.
            log(f"watcher: {wait} could not start an answer child: {exc}")
            continue
        log(f"watcher: {wait} started an answer child")
        started.append(wait)
    return started


def cycle(view: View, *, directory: Path, start: Callable[[str], object],
          log: Callable[[str], None] = print,
          busy: Callable[[], str | None] = lambda: None) -> list[str]:
    """One poll. Starts at most one drain (one `until` per clone); returns the PRDs started."""
    started: list[str] = []
    held: str | None = None
    checked = False
    for prd in view.prds():
        pid = prd["id"]
        if prd.get("status") != "approved":
            log(f"watcher: {pid} skipped: status is {prd.get('status')!r}, not approved")
            continue
        if not prd.get("watcher_opt_in"):
            log(f"watcher: {pid} skipped: not opted in to a standing watcher")
            continue
        if not prd.get("task_count"):
            log(f"watcher: {pid} skipped: no tasks filed")
            continue
        if drain_running(directory, pid):
            log(f"watcher: {pid} skipped: a drain is already running")
            continue
        if not checked:
            held, checked = busy(), True
        if held:
            log(f"watcher: {pid} waiting: one until per clone, and {held}")
            continue
        start(pid)
        log(f"watcher: {pid} started a PRD drain")
        started.append(pid)
        held = f"{pid}'s drain was started this cycle"
    return started


def watch(view: View, *, directory: Path, start: Callable[[str], subprocess.Popen],
          every: int, busy: Callable[[], str | None] = lambda: None,
          log: Callable[[str], None] = print,
          sleep: Callable[[float], None] | None = None,
          event: str = PRD_APPROVED) -> None:
    """Cycle until no drain this process started is still running, then return.

    Returning while a child runs would let the service manager kill it with the watcher's
    cgroup (see the module docstring), so this waits, polling every `every` seconds.
    """
    sleep = sleep or time.sleep
    children: list[subprocess.Popen] = []
    while True:
        if event == STUCK:
            cycle_stuck(view, directory=directory, log=log,
                        start=lambda drain, reason: children.append(start(drain, reason)))
        elif event == WAIT_DECISION:
            cycle_waits(view, directory=directory, log=log,
                        start=lambda wait: children.append(start(wait)))
        else:
            cycle(view, directory=directory, busy=busy, log=log,
                  start=lambda prd: children.append(start(prd)))
        children = [c for c in children if c.poll() is None]  # poll() reaps a finished child
        if not children:
            return
        sleep(every)


def unstick_argv(template: list[str], drain: str, reason: str,
                 command: list[str] | None = None) -> list[str]:
    """The unstick child's command: the template with `{drain}`, `{reason}`, `{prompt}` filled
    in, or `COMMAND -p PROMPT`. The tier defaults to frontier: unsticking is diagnosis."""
    prompt = UNSTICK_PROMPT.format(drain=drain, reason=reason)
    if not template:
        return [*(command or ["claude"]), "-p", prompt]
    return [a.replace("{drain}", drain).replace("{reason}", reason).replace("{prompt}", prompt)
            for a in template]


def stuck_key(drain: str, reason: str) -> str:
    return f"{drain}--{reason}"


def spawn_unstick(template: list[str], directory: Path, drain: str, reason: str,
                  command: list[str] | None = None) -> subprocess.Popen:
    directory.mkdir(parents=True, exist_ok=True)
    proc = Popen(unstick_argv(template, drain, reason, command), start_new_session=True,
                 stdin=subprocess.DEVNULL)
    (directory / f"{stuck_key(drain, reason)}.pid").write_text(str(proc.pid))
    return proc


def _bump_idle(directory: Path, key: str) -> int:
    path = directory / f"{key}.idle"
    try:
        n = int(path.read_text().strip()) + 1
    except (OSError, ValueError):
        n = 1
    directory.mkdir(parents=True, exist_ok=True)
    path.write_text(str(n))
    return n


def cycle_stuck(view: StuckView, *, directory: Path, start: Callable[[str, str], object],
                log: Callable[[str], None] = print) -> list[str]:
    """One poll for `--on stuck`: at most one unstick child per drain and reason, ever.

    Stuck is not waiting: a drain with a CI run in progress, a live child or lease, or an open
    `wait:decision` is skipped, and the log says which. Any reason but `stuck` must hold for
    two cycles in a row (a marker file counts them, so a restart costs one cycle). A child that
    has exited with the reason still present is one spent attempt: the watcher posts Response
    Needed once and never spawns again for that reason. A reason that needs a person act spawns
    no child at all."""
    started: list[str] = []
    rows = view.stuck()
    keys = {stuck_key(r["drain"], r["reason"]) for r in rows}
    try:
        stale = [p for p in directory.iterdir() if p.suffix in (".pid", ".idle")
                 and p.stem not in keys]
    except OSError:
        stale = []
    for path in stale:
        path.unlink(missing_ok=True)  # the reason cleared: the next one starts fresh
    for row in rows:
        drain, reason = row["drain"], row["reason"]
        key = stuck_key(drain, reason)
        tag = f"watcher: {drain} ({reason})"
        if reason != REASON_STUCK:
            waiting = ("a CI run is in progress" if row.get("ci_running")
                       else "it has a live child or lease" if row.get("live")
                       else "it is waiting on an open wait:decision" if row.get("open_decision")
                       else "")
            if waiting:
                (directory / f"{key}.idle").unlink(missing_ok=True)
                log(f"{tag} not stuck: {waiting}")
                continue
            seen = _bump_idle(directory, key)
            if seen < IDLE_CYCLES:
                log(f"{tag} idle for {seen} cycle; waiting for {IDLE_CYCLES}")
                continue
        act = row.get("person_act")
        if act:
            if not row.get("alert_open"):
                view.post_alert(drain, reason, act)
                log(f"{tag} needs a person: {act}; posted Response Needed")
            else:
                log(f"{tag} needs a person: {act}; Response Needed already open")
            continue
        pid_file = directory / f"{key}.pid"
        if drain_running(directory, key):
            log(f"{tag} skipped: its unstick child is still running")
            continue
        seat = row.get("seat")
        if pid_file.exists() or seat == "consumed":
            # The child ran and exited, and the reason is still there on a later cycle.
            if not row.get("alert_open"):
                view.post_alert(drain, reason,
                                f"{drain} is still stuck ({reason}) after one unstick attempt")
                log(f"{tag} still stuck after its attempt; posted Response Needed")
            else:
                log(f"{tag} still stuck after its attempt; Response Needed already open")
            continue
        if seat == "unused":
            log(f"{tag} skipped: an unstick seat is recorded and has not registered yet")
            continue
        try:
            start(drain, reason)
        except OSError as exc:
            log(f"{tag} could not start an unstick child: {exc}")
            continue
        log(f"{tag} started an unstick child")
        started.append(key)
    return started
